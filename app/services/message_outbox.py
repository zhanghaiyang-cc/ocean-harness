"""Message outbox: operator-initiated replies awaiting terminal consumption.

A reply is written to ``oh_message_outbox`` as ``pending``. Only when it is
consumed (terminal ack or admin manual completion) does it become a real
``oh_message`` row and move to ``completed``. Admin cancellation closes it as
``cancelled`` without ever writing a message row.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.handoff import HandoffCase, MessageOutbox
from app.models.session import ChatSession
from app.services import vault as vault_service
from app.services.audit import current_actor, record_change
from app.services.sessions import DELETED_SESSION_STATUS, SessionRepository

OUTBOX_STATUSES = ("pending", "completed", "cancelled")
PENDING = "pending"
COMPLETED = "completed"
CANCELLED = "cancelled"

_subscribers: dict[str, set[asyncio.Queue[MessageOutbox]]] = defaultdict(set)


@asynccontextmanager
async def subscribe(session_id: str) -> AsyncIterator[asyncio.Queue[MessageOutbox]]:
    queue: asyncio.Queue[MessageOutbox] = asyncio.Queue(maxsize=256)
    subscribers = _subscribers[session_id]
    subscribers.add(queue)
    try:
        yield queue
    finally:
        subscribers.discard(queue)
        if not subscribers:
            _subscribers.pop(session_id, None)


def publish(row: MessageOutbox) -> None:
    for queue in tuple(_subscribers.get(row.session_id, ())):
        try:
            queue.put_nowait(row)
        except asyncio.QueueFull:
            # Slow clients recover from the durable ``after`` cursor on reconnect.
            try:
                queue.get_nowait()
                queue.put_nowait(row)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass


class MessageOutboxService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_for_case(
        self,
        case: HandoffCase,
        *,
        content: str,
        operator_id: str = "",
        operator_name: str = "",
    ) -> MessageOutbox:
        if case.kind != "handoff":
            raise ServiceError("仅转人工处理单支持回复", 400)
        if case.status in ("completed", "closed"):
            raise ServiceError("处理单已结束，不能再回复", 400)
        text = (content or "").strip()
        if not text:
            raise ServiceError("回复内容不能为空", 400)
        chat_session = await self.session.get(ChatSession, case.session_id)
        if chat_session is None or chat_session.status == DELETED_SESSION_STATUS:
            raise ServiceError("会话不存在或已删除", 404)

        try:
            tokenized = await vault_service.tokenize_text(
                self.session,
                text,
                owner_id=chat_session.user_id,
                api_key_id=chat_session.api_key_id,
                source_kind=vault_service.SOURCE_REPLY,
            )
        except vault_service.VaultKeyMissing as exc:
            raise ServiceError("敏感信息加密未配置，无法发送回复", 503) from exc

        row = MessageOutbox(
            session_id=chat_session.id,
            scenario_id=case.scenario_id or chat_session.scenario_id or "",
            agent_id=case.agent_id or chat_session.agent_id,
            user_id=case.user_id or chat_session.user_id or "",
            api_key_id=case.api_key_id or chat_session.api_key_id or "",
            handoff_case_id=case.id,
            handoff_case_public_id=case.case_public_id,
            message_id=None,
            content=tokenized,
            content_type="text",
            status=PENDING,
            operator_id=operator_id or "",
            operator_name=operator_name or "",
        )
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        await record_change(
            self.session,
            actor=current_actor(),
            action="reply",
            resource_type="HandoffCase",
            resource_id=case.case_public_id,
            label=case.case_public_id,
            changes={"outbox_id": {"old": 0, "new": row.id}},
            source="api",
        )
        return row

    async def _finalize_complete(self, row: MessageOutbox) -> bool:
        if row.status == COMPLETED:
            return False
        if row.status != PENDING:
            raise ServiceError("仅待消费的消息可以完成", 400)
        chat_session = await self.session.get(ChatSession, row.session_id)
        if chat_session is None:
            raise ServiceError("会话不存在", 404)
        repo = SessionRepository(self.session)
        message_id = row.message_id
        if message_id is None:
            message = await repo.append_message(
                row.session_id,
                "assistant",
                row.content,
                content_type=row.content_type or "text",
                trace={
                    "action": "human_reply",
                    "source": "handoff",
                    "case_id": row.handoff_case_public_id,
                    "operator": row.operator_name,
                },
            )
            message_id = message.id
            row.message_id = message_id
        await repo.touch(row.session_id)
        now = utcnow()
        row.status = COMPLETED
        row.consumed_at = now
        await self.session.flush()
        await self.session.refresh(row)
        return True

    async def complete(self, outbox_id: int) -> MessageOutbox:
        row = await self.session.get(MessageOutbox, outbox_id)
        if row is None:
            raise ServiceError("消息不存在", 404)
        changed = await self._finalize_complete(row)
        if changed:
            await record_change(
                self.session,
                actor=current_actor(),
                action="complete",
                resource_type="MessageOutbox",
                resource_id=str(row.id),
                label=row.handoff_case_public_id or str(row.id),
                changes={"status": {"old": PENDING, "new": COMPLETED}},
                source="api",
            )
        return row

    async def cancel(self, outbox_id: int) -> MessageOutbox:
        row = await self.session.get(MessageOutbox, outbox_id)
        if row is None:
            raise ServiceError("消息不存在", 404)
        if row.status != PENDING:
            raise ServiceError("仅待消费的消息可以取消", 400)
        row.status = CANCELLED
        row.cancelled_at = utcnow()
        await self.session.flush()
        await self.session.refresh(row)
        await record_change(
            self.session,
            actor=current_actor(),
            action="cancel",
            resource_type="MessageOutbox",
            resource_id=str(row.id),
            label=row.handoff_case_public_id or str(row.id),
            changes={"status": {"old": PENDING, "new": CANCELLED}},
            source="api",
        )
        return row

    async def list_pending(
        self, session_id: str, *, after: int = 0, limit: int = 50
    ) -> list[MessageOutbox]:
        stmt = (
            select(MessageOutbox)
            .where(
                MessageOutbox.session_id == session_id,
                MessageOutbox.status == PENDING,
                MessageOutbox.id > max(0, after),
                MessageOutbox.session_id.in_(
                    select(ChatSession.id).where(
                        ChatSession.status != DELETED_SESSION_STATUS
                    )
                ),
            )
            .order_by(MessageOutbox.id.asc())
            .limit(max(1, min(limit, 100)))
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def has_more(self, session_id: str, *, after: int, limit: int) -> bool:
        rows = await self.list_pending(session_id, after=after, limit=limit + 1)
        return len(rows) > limit

    async def ack(self, session_id: str, message_ids: list[int]) -> int:
        ids = [int(item) for item in dict.fromkeys(message_ids) if int(item) > 0]
        if not ids:
            return 0
        rows = list(
            (
                await self.session.execute(
                    select(MessageOutbox)
                    .where(
                        MessageOutbox.session_id == session_id,
                        MessageOutbox.id.in_(ids),
                        MessageOutbox.status == PENDING,
                    )
                    .order_by(MessageOutbox.id.asc())
                )
            )
            .scalars()
            .all()
        )
        completed = 0
        for row in rows:
            if await self._finalize_complete(row):
                completed += 1
        return completed

    async def get_pending(self, session_id: str, message_id: int) -> MessageOutbox | None:
        stmt = select(MessageOutbox).where(
            MessageOutbox.session_id == session_id,
            MessageOutbox.id == message_id,
            MessageOutbox.status == PENDING,
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def list_by_case(
        self, case_id: str, *, limit: int = 50
    ) -> list[MessageOutbox]:
        stmt = (
            select(MessageOutbox)
            .where(MessageOutbox.handoff_case_id == case_id)
            .order_by(MessageOutbox.id.desc())
            .limit(max(1, min(limit, 100)))
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_page(
        self,
        *,
        status: str = "",
        session_id: str = "",
        keyword: str = "",
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[MessageOutbox], int]:
        conditions = []
        if status.strip():
            conditions.append(MessageOutbox.status == status.strip())
        if session_id.strip():
            conditions.append(MessageOutbox.session_id == session_id.strip())
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            conditions.append(
                MessageOutbox.content.like(pattern)
                | MessageOutbox.handoff_case_public_id.like(pattern)
                | MessageOutbox.operator_name.like(pattern)
            )
        stmt = select(MessageOutbox)
        count_stmt = select(func.count(MessageOutbox.id))
        for condition in conditions:
            stmt = stmt.where(condition)
            count_stmt = count_stmt.where(condition)
        total = int((await self.session.execute(count_stmt)).scalar_one())
        rows = list(
            (
                await self.session.execute(
                    stmt.order_by(MessageOutbox.id.desc())
                    .offset(max(0, offset))
                    .limit(max(1, min(limit, 100)))
                )
            )
            .scalars()
            .all()
        )
        return rows, total

    async def session_titles(self, session_ids: list[str]) -> dict[str, str]:
        if not session_ids:
            return {}
        rows = (
            await self.session.execute(
                select(ChatSession.id, ChatSession.title).where(
                    ChatSession.id.in_(session_ids)
                )
            )
        ).all()
        return {str(session_id): str(title or "") for session_id, title in rows}


def outbox_event_data(row: MessageOutbox) -> dict[str, Any]:
    return {
        "id": row.id,
        "sessionId": row.session_id,
        "content": row.content,
        "contentType": row.content_type,
        "caseId": row.handoff_case_public_id,
        "messageId": row.message_id,
        "createdAt": row.created_at.isoformat() + "Z" if row.created_at else None,
    }
