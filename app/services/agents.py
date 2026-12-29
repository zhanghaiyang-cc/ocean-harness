from __future__ import annotations

from typing import Any

from sqlalchemy import delete as sql_delete
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.core.scoping import scope_filter
from app.models.admin_permission import AdminAgentScope
from app.models.agent import Agent, AgentScenario
from app.models.end_user import EndUserAgent
from app.models.llm import LlmBinding
from app.services.audit import current_actor, record_change


class AgentService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(
        self,
        *,
        keyword: str = "",
        active_only: bool = False,
        agent_ids: frozenset[str] | None = None,
    ) -> list[Agent]:
        stmt = (
            select(Agent)
            .where(*scope_filter(Agent.id, agent_ids))
            .order_by(Agent.created_at.desc())
        )
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            stmt = stmt.where(or_(Agent.name.like(pattern), Agent.description.like(pattern)))
        if active_only:
            stmt = stmt.where(Agent.is_active.is_(True))
        return list((await self.session.execute(stmt)).scalars().all())

    async def get(self, agent_id: str) -> Agent:
        agent = await self.session.get(Agent, agent_id)
        if agent is None:
            raise ServiceError("agent not found", 404)
        return agent

    async def create(self, data: dict[str, Any]) -> Agent:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ServiceError("name is required", 400)
        existing = (
            await self.session.execute(select(Agent).where(Agent.name == name))
        ).scalar_one_or_none()
        if existing is not None:
            raise ServiceError("agent name already exists", 409)
        agent = Agent(
            name=name,
            description=str(data.get("description") or ""),
            system_prompt=str(data.get("system_prompt") or ""),
            model=str(data.get("model") or ""),
            temperature=float(data.get("temperature") or 0.2),
            is_active=bool(data.get("is_active", True)),
            extra=data.get("extra"),
        )
        self.session.add(agent)
        await self.session.flush()
        await self.session.refresh(agent)
        return agent

    async def update(self, agent_id: str, data: dict[str, Any]) -> Agent:
        agent = await self.get(agent_id)
        if "name" in data and str(data["name"]).strip() and data["name"].strip() != agent.name:
            existing = (
                await self.session.execute(
                    select(Agent).where(Agent.name == str(data["name"]).strip())
                )
            ).scalar_one_or_none()
            if existing is not None:
                raise ServiceError("agent name already exists", 409)
            agent.name = str(data["name"]).strip()
        for field in ("description", "system_prompt", "model"):
            if field in data and data[field] is not None:
                setattr(agent, field, str(data[field]))
        if "temperature" in data and data["temperature"] is not None:
            agent.temperature = float(data["temperature"])
        if "is_active" in data and data["is_active"] is not None:
            agent.is_active = bool(data["is_active"])
        if "extra" in data and data["extra"] is not None:
            agent.extra = data["extra"]
        await self.session.flush()
        return agent

    async def delete(self, agent_id: str) -> None:
        agent = await self.get(agent_id)
        scenario_ids = (
            await self.session.execute(
                select(AgentScenario.id).where(AgentScenario.agent_id == agent_id)
            )
        ).scalars().all()
        if scenario_ids:
            binding_count = len(
                (
                    await self.session.execute(
                        select(LlmBinding.id).where(LlmBinding.scenario_id.in_(scenario_ids))
                    )
                ).scalars().all()
            )
            await record_change(
                self.session,
                actor=current_actor(),
                action="bulk_delete",
                resource_type="LlmBinding",
                resource_id=agent_id,
                label=agent.name,
                changes={"count": {"old": 0, "new": binding_count}},
                source="bulk",
            )
            await self.session.execute(
                sql_delete(LlmBinding).where(LlmBinding.scenario_id.in_(scenario_ids))
            )
        scope_count = len(
            (
                await self.session.execute(
                    select(AdminAgentScope.id).where(AdminAgentScope.agent_id == agent_id)
                )
            ).scalars().all()
        )
        await record_change(
            self.session,
            actor=current_actor(),
            action="bulk_delete",
            resource_type="AdminAgentScope",
            resource_id=agent_id,
            label=agent.name,
            changes={"count": {"old": 0, "new": scope_count}},
            source="bulk",
        )
        await self.session.execute(
            sql_delete(AdminAgentScope).where(AdminAgentScope.agent_id == agent_id)
        )
        end_user_count = len(
            (
                await self.session.execute(
                    select(EndUserAgent.id).where(EndUserAgent.agent_id == agent_id)
                )
            ).scalars().all()
        )
        await record_change(
            self.session,
            actor=current_actor(),
            action="bulk_delete",
            resource_type="EndUserAgent",
            resource_id=agent_id,
            label=agent.name,
            changes={"count": {"old": 0, "new": end_user_count}},
            source="bulk",
        )
        await self.session.execute(
            sql_delete(EndUserAgent).where(EndUserAgent.agent_id == agent_id)
        )
        await self.session.delete(agent)
        await self.session.flush()

    async def scenario_counts(self) -> dict[str, int]:
        rows = (
            await self.session.execute(
                select(AgentScenario.agent_id, func.count(AgentScenario.id)).group_by(AgentScenario.agent_id)
            )
        ).all()
        return {str(agent_id): int(count) for agent_id, count in rows}
