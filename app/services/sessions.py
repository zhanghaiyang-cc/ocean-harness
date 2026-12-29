from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.core.scoping import scope_filter
from app.models.base import utcnow
from app.models.session import ChatRunEvent, ChatSession, Message, PipelineRun
from app.services.attachments import as_prompt_block, sign_many
from app.services.audit import current_actor, record_change

DELETED_SESSION_STATUS = "deleted"


def _history_content(row: Message) -> str:
    if not row.attachments:
        return row.content
    block = as_prompt_block(sign_many(list(row.attachments)))
    return f"{row.content}\n\n{block}" if row.content else block


def _terminal_history_content(row: Message) -> str:
    trace = row.trace if isinstance(row.trace, dict) else {}
    terminal = trace.get("terminal") if isinstance(trace.get("terminal"), dict) else {}
    kind_label = "已拒绝回答" if row.content_type == "terminal_refuse" else "已转人工处理"
    reason = str(terminal.get("reason") or "").strip()[:120]
    suffix = f"，原因：{reason}" if reason else ""
    return f"（上一轮{kind_label}{suffix}）"


TICKET_TOOL_NAME = "railway_ticket_task_generator"


def ticket_card_digest(content: str) -> str | None:
    """抢票卡片/结果存证的紧凑摘要；非抢票卡片或解析失败返回 None。"""
    try:
        card = json.loads(content)
    except (TypeError, ValueError):
        return None
    if not isinstance(card, dict) or card.get("type") != "抢票":
        return None
    batch = str(card.get("batch_id") or "")[:8]
    trains = [t for t in card.get("trains") or [] if isinstance(t, dict)]
    codes = "、".join(str(t.get("train_code") or "") for t in trains)
    dates = "、".join(str(d) for d in card.get("travel_dates") or [])
    route = ""
    if trains:
        route = f" {trains[0].get('from_station') or ''}→{trains[0].get('to_station') or ''}"
    if card.get("stage") == "result":
        summary = str(card.get("summary") or "").strip()
        return (
            f"[系统存证｜抢票执行结果] batch={batch} status={card.get('status')}"
            + (f" {summary}" if summary else "")
        )
    label = (
        "待用户确认"
        if card.get("stage") == "generated"
        else "已确认，App 自动执行中，执行结果以结果存证为准"
    )
    return f"[系统存证｜抢票卡片] batch={batch} {codes} {dates}{route}，{label}"


def _is_ticket_card_row(row: Message) -> bool:
    return (
        row.role == "tool"
        and row.content_type == "json"
        and row.tool_name == TICKET_TOOL_NAME
    )


class SessionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, session_id: str) -> ChatSession:
        chat_session = await self.session.get(ChatSession, session_id)
        if chat_session is None:
            raise ServiceError("无效会话", 404)
        return chat_session

    async def create(
        self,
        *,
        agent_id: str,
        scenario_id: str | None = None,
        title: str = "",
        user_id: str | None = None,
        api_key_id: str | None = None,
        external_user_id: str = "",
        enterprise_id: str | None = None,
    ) -> ChatSession:
        chat_session = ChatSession(
            agent_id=agent_id,
            scenario_id=scenario_id,
            title=title[:200],
            user_id=user_id,
            enterprise_id=enterprise_id,
            api_key_id=api_key_id,
            external_user_id=external_user_id,
            status="active",
            extra={},
            last_message_at=utcnow(),
        )
        self.session.add(chat_session)
        await self.session.flush()
        await self.session.refresh(chat_session)
        return chat_session

    async def patch_session_metadata(self, session_id: str, updates: dict[str, Any]) -> None:
        chat_session = await self.get(session_id)
        extra = dict(chat_session.extra or {})
        extra.update(updates)
        chat_session.extra = extra
        await self.session.flush()

    async def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        content_type: str = "text",
        tool_name: str = "",
        trace: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> Message:
        message = Message(
            session_id=session_id,
            role=role,
            content=content,
            content_type=content_type,
            tool_name=tool_name,
            trace=trace,
            attachments=attachments,
        )
        self.session.add(message)
        await self.session.flush()
        await self.session.refresh(message)
        return message

    async def update_message_attachments(
        self, message_id: int, attachments: list[dict[str, Any]]
    ) -> None:
        message = await self.session.get(Message, message_id)
        if message is None:
            return
        message.attachments = attachments
        await self.session.flush()

    async def get_message(self, message_id: int) -> Message | None:
        return await self.session.get(Message, message_id)

    async def latest_message_id(self, session_id: str) -> int | None:
        return (
            await self.session.execute(
                select(func.max(Message.id)).where(
                    Message.session_id == session_id,
                    Message.role.in_(("user", "assistant", "tool")),
                )
            )
        ).scalar_one()

    async def replace_last_user_message(
        self,
        session_id: str,
        message_id: int,
        content: str,
        *,
        attachments: list[dict[str, Any]] | None = None,
    ) -> Message:
        """Overwrite the last, still unanswered user message in place."""
        message = await self.session.get(Message, message_id)
        if message is None or message.session_id != session_id:
            raise ServiceError("消息不存在", 404)
        if message.role != "user" or message.content_type != "text":
            raise ServiceError("只能修改用户消息", 400)
        if await self.latest_message_id(session_id) != message.id:
            raise ServiceError("只能修改最后一条未回复的用户消息", 400)
        message.content = content
        if attachments:
            message.attachments = attachments
        await self.session.flush()
        return message

    async def list_messages(self, session_id: str, *, limit: int = 200) -> list[Message]:
        rows = (
            await self.session.execute(
                select(Message)
                .where(Message.session_id == session_id)
                .order_by(Message.id.asc())
                .limit(limit)
            )
        ).scalars().all()
        return list(rows)

    async def history(
        self, session_id: str, *, limit: int = 12, before_id: int | None = None
    ) -> list[dict[str, str]]:
        stmt = select(Message).where(Message.session_id == session_id)
        if before_id is not None:
            stmt = stmt.where(Message.id < before_id)
        stmt = stmt.order_by(Message.id.desc()).limit(limit)
        rows = list((await self.session.execute(stmt)).scalars().all())
        rows.reverse()
        history: list[dict[str, str]] = []
        for row in rows:
            if row.content_type in {"terminal_refuse", "terminal_handoff"}:
                history.append({"role": "assistant", "content": _terminal_history_content(row)})
            elif row.role in {"user", "assistant"}:
                history.append({"role": row.role, "content": _history_content(row)})
            elif _is_ticket_card_row(row):
                digest = ticket_card_digest(row.content)
                if digest:
                    history.append({"role": "assistant", "content": digest})
        return history

    @staticmethod
    def _evidence_from_route_trace(trace: dict[str, Any]) -> dict[str, Any]:
        """Fallback for turns saved before evidence snapshots existed."""

        sources: list[str] = []
        calls: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for entry in trace.get("route_trace") or []:
            if not isinstance(entry, dict):
                continue
            plan = entry.get("plan")
            if not isinstance(plan, dict):
                continue
            for step in plan.get("steps") or []:
                if not isinstance(step, dict) or step.get("action") != "call_tool":
                    continue
                tool_id = str(step.get("tool_id") or "")
                params = {
                    str(key): value
                    for key, value in (step.get("params") or {}).items()
                    if isinstance(value, (str, int, float, bool)) or value is None
                }
                key = (tool_id, tuple(sorted(params.items())))
                if key not in seen and len(calls) < 10:
                    seen.add(key)
                    calls.append({"tool_id": tool_id, "params": params})
                for value in params.values():
                    if (
                        isinstance(value, str)
                        and value.startswith("http")
                        and value not in sources
                        and len(sources) < 20
                    ):
                        sources.append(value)
        if not (sources or calls):
            return {}
        return {
            "version": 1,
            "references": [],
            "sources": sources,
            "tool_calls": calls,
            "derived": True,
        }

    async def last_assistant_evidence(
        self, session_id: str, *, before_id: int | None = None
    ) -> dict[str, Any]:
        """Reusable tool evidence saved on the latest assistant message."""

        stmt = select(Message.trace).where(
            Message.session_id == session_id, Message.role == "assistant"
        )
        if before_id is not None:
            stmt = stmt.where(Message.id < before_id)
        stmt = stmt.order_by(Message.id.desc()).limit(8)
        derived: dict[str, Any] = {}
        for trace in (await self.session.execute(stmt)).scalars().all():
            if not isinstance(trace, dict):
                continue
            evidence = trace.get("evidence")
            if isinstance(evidence, dict) and evidence:
                return evidence
            if not derived:
                derived = self._evidence_from_route_trace(trace)
        return derived

    async def touch(self, session_id: str, *, title: str | None = None) -> None:
        chat_session = await self.get(session_id)
        chat_session.last_message_at = utcnow()
        if title and not chat_session.title.strip():
            chat_session.title = title[:200]
        await self.session.flush()

    async def list(
        self,
        *,
        agent_id: str = "",
        scenario_id: str = "",
        user_id: str = "",
        session_id: str = "",
        api_key_id: str = "",
        offset: int = 0,
        limit: int = 20,
        agent_ids: frozenset[str] | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        include_deleted: bool = True,
    ) -> tuple[list[ChatSession], int]:
        conditions = scope_filter(ChatSession.agent_id, agent_ids)
        if not include_deleted:
            conditions.append(ChatSession.status != DELETED_SESSION_STATUS)
        if agent_id.strip():
            conditions.append(ChatSession.agent_id == agent_id.strip())
        if scenario_id.strip():
            conditions.append(ChatSession.scenario_id == scenario_id.strip())
        if user_id.strip():
            conditions.append(ChatSession.user_id == user_id.strip())
        if session_id.strip():
            conditions.append(ChatSession.id == session_id.strip())
        if api_key_id.strip():
            conditions.append(ChatSession.api_key_id == api_key_id.strip())
        if created_after is not None:
            conditions.append(ChatSession.created_at >= created_after)
        if created_before is not None:
            conditions.append(ChatSession.created_at < created_before)
        stmt = select(ChatSession)
        count_stmt = select(func.count(ChatSession.id))
        for condition in conditions:
            stmt = stmt.where(condition)
            count_stmt = count_stmt.where(condition)
        stmt = stmt.order_by(
            ChatSession.pinned.desc(),
            ChatSession.last_message_at.desc(),
            ChatSession.created_at.desc(),
        )
        stmt = stmt.offset(max(0, offset)).limit(max(1, min(limit, 100)))
        rows = list((await self.session.execute(stmt)).scalars().all())
        total = int((await self.session.execute(count_stmt)).scalar_one())
        return rows, total

    async def get_owned(
        self,
        session_id: str,
        api_key_id: str,
        *,
        include_deleted: bool = False,
        user_id: str = "",
    ) -> ChatSession:
        if not api_key_id:
            return await self.get(session_id)
        conditions = [
            ChatSession.id == session_id,
            ChatSession.api_key_id == api_key_id,
        ]
        if user_id:
            conditions.append(ChatSession.user_id == user_id)
        if not include_deleted:
            conditions.append(ChatSession.status != DELETED_SESSION_STATUS)
        chat_session = (
            await self.session.execute(select(ChatSession).where(*conditions))
        ).scalar_one_or_none()
        if chat_session is None:
            raise ServiceError("session not found", 404)
        return chat_session

    async def rename(
        self, session_id: str, api_key_id: str, title: str, *, user_id: str = ""
    ) -> ChatSession:
        cleaned = title.strip()
        if not cleaned:
            raise ServiceError("title must not be empty", 400)
        chat_session = await self.get_owned(session_id, api_key_id, user_id=user_id)
        chat_session.title = cleaned[:200]
        await self.session.flush()
        return chat_session

    async def set_pinned(
        self, session_id: str, api_key_id: str, pinned: bool, *, user_id: str = ""
    ) -> ChatSession:
        chat_session = await self.get_owned(session_id, api_key_id, user_id=user_id)
        chat_session.pinned = pinned
        await self.session.flush()
        return chat_session

    async def soft_delete(
        self, session_id: str, api_key_id: str, *, user_id: str = ""
    ) -> bool:
        chat_session = await self.get_owned(
            session_id, api_key_id, include_deleted=True, user_id=user_id
        )
        if chat_session.status == DELETED_SESSION_STATUS:
            return False
        chat_session.status = DELETED_SESSION_STATUS
        await self.session.flush()
        return True

    async def list_messages_page(
        self, session_id: str, *, offset: int = 0, limit: int = 50
    ) -> tuple[list[Message], int]:
        condition = Message.session_id == session_id
        role_condition = Message.role.in_(("user", "assistant", "tool"))
        stmt = (
            select(Message)
            .where(condition, role_condition)
            .order_by(Message.id.asc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 100)))
        )
        count_stmt = select(func.count(Message.id)).where(condition, role_condition)
        rows = list((await self.session.execute(stmt)).scalars().all())
        total = int((await self.session.execute(count_stmt)).scalar_one())
        return rows, total

    async def message_counts(self, session_ids: list[str]) -> dict[str, int]:
        if not session_ids:
            return {}
        rows = (
            await self.session.execute(
                select(Message.session_id, func.count(Message.id))
                .where(Message.session_id.in_(session_ids))
                .group_by(Message.session_id)
            )
        ).all()
        return {str(session_id): int(count) for session_id, count in rows}

    async def message_count(self, session_id: str) -> int:
        return int(
            (
                await self.session.execute(
                    select(func.count(Message.id)).where(Message.session_id == session_id)
                )
            ).scalar_one()
        )

    async def delete(self, session_id: str) -> None:
        chat_session = await self.get(session_id)
        run_ids = (
            await self.session.execute(
                select(PipelineRun.id).where(PipelineRun.session_id == session_id)
            )
        ).scalars().all()
        if run_ids:
            event_count = len(
                (
                    await self.session.execute(
                        select(ChatRunEvent.id).where(ChatRunEvent.run_id.in_(list(run_ids)))
                    )
                ).scalars().all()
            )
            await record_change(
                self.session,
                actor=current_actor(),
                action="bulk_delete",
                resource_type="ChatRunEvent",
                resource_id=session_id,
                label=chat_session.title,
                changes={"count": {"old": 0, "new": event_count}},
                source="bulk",
            )
            await self.session.execute(
                delete(ChatRunEvent).where(ChatRunEvent.run_id.in_(list(run_ids)))
            )
        await self.session.delete(chat_session)
        await self.session.flush()

    async def create_run(
        self,
        *,
        session_id: str,
        user_message_id: int | None,
        scenario_id: str | None,
        request_id: str,
        trace_id: str = "",
        pipeline: str = "",
        status: str = "running",
    ) -> PipelineRun:
        run = PipelineRun(
            session_id=session_id,
            user_message_id=user_message_id,
            scenario_id=scenario_id,
            request_id=request_id,
            trace_id=trace_id,
            pipeline=pipeline,
            status=status,
            started_at=utcnow() if status == "running" else None,
            created_at=datetime.utcnow(),
        )
        self.session.add(run)
        await self.session.flush()
        await self.session.refresh(run)
        return run

    async def get_run_by_public_id(self, public_id: str) -> PipelineRun | None:
        return (
            await self.session.execute(
                select(PipelineRun).where(PipelineRun.public_id == public_id)
            )
        ).scalar_one_or_none()

    async def get_run(self, run_pk: int) -> PipelineRun | None:
        return await self.session.get(PipelineRun, run_pk)

    async def running_run(self, session_id: str) -> PipelineRun | None:
        return (
            await self.session.execute(
                select(PipelineRun)
                .where(PipelineRun.session_id == session_id, PipelineRun.status == "running")
                .order_by(PipelineRun.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def list_running_run_ids(self, session_ids: list[str]) -> dict[str, str]:
        if not session_ids:
            return {}
        rows = (
            await self.session.execute(
                select(PipelineRun.session_id, PipelineRun.public_id).where(
                    PipelineRun.session_id.in_(session_ids),
                    PipelineRun.status == "running",
                )
            )
        ).all()
        return {str(session_id): str(public_id) for session_id, public_id in rows}

    async def running_run_public_id(self, session_id: str) -> str | None:
        return (
            await self.session.execute(
                select(PipelineRun.public_id)
                .where(
                    PipelineRun.session_id == session_id,
                    PipelineRun.status == "running",
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    async def list_runs(self, session_id: str, *, limit: int = 50) -> list[PipelineRun]:
        rows = (
            await self.session.execute(
                select(PipelineRun)
                .where(PipelineRun.session_id == session_id)
                .order_by(PipelineRun.id.desc())
                .limit(limit)
            )
        ).scalars().all()
        return list(rows)
