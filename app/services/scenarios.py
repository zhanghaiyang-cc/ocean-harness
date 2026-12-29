from __future__ import annotations

from typing import Any

from sqlalchemy import delete as sql_delete
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.core.scoping import scope_filter
from app.models.agent import Agent, AgentScenario
from app.models.end_user import Enterprise
from app.models.llm import LlmBinding
from app.services.a2a_expose import normalize_a2a_expose_config
from app.services.audit import current_actor, record_change
from app.services.counterpart_config import normalize_counterpart_config
from app.services.display_config import normalize_display_config
from app.services.mcp_expose import normalize_mcp_expose_config
from app.services.reply_format_config import normalize_reply_format_config
from app.services.terminal_config import normalize_terminal_config
from app.services.user_memory import normalize_memory_config


def _normalized_extra(extra: Any) -> Any:
    if not isinstance(extra, dict):
        return extra
    normalized = dict(extra)
    if "memory" in extra:
        normalized["memory"] = normalize_memory_config(extra, strict=True)
    if "display" in extra:
        normalized["display"] = normalize_display_config(extra, strict=True)
    if "mcp_expose" in extra:
        normalized["mcp_expose"] = normalize_mcp_expose_config(extra, strict=True)
    if "a2a_expose" in extra:
        normalized["a2a_expose"] = normalize_a2a_expose_config(extra, strict=True)
    if "terminal" in extra:
        normalized["terminal"] = normalize_terminal_config(extra, strict=True)
    if "reply_format" in extra:
        normalized["reply_format"] = normalize_reply_format_config(extra, strict=True)
    if "counterpart" in extra:
        normalized["counterpart"] = normalize_counterpart_config(extra, strict=True)
    return normalized


class ScenarioService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(
        self,
        *,
        agent_id: str = "",
        keyword: str = "",
        agent_ids: frozenset[str] | None = None,
    ) -> list[AgentScenario]:
        stmt = (
            select(AgentScenario)
            .where(*scope_filter(AgentScenario.agent_id, agent_ids))
            .order_by(AgentScenario.created_at.asc())
        )
        if agent_id.strip():
            stmt = stmt.where(AgentScenario.agent_id == agent_id.strip())
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            stmt = stmt.where(
                or_(AgentScenario.name.like(pattern), AgentScenario.description.like(pattern))
            )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get(self, scenario_id: str) -> AgentScenario:
        scenario = await self.session.get(AgentScenario, scenario_id)
        if scenario is None:
            raise ServiceError("scenario not found", 404)
        return scenario

    async def find_by_name(self, agent_id: str, name: str) -> AgentScenario | None:
        agent_id = (agent_id or "").strip()
        name = (name or "").strip()
        if not agent_id or not name:
            return None
        stmt = (
            select(AgentScenario)
            .where(AgentScenario.agent_id == agent_id, AgentScenario.name == name)
            .order_by(AgentScenario.created_at.asc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def create(self, data: dict[str, Any]) -> AgentScenario:
        agent_id = str(data.get("agent_id") or "").strip()
        if not agent_id:
            raise ServiceError("agent_id is required", 400)
        if await self.session.get(Agent, agent_id) is None:
            raise ServiceError("agent not found", 404)
        name = str(data.get("name") or "").strip()
        if not name:
            raise ServiceError("name is required", 400)
        extra = _normalized_extra(data.get("extra"))
        await self._validate_counterpart_enterprise(extra)
        scenario = AgentScenario(
            agent_id=agent_id,
            name=name,
            description=str(data.get("description") or ""),
            system_prompt=str(data.get("system_prompt") or ""),
            welcome_message=str(data.get("welcome_message") or ""),
            is_active=bool(data.get("is_active", True)),
            extra=extra,
        )
        self.session.add(scenario)
        await self.session.flush()
        await self.session.refresh(scenario)
        return scenario

    async def update(self, scenario_id: str, data: dict[str, Any]) -> AgentScenario:
        scenario = await self.get(scenario_id)
        for field in ("name", "description", "system_prompt", "welcome_message"):
            if field in data and data[field] is not None:
                value = str(data[field]).strip() if field == "name" else str(data[field])
                if field == "name" and not value:
                    raise ServiceError("name must not be empty", 400)
                setattr(scenario, field, value)
        if "is_active" in data and data["is_active"] is not None:
            scenario.is_active = bool(data["is_active"])
        if "agent_id" in data and data["agent_id"] and data["agent_id"] != scenario.agent_id:
            if await self.session.get(Agent, str(data["agent_id"])) is None:
                raise ServiceError("agent not found", 404)
            scenario.agent_id = str(data["agent_id"])
        if "extra" in data and data["extra"] is not None:
            extra = _normalized_extra(data["extra"])
            await self._validate_counterpart_enterprise(extra)
            scenario.extra = extra
        await self.session.flush()
        return scenario

    async def _validate_counterpart_enterprise(self, extra: Any) -> None:
        if not isinstance(extra, dict) or "counterpart" not in extra:
            return
        config = normalize_counterpart_config(extra, strict=False)
        if config["organization_source"] != "scenario_default":
            return
        enterprise_id = config["default_enterprise_id"]
        if not enterprise_id:
            return
        if await self.session.get(Enterprise, enterprise_id) is None:
            raise ServiceError(
                f"counterpart.default_enterprise_id not found: {enterprise_id}", 400
            )

    async def delete(self, scenario_id: str) -> None:
        scenario = await self.get(scenario_id)
        binding_count = len(
            (
                await self.session.execute(
                    select(LlmBinding.id).where(LlmBinding.scenario_id == scenario_id)
                )
            ).scalars().all()
        )
        await record_change(
            self.session,
            actor=current_actor(),
            action="bulk_delete",
            resource_type="LlmBinding",
            resource_id=scenario_id,
            label=scenario.name,
            changes={"count": {"old": 0, "new": binding_count}},
            source="bulk",
        )
        await self.session.execute(
            sql_delete(LlmBinding).where(LlmBinding.scenario_id == scenario_id)
        )
        await self.session.delete(scenario)
        await self.session.flush()

    async def default_for_agent(self, agent_id: str) -> AgentScenario | None:
        """Earliest-created active scenario; used when the caller omits ``scenario_id``."""
        stmt = (
            select(AgentScenario)
            .where(AgentScenario.agent_id == agent_id, AgentScenario.is_active.is_(True))
            .order_by(AgentScenario.created_at.asc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()
