"""Group persisted messages into chat turns (one user message + its replies)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.models.session import ChatSession, Message, PipelineRun
from app.schemas import MessageOut
from app.services import usage_stats
from app.services.attachments import sign_message_out

DEFAULT_TURN_LIMIT = 20
MAX_TURN_LIMIT = 500


async def _turn_layout(
    session: AsyncSession, session_id: str
) -> tuple[int, int, int | None]:
    """返回 (总轮次, 前置轮次, 首条消息 ID)。

    轮次以 user 消息为起点；若首条消息不是 user，它单独构成第 1 轮，
    之后的第 k 轮对应第 k-1 条 user 消息。
    """

    first = (
        await session.execute(
            select(Message.id, Message.role)
            .where(Message.session_id == session_id)
            .order_by(Message.id.asc())
            .limit(1)
        )
    ).first()
    if first is None:
        return 0, 0, None
    user_count = int(
        (
            await session.execute(
                select(func.count(Message.id)).where(
                    Message.session_id == session_id, Message.role == "user"
                )
            )
        ).scalar_one()
    )
    leading = 0 if first.role == "user" else 1
    return leading + user_count, leading, first.id


async def list_turns(
    session: AsyncSession,
    chat_session: ChatSession,
    *,
    limit: int = DEFAULT_TURN_LIMIT,
    before: int | None = None,
    with_messages: bool = True,
) -> tuple[list[dict[str, Any]], int, bool]:
    """按轮次分页：默认返回最新一页，before 为不含的上界轮次序号。

    返回 (轮次列表, 会话总轮次, 是否存在更早轮次)。
    """

    session_id = chat_session.id
    total, leading, first_id = await _turn_layout(session, session_id)
    limit = max(1, min(limit, MAX_TURN_LIMIT))
    end = total if before is None else min(max(before - 1, 0), total)
    start = max(1, end - limit + 1)
    if end < start:
        return [], total, False

    user_from = max(start, leading + 1) - leading - 1
    page_user_count = end - max(start, leading + 1) + 1
    fetch = page_user_count + 1 if end < total else page_user_count
    user_ids: list[int] = []
    if fetch > 0:
        user_ids = list(
            (
                await session.execute(
                    select(Message.id)
                    .where(Message.session_id == session_id, Message.role == "user")
                    .order_by(Message.id.asc())
                    .offset(user_from)
                    .limit(fetch)
                )
            )
            .scalars()
            .all()
        )
    lower_id = first_id if start <= leading else (user_ids[0] if user_ids else None)
    if lower_id is None:
        return [], total, False

    stmt = select(Message).where(
        Message.session_id == session_id, Message.id >= lower_id
    )
    if end < total:
        if len(user_ids) <= page_user_count:
            return [], total, False
        stmt = stmt.where(Message.id < user_ids[page_user_count])
    if not with_messages:
        stmt = stmt.options(
            load_only(Message.id, Message.role, Message.created_at, Message.trace)
        )
    messages = list((await session.execute(stmt.order_by(Message.id.asc()))).scalars().all())

    runs = await _runs_for_messages(session, session_id, [row.id for row in messages])
    # _runs_for_messages returns newest first; an edited-and-resent user message
    # can own several runs, so keep the latest one for each message.
    runs_by_message: dict[int, PipelineRun] = {}
    runs_by_user_message: dict[int, PipelineRun] = {}
    for run in runs:
        if run.message_id and run.message_id not in runs_by_message:
            runs_by_message[run.message_id] = run
        if run.user_message_id and run.user_message_id not in runs_by_user_message:
            runs_by_user_message[run.user_message_id] = run
    usage_items = await usage_stats.session_usage(
        session, session_id, message_ids=[row.id for row in messages]
    )
    usage_map = {item["message_id"]: item for item in usage_items}

    groups: list[list[Message]] = []
    current: list[Message] | None = None
    for message in messages:
        if message.role == "user" or current is None:
            current = []
            groups.append(current)
        current.append(message)

    turns: list[dict[str, Any]] = []
    for index, rows in enumerate(groups, start=start):
        run = next((runs_by_message[row.id] for row in rows if row.id in runs_by_message), None)
        if run is None and rows:
            run = runs_by_user_message.get(rows[0].id)
        first_assistant = next((row for row in rows if row.role == "assistant"), None)
        trace = dict(first_assistant.trace or {}) if first_assistant else {}
        usage = usage_map.get(first_assistant.id) if first_assistant else None
        run_status = run.status if run is not None else "done"
        if run is not None and run_status in {"running", "error", "aborted"}:
            status = run_status
        else:
            status = run.action if run is not None else str(trace.get("action") or "reply")
        duration = run.duration_ms if run is not None else int((usage or {}).get("duration_ms") or 0)
        trace_id = ""
        if run is not None:
            trace_id = run.trace_id or ""
        if not trace_id:
            trace_id = str(trace.get("trace_id") or "")
        turns.append(
            {
                "index": index,
                "request_id": str(trace.get("request_id") or (run.request_id if run else "")),
                "trace_id": trace_id,
                "status": status,
                "run_status": run_status,
                "action": run.action if run is not None else status,
                "pipeline": run.pipeline if run is not None else str(trace.get("pipeline") or ""),
                "duration_ms": duration,
                "started_at": rows[0].created_at,
                "run_id": run.id if run is not None else None,
                "run_public_id": run.public_id if run is not None else "",
                "messages": [_message_out(row, usage_map) for row in rows] if with_messages else [],
                "usage": usage,
            }
        )
    return turns, total, start > 1


async def get_turn(
    session: AsyncSession, chat_session: ChatSession, turn_index: int
) -> dict[str, Any] | None:
    turns, _, _ = await list_turns(
        session, chat_session, limit=1, before=turn_index + 1, with_messages=False
    )
    if turns and turns[0]["index"] == turn_index:
        return turns[0]
    return None


async def _runs_for_messages(
    session: AsyncSession, session_id: str, message_ids: list[int]
) -> list[PipelineRun]:
    if not message_ids:
        return []
    rows = (
        await session.execute(
            select(PipelineRun)
            .where(
                PipelineRun.session_id == session_id,
                or_(
                    PipelineRun.message_id.in_(message_ids),
                    PipelineRun.user_message_id.in_(message_ids),
                ),
            )
            .order_by(PipelineRun.id.desc())
        )
    ).scalars().all()
    return list(rows)


def _message_out(row: Message, usage_map: dict[int, dict[str, Any]]) -> MessageOut:
    message = MessageOut.model_validate(row)
    usage = usage_map.get(row.id)
    if usage is not None:
        message = message.model_copy(update={"usage": usage})
    return sign_message_out(message)
