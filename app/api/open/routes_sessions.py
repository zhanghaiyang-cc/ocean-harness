from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.api.open.events import public_event, public_terminal
from app.api.open.schemas import (
    OpenAttachmentItem,
    OpenDisplayTrace,
    OpenMessageItem,
    OpenMessagePage,
    OpenSessionBatchDelete,
    OpenSessionBatchDeleteRequest,
    OpenSessionBatchDeleteResult,
    OpenSessionDelete,
    OpenSessionItem,
    OpenSessionPage,
    OpenSessionPin,
    OpenSessionPinRequest,
    OpenSessionRename,
    OpenSessionRenameRequest,
)
from app.models.session import Message, PipelineRun
from app.services.account_scope import find_request_user
from app.services.attachments import sign_many
from app.services.sessions import SessionRepository

router = APIRouter(tags=["Session"])

_QUERY_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    400: {"description": "请求参数错误"},
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口未授权"},
    404: {"description": "会话或用户不存在"},
    422: {"description": "字段校验失败"},
}


@router.get(
    "/users/{userId}/sessions",
    response_model=OpenSessionPage,
    operation_id="openListUserSessions",
    summary="按用户 id 分页查询历史会话",
    description=(
        "查询该 API Key 下指定业务方用户的会话，按最近消息时间倒序。"
        "userId 从未出现过时返回空页。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def list_user_sessions(
    userId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    offset: int = Query(0, ge=0, description="偏移量"),
    limit: int = Query(20, ge=1, le=100, description="每页条数，最大 100"),
) -> OpenSessionPage:
    repo = SessionRepository(session)
    user = await find_request_user(session, ctx, userId)
    if user is None:
        return OpenSessionPage(
            items=[], total=0, offset=offset, limit=limit, has_more=False
        )
    rows, total = await repo.list(
        user_id=user.id,
        api_key_id=ctx.api_key_id,
        offset=offset,
        limit=limit,
        include_deleted=False,
    )
    counts = await repo.message_counts([row.id for row in rows])
    running = await repo.list_running_run_ids([row.id for row in rows])
    items = [
        OpenSessionItem(
            session_id=row.id,
            title=row.title,
            agent_id=row.agent_id,
            role_id=row.scenario_id or "",
            user_id=userId,
            status=row.status,
            pinned=row.pinned,
            message_count=counts.get(row.id, 0),
            running_run_id=running.get(row.id, ""),
            last_message_at=row.last_message_at,
            created_at=row.created_at,
        )
        for row in rows
    ]
    return OpenSessionPage(
        items=items,
        total=total,
        offset=offset,
        limit=limit,
        has_more=offset + len(items) < total,
    )


def _public_display_trace(row: Message) -> OpenDisplayTrace | None:
    trace = row.trace if isinstance(row.trace, dict) else {}
    display = trace.get("display_trace")
    if not isinstance(display, dict):
        return None
    steps = [
        projected
        for item in display.get("steps") or []
        if isinstance(item, dict)
        for projected in [public_event("step", item)]
        if projected is not None
    ]
    thinking = [
        projected
        for item in display.get("thinking") or []
        if isinstance(item, dict)
        for projected in [public_event("thinking", item)]
        if projected is not None
    ]
    suppressed = bool(display.get("suppressed"))
    if not steps and not thinking and not suppressed:
        return None
    return OpenDisplayTrace(
        steps=steps,
        thinking=thinking,
        suppressed=suppressed,
        suppressed_reason=str(display.get("suppressed_reason") or ""),
    )


@router.get(
    "/sessions/{sessionId}/messages",
    response_model=OpenMessagePage,
    operation_id="openListSessionMessages",
    summary="按会话 id 分页查询历史消息",
    description=(
        "按消息 id 正序返回会话中的 user / assistant / tool 消息。"
        "tool/json 任务卡片中的加密字段在读出时解密还原。"
        "会话不属于当前 API Key 时统一返回 404。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def list_session_messages(
    sessionId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
    offset: int = Query(0, ge=0, description="偏移量"),
    limit: int = Query(50, ge=1, le=100, description="每页条数，最大 100"),
) -> OpenMessagePage:
    repo = SessionRepository(session)
    await repo.get_owned(sessionId, ctx.api_key_id, user_id=ctx.account_user_id)
    rows, total = await repo.list_messages_page(
        sessionId, offset=offset, limit=limit
    )
    from app.services.field_crypto import decrypt_text

    user_ids = [row.id for row in rows if row.role == "user"]
    run_status_by_user: dict[int, str] = {}
    if user_ids:
        # Latest run wins: editing reuses the same user message for a new run.
        run_rows = (
            await session.execute(
                select(PipelineRun.user_message_id, PipelineRun.status)
                .where(PipelineRun.user_message_id.in_(user_ids))
                .order_by(PipelineRun.id.asc())
            )
        ).all()
        for user_message_id, status in run_rows:
            run_status_by_user[user_message_id] = status

    items = [
        OpenMessageItem(
            message_id=row.id,
            role=row.role,
            content=decrypt_text(row.content) if row.content_type == "json" else row.content,
            content_type=row.content_type,
            terminal=public_terminal(
                (row.trace or {}).get("terminal") if isinstance(row.trace, dict) else None
            ),
            attachments=[
                OpenAttachmentItem(
                    name=str(item.get("name") or ""),
                    content_type=str(item.get("content_type") or ""),
                    size=int(item.get("size") or 0),
                    kind=str(item.get("kind") or "file"),
                    url=str(item.get("url") or ""),
                    expires_at=item.get("expires_at"),
                )
                for item in sign_many(list(row.attachments or []))
            ],
            display_trace=_public_display_trace(row),
            run_status=run_status_by_user.get(row.id, "") if row.role == "user" else "",
            created_at=row.created_at,
        )
        for row in rows
    ]
    return OpenMessagePage(
        items=items,
        total=total,
        offset=offset,
        limit=limit,
        has_more=offset + len(items) < total,
    )


@router.delete(
    "/sessions/{sessionId}",
    response_model=OpenSessionDelete,
    operation_id="openDeleteUserSession",
    summary="按会话 id 逻辑删除历史会话",
    description=(
        "将会话标记为已删除：该会话不再出现在用户历史会话列表，"
        "消息查询与续聊接口统一返回 404；服务端仍保留会话与消息数据。"
        "重复删除同一会话不报错，deleted 返回 false。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def delete_session(
    sessionId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenSessionDelete:
    deleted = await SessionRepository(session).soft_delete(
        sessionId, ctx.api_key_id, user_id=ctx.account_user_id
    )
    await session.commit()
    return OpenSessionDelete(session_id=sessionId, deleted=deleted)


@router.patch(
    "/sessions/{sessionId}/title",
    response_model=OpenSessionRename,
    operation_id="openRenameUserSession",
    summary="重命名历史会话",
    description=(
        "更新会话标题（1-200 字符，去除首尾空白）。"
        "重命名后服务端不再用首条消息自动覆盖标题。"
        "会话不属于当前 API Key 时统一返回 404。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def rename_session(
    sessionId: str,
    payload: OpenSessionRenameRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenSessionRename:
    row = await SessionRepository(session).rename(
        sessionId, ctx.api_key_id, payload.title, user_id=ctx.account_user_id
    )
    await session.commit()
    return OpenSessionRename(session_id=row.id, title=row.title)


@router.put(
    "/sessions/{sessionId}/pin",
    response_model=OpenSessionPin,
    operation_id="openPinUserSession",
    summary="置顶 / 取消置顶历史会话",
    description=(
        "置顶的会话在历史会话列表中优先展示（置顶组内仍按最近消息时间倒序）。"
        "会话不属于当前 API Key 时统一返回 404。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def pin_session(
    sessionId: str,
    payload: OpenSessionPinRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenSessionPin:
    row = await SessionRepository(session).set_pinned(
        sessionId, ctx.api_key_id, payload.pinned, user_id=ctx.account_user_id
    )
    await session.commit()
    return OpenSessionPin(session_id=row.id, pinned=row.pinned)


@router.post(
    "/sessions/batch-delete",
    response_model=OpenSessionBatchDelete,
    operation_id="openBatchDeleteUserSessions",
    summary="批量逻辑删除历史会话",
    description=(
        "逐个逻辑删除会话（1-100 个），语义与单会话删除一致：幂等，"
        "已删除的会话 deleted 返回 false。任一会话不属于当前 API Key 时整体返回 404，不做部分删除。"
    ),
    openapi_extra=_QUERY_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def batch_delete_sessions(
    payload: OpenSessionBatchDeleteRequest,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenSessionBatchDelete:
    repo = SessionRepository(session)
    results: list[OpenSessionBatchDeleteResult] = []
    for session_id in payload.session_ids:
        deleted = await repo.soft_delete(
            session_id, ctx.api_key_id, user_id=ctx.account_user_id
        )
        results.append(OpenSessionBatchDeleteResult(session_id=session_id, deleted=deleted))
    await session.commit()
    return OpenSessionBatchDelete(results=results)
