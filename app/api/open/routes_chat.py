from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile
from fastapi.responses import JSONResponse

from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.api.open.events import (
    RUN_SSE_EVENTS,
    SSE_EVENTS,
    SseResponse,
    chat_response_payload,
    public_done,
    public_event,
    public_run,
    public_terminal,
    sse_frame,
)
from app.api.open.schemas import (
    OpenAgentChatRequest,
    OpenAgentChatResponse,
    OpenAgentRun,
    OpenAgentRunStart,
    OpenUploadedAttachment,
)
from app.api.sse import HEARTBEAT, HEARTBEAT_FRAME, with_heartbeat
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.session import ChatSession
from app.services import chat_runs
from app.services.account_scope import ensure_request_user
from app.services.api_keys import enforce_daily_token_limit
from app.services.attachments import sign, store_upload
from app.services.chat import ChatService
from app.services.sessions import SessionRepository

router = APIRouter(prefix="/agent", tags=["Agent"])

_CHAT_OPENAPI = {"x-requires-agent": True, "x-requires-role": True}
ERROR_RESPONSES = {
    400: {"description": "请求参数错误"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口、Agent、角色或思考控制权限未授权"},
    404: {"description": "会话或资源不存在"},
    409: {"description": "Agent 停用、场景配置不完整或会话用户不匹配"},
    422: {"description": "字段校验失败"},
    429: {"description": "API Key 今日 Agent Token 用量已达上限"},
}


async def _prepare_chat(
    payload: OpenAgentChatRequest, ctx: ApiKeyContext
) -> str:
    ctx.require_agent(payload.agent_id)
    ctx.require_role(payload.agent_id, payload.role_id)
    if payload.reasoning_level is not None:
        ctx.require_reasoning_control()
    async with SessionLocal() as session:
        await enforce_daily_token_limit(session, ctx.api_key_id)
        end_user = await ensure_request_user(session, ctx, payload.user_id)
        if payload.session_id:
            await SessionRepository(session).get_owned(
                payload.session_id,
                ctx.api_key_id,
                user_id=ctx.account_user_id,
            )
        return end_user.id


def _run_params(
    payload: OpenAgentChatRequest, ctx: ApiKeyContext, end_user_id: str
) -> chat_runs.RunParams:
    return chat_runs.RunParams(
        agent_id=payload.agent_id,
        message=payload.message,
        scenario_id=payload.role_id,
        session_id=payload.session_id,
        user_id=end_user_id,
        external_user_id=payload.user_id,
        api_key_id=ctx.api_key_id,
        reasoning_level=payload.reasoning_level or "",
        attachments=tuple(item.model_dump() for item in payload.attachments),
        enterprise_id=payload.enterprise_id or "",
        replace_user_message_id=payload.replace_message_id,
    )


async def _ensure_run_owned(run_id: str, ctx: ApiKeyContext) -> str:
    async with SessionLocal() as session:
        run = await SessionRepository(session).get_run_by_public_id(run_id)
        if run is None:
            raise ServiceError("run not found", 404)
        chat_session = await session.get(ChatSession, run.session_id)
        if chat_session is None or chat_session.api_key_id != ctx.api_key_id:
            raise ServiceError("run not found", 404)
        if ctx.account_user_id and chat_session.user_id != ctx.account_user_id:
            raise ServiceError("run not found", 404)
        return chat_session.external_user_id


def _public_payload(
    event: str, data: dict, external_user_id: str
) -> dict | None:
    if event == "done":
        return public_done(data, external_user_id)
    if event == "run":
        return public_run(data, external_user_id)
    return public_event(event, data)


def _run_out(snapshot: dict) -> OpenAgentRun:
    return OpenAgentRun(
        run_id=snapshot["run_id"],
        session_id=snapshot["session_id"],
        agent_id=snapshot["agent_id"],
        role_id=snapshot["scenario_id"],
        status=snapshot["status"],
        pipeline=snapshot["pipeline"],
        action=snapshot["action"],
        terminal=public_terminal(snapshot.get("terminal")),
        user_message_id=snapshot["user_message_id"],
        message_id=snapshot["message_id"],
        error=snapshot["error"],
        request_id=snapshot["request_id"],
        trace_id=snapshot["trace_id"],
        duration_ms=snapshot["duration_ms"],
        last_seq=snapshot["last_seq"],
        started_at=snapshot["started_at"],
        finished_at=snapshot["finished_at"],
        created_at=snapshot["created_at"],
    )


@router.post(
    "/attachments",
    response_model=OpenUploadedAttachment,
    operation_id="openUploadAgentAttachment",
    summary="上传对话附件（图片 / 文件）",
    description=(
        "以 multipart/form-data 上传图片或文件，归属到该 API Key 下的指定 userId。"
        "返回的 key 填进 /agent/chat 系列的 attachments 即可随消息发送。"
    ),
    openapi_extra={"x-requires-agent": False, "x-requires-role": False},
    responses=ERROR_RESPONSES,
)
async def upload_agent_attachment(
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    file: UploadFile = File(...),
    userId: str = Form(..., min_length=1, max_length=64),
) -> OpenUploadedAttachment:
    async with SessionLocal() as session:
        end_user = await ensure_request_user(session, ctx, userId)
    data = await file.read(settings.chat_attachment_max_bytes + 1)
    meta = await store_upload(
        end_user_id=end_user.id, name=file.filename or "", data=data
    )
    return OpenUploadedAttachment(**sign(meta))


@router.post(
    "/chat",
    response_model=OpenAgentChatResponse,
    response_model_exclude_none=True,
    operation_id="openCreateAgentReply",
    summary="非流式 Agent 对话",
    description=(
        "同步返回一整轮对话结果。sessionId 为空时新建会话；续聊时传上一轮返回的 "
        "sessionId。agentId 和 roleId 必须在该 API Key 的授权范围内。"
    ),
    openapi_extra=_CHAT_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def agent_chat(
    payload: OpenAgentChatRequest,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenAgentChatResponse:
    end_user_id = await _prepare_chat(payload, ctx)
    prepared = await chat_runs.start_run(
        ChatService, _run_params(payload, ctx, end_user_id)
    )
    outcome = await chat_runs.wait(prepared.run_public_id)
    if outcome.result is None:
        raise ServiceError(outcome.error or "internal error", outcome.status_code)
    terminal = public_terminal(getattr(outcome.result, "terminal", None))
    if terminal and terminal.get("kind") in {"refuse", "handoff"}:
        body = {
            "code": "refused" if terminal["kind"] == "refuse" else "handoff",
            "action": outcome.result.action,
            "terminal": terminal,
            "sessionId": outcome.result.session_id,
            "messageIds": outcome.result.message_ids,
            "requestId": outcome.result.request_id,
        }
        status_code = 451 if terminal["kind"] == "refuse" else 202
        return JSONResponse(status_code=status_code, content=body)
    return OpenAgentChatResponse(
        **chat_response_payload(outcome.result, payload.user_id)
    )


@router.post(
    "/chat/stream",
    response_class=SseResponse,
    response_model=None,
    operation_id="openStreamAgentReply",
    summary="SSE 流式 Agent 对话",
    description=(
        "以 text/event-stream 推送一轮对话。首帧 run 携带 runId，各帧带 id 序号；"
        "事件依次为 run、status、若干 delta、若干 message，最后 done（失败则 error）。"
        "长静默阶段服务端会发送 SSE 注释帧保活。客户端断开不会中止本轮，"
        "可凭 runId 与最后收到的 id 改用 /agent/runs/{runId}/events?lastEventId=... 续看。"
    ),
    openapi_extra={**_CHAT_OPENAPI, "x-sse-events": SSE_EVENTS},
    responses=ERROR_RESPONSES,
)
async def agent_chat_stream(
    payload: OpenAgentChatRequest,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> SseResponse:
    end_user_id = await _prepare_chat(payload, ctx)
    prepared = await chat_runs.start_run(
        ChatService, _run_params(payload, ctx, end_user_id)
    )

    async def event_stream():
        source = chat_runs.subscribe(prepared.run_public_id, 0)
        async for item in with_heartbeat(source, settings.sse_heartbeat_seconds):
            if item is HEARTBEAT:
                yield HEARTBEAT_FRAME
                continue
            seq, event, data = item
            mapped = _public_payload(event, data, payload.user_id)
            if mapped is None:
                continue
            yield sse_frame(event, mapped, seq)

    return SseResponse(
        event_stream(),
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/runs",
    response_model=OpenAgentRunStart,
    operation_id="openStartAgentRun",
    summary="创建 Agent 运行（后台执行）",
    description=(
        "持久化会话与用户消息后立即返回 runId；本轮在后台执行，客户端断开不会中止。"
        "用 /agent/runs/{runId}/events 订阅事件，支持 lastEventId 重放。"
    ),
    openapi_extra=_CHAT_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def start_agent_run(
    payload: OpenAgentChatRequest,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenAgentRunStart:
    end_user_id = await _prepare_chat(payload, ctx)
    prepared = await chat_runs.start_run(
        ChatService, _run_params(payload, ctx, end_user_id)
    )
    return OpenAgentRunStart(
        run_id=prepared.run_public_id,
        session_id=prepared.session_id,
        user_id=payload.user_id,
        user_created=prepared.user_created,
        status="running",
        last_seq=1,
        enterprise_id=prepared.enterprise_id,
    )


@router.get(
    "/runs/{runId}",
    response_model=OpenAgentRun,
    operation_id="openGetAgentRun",
    summary="查询 Agent 运行快照",
    description="返回本轮的状态（running/done/error/aborted）、结果摘要与已落库事件序号。",
    openapi_extra=_CHAT_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def get_agent_run(
    runId: str,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenAgentRun:
    await _ensure_run_owned(runId, ctx)
    return _run_out(await chat_runs.snapshot(runId))


@router.get(
    "/runs/{runId}/events",
    response_class=SseResponse,
    response_model=None,
    operation_id="openStreamAgentRunEvents",
    summary="SSE 订阅运行事件（支持重放）",
    description=(
        "先重放 lastEventId 之后已落库的事件，再转为实时推送；连接断开不会中止运行。"
        "事件帧带 id: <seq>，重连时把最后收到的 seq 作为 lastEventId 传入即可续看。"
        "长静默阶段服务端会发送 SSE 注释帧保活。"
    ),
    openapi_extra={**_CHAT_OPENAPI, "x-sse-events": RUN_SSE_EVENTS},
    responses=ERROR_RESPONSES,
)
async def stream_agent_run_events(
    runId: str,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    lastEventId: int = Query(0, ge=0, description="从该序号之后开始重放"),
    lastEventIdHeader: int = Header(0, alias="Last-Event-ID"),
) -> SseResponse:
    external_user_id = await _ensure_run_owned(runId, ctx)
    last_seq = max(lastEventId, lastEventIdHeader)

    async def event_stream():
        source = chat_runs.subscribe(runId, last_seq)
        async for item in with_heartbeat(source, settings.sse_heartbeat_seconds):
            if item is HEARTBEAT:
                yield HEARTBEAT_FRAME
                continue
            seq, event, data = item
            mapped = _public_payload(event, data, external_user_id)
            if mapped is None:
                continue
            yield sse_frame(event, mapped, seq)

    return SseResponse(
        event_stream(),
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/runs/{runId}/cancel",
    response_model=OpenAgentRun,
    operation_id="openCancelAgentRun",
    summary="取消 Agent 运行",
    description="中止正在执行的运行并标记为 aborted；已产生的用量仍会入账。幂等。",
    openapi_extra=_CHAT_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def cancel_agent_run(
    runId: str,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenAgentRun:
    await _ensure_run_owned(runId, ctx)
    return _run_out(await chat_runs.cancel(runId))