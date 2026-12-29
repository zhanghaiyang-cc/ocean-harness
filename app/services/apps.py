from __future__ import annotations

from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.mcp.models import ORIGIN_AGENT_SCENARIO, ORIGIN_TENANT_PLUGIN
from app.mcp.registry import MCP_TOOLS
from app.models.agent import AgentScenario
from app.models.app import App, ScenarioApp
from app.models.tool_binding import ScenarioTool
from app.services.audit import current_actor, record_change

MAX_RULES_CHARS = 4096


def validate_tool_ids(tool_ids: list[str]) -> list[str]:
    """Keep only bindable business tools; reject plugins and agent-scenario tools."""
    cleaned = list(dict.fromkeys(str(item).strip() for item in tool_ids or [] if str(item).strip()))
    for tool_id in cleaned:
        definition = MCP_TOOLS.get_definition(tool_id)
        if definition is None:
            raise ServiceError(f"工具不可用：{tool_id}", 400)
        if definition.plugin_type:
            raise ServiceError(f"应用不能引用管道插件：{tool_id}", 400)
        if definition.origin in {ORIGIN_TENANT_PLUGIN, ORIGIN_AGENT_SCENARIO}:
            raise ServiceError(f"应用不能引用插件或场景生成工具：{tool_id}", 400)
    return cleaned


class AppService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(self, *, keyword: str = "") -> list[App]:
        stmt = select(App).order_by(App.sort.asc(), App.created_at.desc())
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            stmt = stmt.where(or_(App.name.like(pattern), App.description.like(pattern)))
        return list((await self.session.execute(stmt)).scalars().all())

    async def get(self, app_id: str) -> App:
        app = await self.session.get(App, app_id)
        if app is None:
            raise ServiceError("app not found", 404)
        return app

    async def create(self, data: dict[str, Any]) -> App:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ServiceError("name is required", 400)
        existing = (
            await self.session.execute(select(App).where(App.name == name))
        ).scalar_one_or_none()
        if existing is not None:
            raise ServiceError("app name already exists", 409)
        rules = str(data.get("planner_rules") or "")
        if len(rules) > MAX_RULES_CHARS:
            raise ServiceError(f"应用规则超过 {MAX_RULES_CHARS} 字符上限", 400)
        app = App(
            name=name,
            description=str(data.get("description") or ""),
            planner_rules=rules,
            tool_ids=validate_tool_ids(list(data.get("tool_ids") or [])),
            is_active=bool(data.get("is_active", True)),
            sort=int(data.get("sort") or 0),
        )
        self.session.add(app)
        await self.session.flush()
        await self.session.refresh(app)
        return app

    async def update(self, app_id: str, data: dict[str, Any]) -> App:
        app = await self.get(app_id)
        if "name" in data and data["name"] is not None:
            name = str(data["name"]).strip()
            if not name:
                raise ServiceError("name must not be empty", 400)
            existing = (
                await self.session.execute(
                    select(App).where(App.name == name, App.id != app.id)
                )
            ).scalar_one_or_none()
            if existing is not None:
                raise ServiceError("app name already exists", 409)
            app.name = name
        if "description" in data and data["description"] is not None:
            app.description = str(data["description"])
        if "planner_rules" in data and data["planner_rules"] is not None:
            rules = str(data["planner_rules"])
            if len(rules) > MAX_RULES_CHARS:
                raise ServiceError(f"应用规则超过 {MAX_RULES_CHARS} 字符上限", 400)
            app.planner_rules = rules
        if "tool_ids" in data and data["tool_ids"] is not None:
            app.tool_ids = validate_tool_ids(list(data["tool_ids"]))
        if "is_active" in data and data["is_active"] is not None:
            app.is_active = bool(data["is_active"])
        if "sort" in data and data["sort"] is not None:
            app.sort = int(data["sort"])
        await self.session.flush()
        return app

    async def delete(self, app_id: str) -> None:
        app = await self.get(app_id)
        await self.session.delete(app)
        await self.session.flush()


class ScenarioAppService:
    """Install/uninstall apps on a scenario, keeping tool ownership converged."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _ensure_scenario(self, scenario_id: str) -> AgentScenario:
        scenario = await self.session.get(AgentScenario, scenario_id)
        if scenario is None:
            raise ServiceError("scenario not found", 404)
        return scenario

    async def list_bindings(self, scenario_id: str) -> list[tuple[ScenarioApp, App]]:
        rows = (
            await self.session.execute(
                select(ScenarioApp, App)
                .join(App, App.id == ScenarioApp.app_id)
                .where(ScenarioApp.scenario_id == scenario_id)
                .order_by(ScenarioApp.sort.asc(), App.sort.asc(), App.name.asc())
            )
        ).all()
        return [(binding, app) for binding, app in rows]

    async def enabled_rules(self, scenario_id: str) -> list[dict[str, Any]]:
        """Planner guidance from enabled apps, ordered by scenario binding sort."""
        rules: list[dict[str, Any]] = []
        for binding, app in await self.list_bindings(scenario_id):
            if not binding.is_enabled or not app.is_active:
                continue
            text = (app.planner_rules or "").strip()
            if not text:
                continue
            rules.append({"id": app.id, "name": app.name, "rules": text})
        return rules

    async def _binding_row(self, scenario_id: str, app_id: str) -> ScenarioApp | None:
        return (
            await self.session.execute(
                select(ScenarioApp).where(
                    ScenarioApp.scenario_id == scenario_id, ScenarioApp.app_id == app_id
                )
            )
        ).scalar_one_or_none()

    async def _tool_row(self, scenario_id: str, tool_id: str) -> ScenarioTool | None:
        return (
            await self.session.execute(
                select(ScenarioTool).where(
                    ScenarioTool.scenario_id == scenario_id, ScenarioTool.tool_id == tool_id
                )
            )
        ).scalar_one_or_none()

    async def install(self, scenario_id: str, app_id: str, *, sort: int = 0) -> ScenarioApp:
        """Materialize the app's tools onto the scenario, claiming manual rows."""
        await self._ensure_scenario(scenario_id)
        app = await self.session.get(App, app_id)
        if app is None:
            raise ServiceError("app not found", 404)
        tool_ids = validate_tool_ids(app.tool_ids_list())

        # Pre-check conflicts before writing anything so a failure is atomic.
        for tool_id in tool_ids:
            existing = await self._tool_row(scenario_id, tool_id)
            if existing is not None and existing.app_id and existing.app_id != app_id:
                raise ServiceError(
                    f"工具 {tool_id} 已被其他应用占用，请先卸载该应用", 409
                )

        async with self.session.begin_nested():
            for tool_id in tool_ids:
                existing = await self._tool_row(scenario_id, tool_id)
                if existing is None:
                    self.session.add(
                        ScenarioTool(
                            scenario_id=scenario_id,
                            tool_id=tool_id,
                            slot="",
                            stage="execute",
                            sort=sort,
                            is_enabled=True,
                            app_id=app.id,
                            claimed_from_manual=False,
                        )
                    )
                else:
                    existing.app_id = app.id
                    existing.claimed_from_manual = True
                    existing.is_enabled = True
            binding = await self._binding_row(scenario_id, app_id)
            if binding is None:
                binding = ScenarioApp(
                    scenario_id=scenario_id, app_id=app_id, is_enabled=True, sort=sort
                )
                self.session.add(binding)
            else:
                binding.is_enabled = True
                binding.sort = sort
            await self.session.flush()
        await self.session.refresh(binding)
        return binding

    async def _release_tools(self, scenario_id: str, app_id: str) -> None:
        rows = (
            await self.session.execute(
                select(ScenarioTool).where(
                    ScenarioTool.scenario_id == scenario_id, ScenarioTool.app_id == app_id
                )
            )
        ).scalars().all()
        for row in rows:
            if row.claimed_from_manual:
                row.app_id = ""
                row.claimed_from_manual = False
            else:
                await self.session.delete(row)
        await self.session.flush()

    async def uninstall(self, scenario_id: str, app_id: str) -> None:
        await self._ensure_scenario(scenario_id)
        binding = await self._binding_row(scenario_id, app_id)
        if binding is None:
            raise ServiceError("该场景未安装此应用", 404)
        async with self.session.begin_nested():
            await self._release_tools(scenario_id, app_id)
            await self.session.delete(binding)
        await self.session.flush()

    async def set_enabled(self, scenario_id: str, app_id: str, enabled: bool) -> ScenarioApp:
        await self._ensure_scenario(scenario_id)
        binding = await self._binding_row(scenario_id, app_id)
        if binding is None:
            raise ServiceError("该场景未安装此应用", 404)
        if enabled:
            return await self.install(scenario_id, app_id, sort=binding.sort)
        async with self.session.begin_nested():
            await self._release_tools(scenario_id, app_id)
            binding.is_enabled = False
            await self.session.flush()
        return binding

    async def remove_app_everywhere(self, app_id: str) -> None:
        """Detach an app from every scenario before deleting it."""
        bindings = (
            await self.session.execute(
                select(ScenarioApp).where(ScenarioApp.app_id == app_id)
            )
        ).scalars().all()
        for binding in bindings:
            await self._release_tools(binding.scenario_id, app_id)
            await self.session.delete(binding)
        await self.session.flush()

    async def tool_owner_map(self, scenario_id: str) -> dict[str, str]:
        rows = (
            await self.session.execute(
                select(ScenarioTool.tool_id, ScenarioTool.app_id).where(
                    ScenarioTool.scenario_id == scenario_id, ScenarioTool.app_id != ""
                )
            )
        ).all()
        return {tool_id: app_id for tool_id, app_id in rows}

    async def count(self, scenario_id: str) -> int:
        rows = await self.session.execute(
            select(ScenarioApp.id).where(ScenarioApp.scenario_id == scenario_id)
        )
        return len(rows.scalars().all())


async def clear_scenario_apps(session: AsyncSession, scenario_id: str) -> None:
    """Utility used by scenario teardown paths in tests/ops."""
    scenario = await session.get(AgentScenario, scenario_id)
    app_count = len(
        (
            await session.execute(
                select(ScenarioApp.id).where(ScenarioApp.scenario_id == scenario_id)
            )
        ).scalars().all()
    )
    await record_change(
        session,
        actor=current_actor(),
        action="bulk_delete",
        resource_type="ScenarioApp",
        resource_id=scenario_id,
        label=scenario.name if scenario is not None else "",
        changes={"count": {"old": 0, "new": app_count}},
        source="bulk",
    )
    await session.execute(delete(ScenarioApp).where(ScenarioApp.scenario_id == scenario_id))
    await session.flush()
