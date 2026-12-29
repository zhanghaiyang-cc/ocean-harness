"""Tool catalog: bound ids ∩ registry specs, minus plugin slots."""

from __future__ import annotations

from typing import Any

from loguru import logger

from app.core.config import settings
from app.mcp.models import (
    ORIGIN_KNOWLEDGE_BASE,
    ORIGIN_TENANT_PLUGIN,
    PIPELINE_PLUGIN_SLOT_ORDER,
    PLUGIN_TYPE_GATEKEEPER,
    PLUGIN_TYPE_REPLY_FINALIZER,
)
from app.mcp.registry import MCP_TOOLS
from app.pipeline.context import IntentItem, PipelineContext
from app.pipeline.stages import STAGE_PLANNER, STAGE_REVIEWER
from app.services.tool_configs import McpToolConfigService

SLOT_KEY_GATEKEEPER = PLUGIN_TYPE_GATEKEEPER
SLOT_KEY_PLANNER = STAGE_PLANNER
SLOT_KEY_REVIEWER = STAGE_REVIEWER
SLOT_KEY_REPLY_FINALIZER = PLUGIN_TYPE_REPLY_FINALIZER
SLOT_KEYS = PIPELINE_PLUGIN_SLOT_ORDER


def spec_name(spec: dict[str, Any]) -> str:
    return str(spec.get("name") or "")


def spec_annotations(spec: dict[str, Any]) -> dict[str, Any]:
    annotations = spec.get("annotations")
    return annotations if isinstance(annotations, dict) else {}


def is_deterministic_spec(spec: dict[str, Any]) -> bool:
    return bool(spec_annotations(spec).get("deterministicArguments"))


def is_parallel_safe(spec: dict[str, Any]) -> bool:
    """Explicit opt-in only; KB tools share the request AsyncSession and must stay serial."""
    annotations = spec_annotations(spec)
    return (
        annotations.get("parallelSafe") is True
        and annotations.get("readOnlyHint") is True
        and annotations.get("origin") != ORIGIN_KNOWLEDGE_BASE
    )


# Settings these config keys may be filled from instead of the admin DB row.
_CONFIG_SETTINGS_FALLBACK: dict[str, tuple[str, ...]] = {
    "amap_maps": ("amap_maps_api_key",),
    "pdd_selection": ("pdd_ddk_client_id", "pdd_ddk_client_secret", "pdd_ddk_pid"),
}


def _requires_config(tool_id: str) -> bool:
    definition = MCP_TOOLS.get_definition(tool_id)
    if definition is None:
        return False
    schema = definition.config_schema
    return isinstance(schema, dict) and bool(schema.get("required"))


def find_spec(candidates: list[dict[str, Any]], tool_id: str) -> dict[str, Any] | None:
    wanted = (tool_id or "").strip()
    if not wanted:
        return None
    for spec in candidates:
        if spec_name(spec) == wanted:
            return spec
    return None


class ToolCatalog:
    def __init__(
        self, scenario_tool_service: Any, config_service: Any | None = None
    ) -> None:
        self.scenario_tool_service = scenario_tool_service
        self.config_service = config_service

    async def _configured_ids(self, tool_ids: list[str]) -> set[str] | None:
        """Configured tool ids, or None when the check itself is unavailable."""
        service = self.config_service
        if service is None:
            session = getattr(self.scenario_tool_service, "session", None)
            if session is None:
                return None
            service = McpToolConfigService(session)
        try:
            configured = set(await service.configured_ids(tool_ids))
        except Exception as exc:  # noqa: BLE001 - availability check degrades open
            logger.warning("pipeline: tool config check failed: {}", exc)
            return None
        for tool_id in tool_ids:
            definition = MCP_TOOLS.get_definition(tool_id)
            if definition is None:
                continue
            fallback = _CONFIG_SETTINGS_FALLBACK.get(
                definition.config_key or definition.id
            )
            if fallback and all(
                str(getattr(settings, name, "") or "").strip() for name in fallback
            ):
                configured.add(tool_id)
        return configured

    async def load(self, ctx: PipelineContext) -> list[dict[str, Any]]:
        try:
            bound_ids = [
                str(item).strip()
                for item in await self.scenario_tool_service.list_bound_tool_ids(ctx.scenario_id)
            ]
        except Exception as exc:  # noqa: BLE001 - binding failure degrades to "not admitted"
            logger.warning(
                "pipeline: load scenario tool bindings failed: scenario_id={}, error={}",
                ctx.scenario_id,
                exc,
            )
            bound_ids = []
        bound = {item for item in bound_ids if item}
        slots: dict[str, str] = {}
        for tool_id in bound_ids:
            plugin_type = MCP_TOOLS.get_plugin_type(tool_id)
            if not plugin_type:
                continue
            if plugin_type in slots:
                logger.warning(
                    "pipeline: duplicate plugin binding: scenario_id={}, type={}, picked={}, ignored={}",
                    ctx.scenario_id,
                    plugin_type,
                    slots[plugin_type],
                    tool_id,
                )
                continue
            slots[plugin_type] = tool_id
        # 缺失/失效槽位回退内置默认：绝不让 missing_slots 打断会话
        try:
            from app.tenant_plugins import loader as tenant_loader
        except Exception:  # noqa: BLE001
            tenant_loader = None
        for slot in SLOT_KEYS:
            bound_id = slots.get(slot, "")
            unavailable = False
            if bound_id:
                definition = MCP_TOOLS.get_definition(bound_id)
                if definition is None:
                    unavailable = True
                elif definition.origin == ORIGIN_TENANT_PLUGIN and (
                    tenant_loader is None or not tenant_loader.is_loaded(bound_id)
                ):
                    unavailable = True
                if not unavailable:
                    continue
            default_id = MCP_TOOLS.get_default_plugin_id(slot)
            if default_id:
                slots[slot] = default_id
                ctx.trace(
                    "slot_fallback",
                    slot=slot,
                    reason="tenant_plugin_unavailable",
                    bound=bound_id,
                )
        ctx.pipeline_slots = slots

        candidates: list[dict[str, Any]] = []
        excluded_plugins: list[str] = []
        for spec in MCP_TOOLS.list_specs(include_hidden=True):
            name = spec_name(spec)
            if not name or name not in bound:
                continue
            # Scheduled-task tools must also be forbidden inside the scheduler's
            # own run mode to prevent recursion; that is a tool-declared property,
            # so the framework only consults the declaration.
            if MCP_TOOLS.is_forbidden_in_mode(name, ctx.execution_mode):
                ctx.trace("tool_forbidden", tool_id=name, execution_mode=ctx.execution_mode)
                continue
            # Every plugin is a fixed pipeline node, including duplicate bindings that
            # lost slot arbitration; plugins must never enter the business candidate pool.
            if MCP_TOOLS.get_plugin_type(name):
                excluded_plugins.append(name)
                continue
            candidates.append(spec)

        check_ids = [spec_name(spec) for spec in candidates if _requires_config(spec_name(spec))]
        unconfigured: list[str] = []
        if check_ids:
            configured = await self._configured_ids(check_ids)
            if configured is not None:
                unconfigured = sorted(set(check_ids) - configured)
                if unconfigured:
                    hidden = set(unconfigured)
                    candidates = [
                        spec for spec in candidates if spec_name(spec) not in hidden
                    ]
        ctx.trace(
            "tool_catalog",
            bound_ids=sorted(bound),
            candidate_names=[spec_name(spec) for spec in candidates],
            unconfigured_tools=unconfigured,
            plugins=slots,
            excluded_plugins=sorted(excluded_plugins),
        )
        return candidates

    def pick(
        self,
        ctx: PipelineContext,
        intent: IntentItem,
        candidates: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        wanted = (intent.tool_id or "").strip()
        if not wanted:
            self._warn(ctx, intent, "no_tool_requested")
            return None
        available = {spec_name(spec) for spec in candidates}
        if wanted not in available:
            self._warn(ctx, intent, "tool_id_not_available", requested=wanted)
            return None
        return find_spec(candidates, wanted)

    @staticmethod
    def _warn(ctx: PipelineContext, intent: IntentItem, code: str, **detail: Any) -> None:
        logger.warning(
            "pipeline tool catalog degraded: code={}, intent_type={}, scenario_id={}, {}",
            code,
            intent.intent_type,
            ctx.scenario_id,
            detail,
        )
        ctx.trace("tool_catalog_warning", code=code, intent_type=intent.intent_type, **detail)
