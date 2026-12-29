"""Consumption ledger for scenario MCP tool async tasks (exactly-once + 24h expiry)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_tool_task import AgentToolTask
from app.models.base import utcnow


async def register(
    session: AsyncSession, *, task_id: str, scenario_id: str, expires_at: datetime
) -> None:
    session.add(
        AgentToolTask(
            task_id=task_id,
            scenario_id=scenario_id or "",
            expires_at=expires_at,
            created_at=utcnow(),
        )
    )
    await session.commit()


async def get_row(session: AsyncSession, task_id: str) -> AgentToolTask | None:
    return (
        await session.execute(select(AgentToolTask).where(AgentToolTask.task_id == task_id))
    ).scalar_one_or_none()


async def consume(
    session: AsyncSession, *, task_id: str, consumer_user_id: str, now: datetime
) -> bool:
    result = await session.execute(
        update(AgentToolTask)
        .where(AgentToolTask.task_id == task_id, AgentToolTask.consumed_at.is_(None))
        .values(consumed_at=now, consumer_user_id=consumer_user_id)
    )
    await session.commit()
    return (result.rowcount or 0) == 1


async def announce_expired_once(
    session: AsyncSession, *, task_id: str, now: datetime
) -> bool:
    result = await session.execute(
        update(AgentToolTask)
        .where(
            AgentToolTask.task_id == task_id,
            AgentToolTask.expire_announced_at.is_(None),
        )
        .values(expire_announced_at=now)
    )
    await session.commit()
    return (result.rowcount or 0) == 1