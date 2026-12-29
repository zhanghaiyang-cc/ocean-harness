"""Handoff / terminal case persistence and query helpers."""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.handoff import HandoffCase
from app.services.audit import current_actor, record_change

HANDOFF_STATUSES = ("pending_human", "in_progress", "completed", "closed")
HANDOFF_TERMINAL_STATUSES = ("completed", "closed")


def _public_id() -> str:
    return f"hc_{uuid4().hex[:20]}"


class HandoffCaseService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def find_by_message(
        self, *, scenario_id: str, session_id: str, user_message_id: int | None
    ) -> HandoffCase | None:
        if user_message_id is None:
            return None
        stmt = select(HandoffCase).where(
            HandoffCase.scenario_id == scenario_id,
            HandoffCase.session_id == session_id,
            HandoffCase.user_message_id == user_message_id,
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def create_case(
        self,
        *,
        scenario_id: str,
        agent_id: str,
        session_id: str,
        user_id: str = "",
        api_key_id: str = "",
        user_message_id: int | None = None,
        assistant_message_id: int | None = None,
        kind: str,
        code: str = "",
        reason: str = "",
        suggested_reply: str = "",
        suggested_actions: list[str] | None = None,
    ) -> HandoffCase:
        """Create a terminal case; idempotent per (scenario, session, user message)."""
        existing = await self.find_by_message(
            scenario_id=scenario_id,
            session_id=session_id,
            user_message_id=user_message_id,
        )
        if existing is not None:
            return existing
        case = HandoffCase(
            case_public_id=_public_id(),
            scenario_id=scenario_id or "",
            agent_id=agent_id or "",
            session_id=session_id,
            user_id=user_id or "",
            api_key_id=api_key_id or "",
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            kind=kind,
            code=code or "",
            reason=reason or "",
            suggested_reply=suggested_reply or "",
            suggested_actions=list(suggested_actions or []) or None,
            status="pending_human",
        )
        self.session.add(case)
        await self.session.flush()
        await self.session.refresh(case)
        return case

    async def get(self, case_id: str) -> HandoffCase | None:
        return await self.session.get(HandoffCase, case_id)

    async def get_by_public_id(self, public_id: str) -> HandoffCase | None:
        stmt = select(HandoffCase).where(HandoffCase.case_public_id == public_id)
        return (await self.session.execute(stmt)).scalars().first()

    async def count_pending(self) -> int:
        stmt = select(func.count(HandoffCase.id)).where(
            HandoffCase.status == "pending_human"
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def update_status(
        self,
        row: HandoffCase,
        *,
        status: str,
        assignee: str | None = None,
    ) -> HandoffCase:
        normalized = status.strip()
        if normalized not in HANDOFF_STATUSES:
            raise ServiceError(f"无效的处理单状态：{status}", 400)
        if row.status in HANDOFF_TERMINAL_STATUSES and normalized != row.status:
            raise ServiceError("已结束的处理单不能再修改状态", 400)
        changes: dict[str, dict[str, object]] = {}
        if row.status != normalized:
            changes["status"] = {"old": row.status, "new": normalized}
            row.status = normalized
            row.finished_at = (
                utcnow() if normalized in HANDOFF_TERMINAL_STATUSES else None
            )
        if assignee is not None and assignee.strip() and assignee.strip() != row.assignee:
            changes["assignee"] = {"old": row.assignee, "new": assignee.strip()}
            row.assignee = assignee.strip()
        if changes:
            await record_change(
                self.session,
                actor=current_actor(),
                action="update",
                resource_type="HandoffCase",
                resource_id=row.case_public_id,
                label=row.case_public_id,
                changes=changes,
                source="api",
            )
            await self.session.flush()
        return row

    async def list_page(
        self,
        *,
        status: str = "",
        kind: str = "",
        scenario_id: str = "",
        session_id: str = "",
        keyword: str = "",
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[HandoffCase], int]:
        stmt = select(HandoffCase)
        count_stmt = select(func.count(HandoffCase.id))
        if status.strip():
            stmt = stmt.where(HandoffCase.status == status.strip())
            count_stmt = count_stmt.where(HandoffCase.status == status.strip())
        if kind.strip():
            stmt = stmt.where(HandoffCase.kind == kind.strip())
            count_stmt = count_stmt.where(HandoffCase.kind == kind.strip())
        if scenario_id.strip():
            stmt = stmt.where(HandoffCase.scenario_id == scenario_id.strip())
            count_stmt = count_stmt.where(HandoffCase.scenario_id == scenario_id.strip())
        if session_id.strip():
            stmt = stmt.where(HandoffCase.session_id == session_id.strip())
            count_stmt = count_stmt.where(HandoffCase.session_id == session_id.strip())
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            condition = HandoffCase.reason.like(pattern) | HandoffCase.case_public_id.like(pattern)
            stmt = stmt.where(condition)
            count_stmt = count_stmt.where(condition)
        total = int((await self.session.execute(count_stmt)).scalar_one())
        rows = list(
            (
                await self.session.execute(
                    stmt.order_by(HandoffCase.created_at.desc())
                    .offset(max(0, offset))
                    .limit(max(1, min(limit, 100)))
                )
            ).scalars().all()
        )
        return rows, total
