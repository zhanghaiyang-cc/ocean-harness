"""Open API: terminal polls / subscribes to operator-initiated session messages."""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.api.open.events import SseResponse, sse_frame
from app.api.open.schemas import (
    OpenOutboxAckRequest,
    OpenOutboxAckResponse,
    OpenOutboxMessage,
    OpenOutboxMessagePage,
)
from app.api.sse import HEARTBEAT, HEARTBEAT_FRAME
from app.core.config import settings
from app.core.database import SessionLocal
from app.models.handoff import MessageOutbox
from app.services import runtime
from app.services.message_outbox import MessageOutboxService, outbox_event_data, subscribe
from app.services.sessions import SessionRepository

router = APIRouter(tags=["Session"])

_QUERY_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    400: {"description": "请求参数错误"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口未授权"},
    404: {"description": "会话不存在"},
    422: {"description": "字段校验失败"},
}


def _message_out(row: MessageOutbox) -> OpenOutboxMessage:
    return OpenOutboxMessage(
        id=row.id,
        session_id=row.session_id,
        content=row.content,
        content_type=row.content_type,
        case_id=row.handoff_case_public_id,
        message_id=row.message_id,
        created_at=row.created_at,
    )


@router.get(
    "/sessions/{sessionId}/outbox-messages",
    response_model=OpenOutboxMessagePage,
    operation_id="openPollSessionMessages",
    summary="拉取会话待消费消息（后台主动回复）",
    description=(
        "返回该会话中尚未被终端消费的运营回复消息，按消息 ID 升序。"
        "after 为上一条已处理的消息 ID，用于增量拉取；消费后调用 ack 接口确认。"
        "会话不属于当前 API Key 时统一返回 404。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def poll_session_messages(
    sessionId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    after: int = Query(0, ge=0, description="从该消息 ID 之后开始拉取"),
    limit: int = Query(50, ge=1, le=100, description="每页条数，最大 100"),
) -> OpenOutboxMessagePage:
    chat_session = await SessionRepository(session).get_owned(
        sessionId, ctx.api_key_id, user_id=ctx.account_user_id
    )
    service = MessageOutboxService(session)
    rows = await service.list_pending(chat_session.id, after=after, limit=limit)
    has_more = await service.has_more(chat_session.id, after=after, limit=limit)
    items = [_message_out(row) for row in rows]
    return OpenOutboxMessagePage(items=items, total=len(items), has_more=has_more)


@router.post(
    "/sessions/{sessionId}/outbox-messages/ack",
    response_model=OpenOutboxAckResponse,
    operation_id="openAckSessionMessages",
    summary="确认会话消息已消费",
    description=(
        "将本会话中指定 ID 的待消费消息标记为已消费。"
        "不存在、已消费或属于其它会话的 ID 会被忽略，重复调用幂等。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def ack_session_messages(
    sessionId: str,
    payload: OpenOutboxAckRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenOutboxAckResponse:
    chat_session = await SessionRepository(session).get_owned(
        sessionId, ctx.api_key_id, user_id=ctx.account_user_id
    )
    consumed = await MessageOutboxService(session).ack(
        chat_session.id, payload.message_ids
    )
    await session.commit()
    return OpenOutboxAckResponse(consumed=consumed)


@router.get(
    "/sessions/{sessionId}/outbox-events",
    operation_id="openStreamSessionEvents",
    summary="监听会话主动消息（SSE）",
    description=(
        "SSE 长连接：先按 Last-Event-ID（或 after）重放历史待消费消息，再推送实时消息。"
        "每个事件携带消息 ID、内容、关联处理单号与创建时间；SSE id 即消息消费 ID，"
        "断线重连可携带 Last-Event-ID 续传。收到后请调用 ack 接口标记为已消费。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def stream_session_events(
    request: Request,
    sessionId: str,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    after: int = Query(0, ge=0, description="从该消息 ID 之后开始推送"),
    last_event_id: Annotated[
        str | None, Header(alias="Last-Event-ID", description="断线重连时回传的序号")
    ] = None,
) -> SseResponse:
    if last_event_id and last_event_id.isdigit():
        after = max(after, int(last_event_id))
    async with SessionLocal() as session:
        chat_session = await SessionRepository(session).get_owned(
            sessionId, ctx.api_key_id, user_id=ctx.account_user_id
        )
        session_id = chat_session.id

    async def source():
        async with subscribe(session_id) as queue:
            sent: set[int] = set()
            async with SessionLocal() as session:
                rows = await MessageOutboxService(session).list_pending(
                    session_id, after=after, limit=100
                )
            for row in rows:
                if row.id <= after or row.id in sent:
                    continue
                sent.add(row.id)
                yield sse_frame("message", outbox_event_data(row), row.id)
            while not runtime.is_draining() and not await request.is_disconnected():
                try:
                    row = await asyncio.wait_for(
                        queue.get(), timeout=settings.sse_heartbeat_seconds
                    )
                except TimeoutError:
                    yield HEARTBEAT
                    continue
                if row.session_id != session_id or row.id <= after or row.id in sent:
                    continue
                async with SessionLocal() as session:
                    still_pending = await MessageOutboxService(session).get_pending(
                        session_id, row.id
                    )
                if still_pending is None:
                    continue
                sent.add(row.id)
                yield sse_frame("message", outbox_event_data(row), row.id)

    async def frames():
        async for item in source():
            yield HEARTBEAT_FRAME if item is HEARTBEAT else item

    return SseResponse(
        frames(),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
