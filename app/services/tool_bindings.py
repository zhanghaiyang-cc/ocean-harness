from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.mcp.models import (
    ORIGIN_A2A_AGENT,
    ORIGIN_AGENT_SCENARIO,
    ORIGIN_TENANT_PLUGIN,
    PIPELINE_PLUGIN_SLOT_ORDER,
    PLUGIN_TYPE_GATEKEEPER,
    PLUGIN_TYPE_REPLY_FINALIZER,
)
from app.mcp.registry import MCP_TOOLS
from app.mcp.result_modes import effective_result_mode
from app.models.a2a_binding_config import A2aBindingConfig
from app.models.agent import AgentScenario
from app.models.tool_binding import ScenarioTool
from app.pipeline.stages import PIPELINE_STAGES, stage_display_title
from app.services.a2a_expose import normalize_a2a_expose_config
from app.services.mcp_expose import normalize_mcp_expose_config

PIPELINE_PLUGIN_STAGE = "execute"
SLOT_SORT: dict[str, int] = {
    PLUGIN_TYPE_GATEKEEPER: 40,
    PLUGIN_TYPE_REPLY_FINALIZER: 44,
}


class ScenarioToolService:
    """Binding storage plus the runtime candidate source used by the pipeline."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _ensure_scenario(self, scenario_id: str) -> AgentScenario:
        scenario = await self.session.get(AgentScenario, scenario_id)
        if scenario is None:
            raise ServiceError("scenario not found", 404)
        return scenario

    async def _scenario_for_agent_tool(self, tool_id: str) -> str | None:
        """Find the scenario whose extra.mcp_expose.tool_slug generated this tool id."""
        slug = tool_id.removeprefix("ag_")
        for suffix in ("_run", "_submit"):
            if slug.endswith(suffix):
                slug = slug[: -len(suffix)]
                break
        rows = (await self.session.execute(select(AgentScenario))).scalars().all()
        for scenario in rows:
            cfg = normalize_mcp_expose_config(scenario.extra, strict=False)
            if cfg["tool_slug"] and cfg["tool_slug"] == slug:
                return scenario.id
        return None

    async def _scenario_for_a2a_tool(self, tool_id: str) -> str | None:
        """Find the scenario whose extra.a2a_expose.agent_slug generated this tool id."""
        slug = tool_id.removeprefix("a2a_")
        if not slug:
            return None
        rows = (await self.session.execute(select(AgentScenario))).scalars().all()
        for scenario in rows:
            cfg = normalize_a2a_expose_config(scenario.extra, strict=False)
            if cfg["agent_slug"] and cfg["agent_slug"] == slug:
                return scenario.id
        return None

    async def list_rows(self, scenario_id: str) -> list[ScenarioTool]:
        await self._ensure_scenario(scenario_id)
        rows = (
            await self.session.execute(
                select(ScenarioTool)
                .where(ScenarioTool.scenario_id == scenario_id)
                .order_by(ScenarioTool.sort.asc(), ScenarioTool.id.asc())
            )
        ).scalars().all()
        return list(rows)

    async def list_bound_tool_ids(self, scenario_id: str) -> list[str]:
        rows = await self.list_rows(scenario_id)
        return [row.tool_id for row in rows if row.is_enabled and row.tool_id]

    async def bind(
        self,
        scenario_id: str,
        tool_id: str,
        *,
        slot: str = "",
        stage: str = "execute",
        sort: int = 0,
    ) -> ScenarioTool:
        scenario = await self._ensure_scenario(scenario_id)
        definition = MCP_TOOLS.get_definition(tool_id.strip())
        if definition is None:
            raise ServiceError("mcp tool not found", 404)
        if definition.origin == ORIGIN_TENANT_PLUGIN:
            owner_agent_id = definition.id.removeprefix("tp_")[:36]
            if owner_agent_id != scenario.agent_id:
                raise ServiceError("插件不属于该场景的 agent", 403)
        if definition.origin == ORIGIN_AGENT_SCENARIO and definition.id.startswith("ag_"):
            generated_by = await self._scenario_for_agent_tool(definition.id)
            if generated_by is not None and generated_by == scenario_id:
                raise ServiceError("不能把工具绑定回生成它的场景", 400)
        if definition.origin == ORIGIN_A2A_AGENT and definition.id.startswith("a2a_"):
            generated_by = await self._scenario_for_a2a_tool(definition.id)
            if generated_by is not None and generated_by == scenario_id:
                raise ServiceError("不能把工具绑定回生成它的场景", 400)
        plugin_type = definition.plugin_type
        if plugin_type:
            if slot and slot != plugin_type:
                raise ServiceError(
                    f"plugin '{tool_id}' belongs to slot '{plugin_type}', not '{slot}'", 400
                )
            slot = plugin_type
            stage = PIPELINE_PLUGIN_STAGE
            sort = int(sort or SLOT_SORT.get(plugin_type, 0))
            # One handler per slot: binding a scenario plugin replaces the current one.
            others = (
                await self.session.execute(
                    select(ScenarioTool).where(
                        ScenarioTool.scenario_id == scenario_id,
                        ScenarioTool.slot == plugin_type,
                        ScenarioTool.tool_id != tool_id,
                    )
                )
            ).scalars().all()
            for row in others:
                await self.session.delete(row)
            await self.session.flush()
        elif slot:
            raise ServiceError("only pipeline plugins may carry a slot", 400)

        existing = (
            await self.session.execute(
                select(ScenarioTool).where(
                    ScenarioTool.scenario_id == scenario_id, ScenarioTool.tool_id == tool_id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.app_id:
                raise ServiceError(
                    f"工具 {tool_id} 由应用占用，请先停用或卸载该应用", 409
                )
            existing.slot = slot
            existing.stage = stage or existing.stage
            existing.sort = int(sort)
            existing.is_enabled = True
            await self.session.flush()
            return existing

        binding = ScenarioTool(
            scenario_id=scenario_id,
            tool_id=tool_id,
            slot=slot,
            stage=stage or "execute",
            sort=int(sort),
            is_enabled=True,
        )
        self.session.add(binding)
        await self.session.flush()
        await self.session.refresh(binding)
        return binding

    async def unbind(self, scenario_id: str, binding_id: int) -> None:
        binding = await self.session.get(ScenarioTool, binding_id)
        if binding is None or binding.scenario_id != scenario_id:
            raise ServiceError("binding not found", 404)
        if binding.app_id:
            raise ServiceError("该工具由应用占用，请先停用或卸载对应应用", 409)
        if binding.slot in PIPELINE_PLUGIN_SLOT_ORDER:
            raise ServiceError(
                f"槽位「{stage_display_title(binding.slot)}」必须保留一个实现，请替换为其他插件",
                409,
            )
        config_row = (
            await self.session.execute(
                select(A2aBindingConfig).where(
                    A2aBindingConfig.scenario_id == scenario_id,
                    A2aBindingConfig.tool_id == binding.tool_id,
                )
            )
        ).scalar_one_or_none()
        if config_row is not None:
            await self.session.delete(config_row)
        await self.session.delete(binding)
        await self.session.flush()

    async def ensure_defaults(self, scenario_id: str) -> dict[str, Any]:
        await self._ensure_scenario(scenario_id)
        rows = await self.list_rows(scenario_id)
        bound_slots = {row.slot for row in rows if row.slot}
        created: list[ScenarioTool] = []
        already: list[ScenarioTool] = []
        missing: list[str] = []
        for slot in PIPELINE_PLUGIN_SLOT_ORDER:
            current = [row for row in rows if row.slot == slot]
            if current:
                already.extend(current)
                continue
            default_id = MCP_TOOLS.get_default_plugin_id(slot)
            if not default_id:
                missing.append(slot)
                continue
            created.append(await self.bind(scenario_id, default_id))
        return {
            "created": created,
            "already_bound": already,
            "missing_default_slots": missing,
            "bound_slots": sorted(bound_slots | {row.slot for row in created}),
        }

    def available_tools(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for tool in MCP_TOOLS.tools:
            items.append(
                {
                    "id": tool.id,
                    "name": tool.title,
                    "description": tool.description,
                    "remark": tool.remark,
                    "input_schema": tool.input_schema,
                    "plugin_type": tool.plugin_type,
                    "capability_type": tool.capability_type,
                    "is_pipeline_default": tool.is_pipeline_default,
                    "output_channel": tool.output_channel,
                    "hidden_from_search": tool.hidden_from_search,
                    "result_mode": effective_result_mode(tool.id, tool.result_mode),
                    "origin": tool.origin,
                    "origin_name": tool.origin_name,
                    "config_schema": tool.config_schema or {},
                }
            )
        return items

    def slot_catalog(self) -> list[dict[str, Any]]:
        slots: list[dict[str, Any]] = []
        for stage in PIPELINE_STAGES:
            plugin_ids = (
                MCP_TOOLS.list_ids_by_plugin_type(stage.plugin_type)
                if stage.plugin_type
                else []
            )
            default_plugin_id = (
                MCP_TOOLS.get_default_plugin_id(stage.plugin_type)
                if stage.plugin_type
                else ""
            )
            slots.append(
                {
                    "key": stage.key,
                    "order": stage.order,
                    "mark": stage.mark,
                    "title": f"{stage.mark} {stage.title}",
                    "description": stage.description,
                    "built_in": stage.built_in,
                    "implementation": stage.implementation,
                    "plugin_type": stage.plugin_type,
                    "plugin_ids": plugin_ids,
                    "default_plugin_id": default_plugin_id,
                    "model_call_points": list(stage.model_call_points),
                }
            )
        return slots
