import time
import uuid

from fastapi import APIRouter, Depends
from loguru import logger
from sqlalchemy import select

from app.api.deps import (
    CurrentPrincipal,
    SessionDep,
    ensure_scenario_in_scope,
    require_any_permission,
    require_permission,
)
from app.core.errors import ServiceError
from app.core.scoping import ensure_agent_in_scope
from app.core.usage import begin_request_scope, end_request_scope, flush_scope_safely
from app.mcp.models import PIPELINE_PLUGIN_SLOT_ORDER
from app.mcp.registry import MCP_TOOLS
from app.models.agent import Agent, AgentScenario
from app.models.base import utcnow
from app.schemas import (
    ExposeDescriptionOut,
    PromptOptimizeOut,
    ScenarioA2aExposeOut,
    ScenarioCounterpartOut,
    ScenarioCreate,
    ScenarioDisplayOut,
    ScenarioList,
    ScenarioMcpExposeOut,
    ScenarioMemoryOut,
    ScenarioOut,
    ScenarioPromptOptimizeRequest,
    ScenarioReplyFormatOut,
    ScenarioTerminalOut,
    ScenarioUpdate,
)
from app.services.a2a_expose import (
    DESCRIPTION_MAX_CHARS as A2A_DESCRIPTION_MAX_CHARS,
)
from app.services.a2a_expose import (
    TITLE_MAX_CHARS as A2A_TITLE_MAX_CHARS,
)
from app.services.a2a_expose import (
    new_agent_slug,
    normalize_a2a_expose_config,
)
from app.services.apps import ScenarioAppService
from app.services.counterpart_config import normalize_counterpart_config
from app.services.display_config import normalize_display_config
from app.services.mcp_expose import (
    DESCRIPTION_MAX_CHARS,
    TITLE_MAX_CHARS,
    generate_tool_slug,
    normalize_mcp_expose_config,
    scenario_tool_ids,
)
from app.services.prompt_optimizer import (
    optimize_agent_tool_description,
    optimize_scenario_prompt,
)
from app.services.reply_format_config import normalize_reply_format_config
from app.services.scenarios import ScenarioService
from app.services.terminal_config import normalize_terminal_config
from app.services.tool_bindings import ScenarioToolService
from app.services.user_memory import normalize_memory_config

router = APIRouter(prefix="/scenarios", tags=["scenarios"])

SCENARIO_VIEW = (
    "agent:view",
    "chat:debug",
    "model:view",
    "mcp:view",
    "app:view",
)


async def scenario_out(session, scenario) -> ScenarioOut:
    agent = await session.get(Agent, scenario.agent_id)
    tool_rows = await ScenarioToolService(session).list_rows(scenario.id)
    app_count = await ScenarioAppService(session).count(scenario.id)
    plugin_count = sum(1 for row in tool_rows if row.slot in PIPELINE_PLUGIN_SLOT_ORDER)
    return ScenarioOut.model_validate(scenario).model_copy(
        update={
            "agent_name": agent.name if agent else "",
            "tool_count": len(tool_rows) - plugin_count,
            "plugin_count": plugin_count,
            "app_count": app_count,
            "pipeline_slots": {
                row.slot: row.tool_id
                for row in tool_rows
                if row.slot in PIPELINE_PLUGIN_SLOT_ORDER
            },
            "memory": ScenarioMemoryOut(
                **normalize_memory_config(scenario.extra, strict=False)
            ),
            "display": ScenarioDisplayOut(
                **normalize_display_config(scenario.extra, strict=False)
            ),
            "mcp_expose": _mcp_expose_out(scenario),
            "a2a_expose": ScenarioA2aExposeOut(
                **normalize_a2a_expose_config(scenario.extra, strict=False)
            ),
            "terminal": ScenarioTerminalOut(
                **normalize_terminal_config(scenario.extra, strict=False)
            ),
            "reply_format": ScenarioReplyFormatOut(
                **normalize_reply_format_config(scenario.extra, strict=False)
            ),
            "counterpart": ScenarioCounterpartOut(
                **normalize_counterpart_config(scenario.extra, strict=False)
            ),
        }
    )


def _mcp_expose_out(scenario) -> ScenarioMcpExposeOut:
    cfg = normalize_mcp_expose_config(scenario.extra, strict=False)
    tool_ids = (
        scenario_tool_ids(cfg["tool_slug"]) if cfg["enabled"] and cfg["tool_slug"] else []
    )
    return ScenarioMcpExposeOut(**cfg, tool_ids=tool_ids)


async def _a2a_slug_in_use(session, slug: str, *, exclude_id: str) -> bool:
    rows = (
        await session.execute(
            select(AgentScenario.id, AgentScenario.extra).where(
                AgentScenario.id != exclude_id
            )
        )
    ).all()
    for _scenario_id, extra in rows:
        if normalize_a2a_expose_config(extra, strict=False)["agent_slug"] == slug:
            return True
    return False


async def _generate_unique_a2a_slug(session, *, exclude_id: str) -> str:
    for _ in range(8):
        slug = new_agent_slug()
        if not await _a2a_slug_in_use(session, slug, exclude_id=exclude_id):
            return slug
    raise ServiceError("A2A slug 生成失败，请重试", 500)


async def _build_a2a_expose_config(
    session,
    *,
    scenario: AgentScenario | None,
    payload,
    agent_id: str,
) -> dict[str, object]:
    if payload is None:
        return None
    prev = normalize_a2a_expose_config(
        scenario.extra if scenario is not None else None, strict=False
    )
    merged: dict[str, object] = {
        "enabled": bool(payload.enabled),
        "title": (payload.title or "").strip(),
        "description": (payload.description or "").strip(),
        "agent_slug": prev["agent_slug"],
        "generated_at": prev["generated_at"],
    }
    if not merged["enabled"]:
        return merged

    if not merged["title"]:
        raise ServiceError("开启 AtoA 暴露时展示名/说明必填", 400)
    if len(str(merged["title"])) > A2A_TITLE_MAX_CHARS:
        raise ServiceError("展示名最长 60 字", 400)

    if not merged["description"]:
        if scenario is not None:
            (
                agent_name,
                agent_description,
                scenario_name,
                scenario_description,
                scenario_prompt,
                tools,
                apps,
            ) = await _collect_expose_context(session, scenario)
        else:
            agent = await session.get(Agent, agent_id)
            agent_name = agent.name if agent else ""
            agent_description = agent.description if agent else ""
            scenario_name = merged["title"]
            scenario_description = ""
            scenario_prompt = ""
            tools = []
            apps = []
        try:
            generated = await optimize_agent_tool_description(
                agent_name=agent_name,
                agent_description=agent_description,
                scenario_name=scenario_name,
                scenario_description=scenario_description,
                scenario_prompt=scenario_prompt,
                tools=tools,
                apps=apps,
            )
        except Exception as exc:  # noqa: BLE001
            raise ServiceError("A2A 说明生成失败，请稍后重试", 502) from exc
        merged["description"] = generated.strip()
        merged["generated_at"] = utcnow().isoformat()

    if len(str(merged["description"])) > A2A_DESCRIPTION_MAX_CHARS:
        raise ServiceError("说明最长 800 字", 400)

    if not merged["agent_slug"]:
        exclude_id = scenario.id if scenario is not None else ""
        merged["agent_slug"] = await _generate_unique_a2a_slug(
            session, exclude_id=exclude_id
        )
    return merged


async def _collect_expose_context(
    session, scenario: AgentScenario
) -> tuple[str, str, str, str, str, list[tuple[str, str]], list[tuple[str, str]]]:
    agent = await session.get(Agent, scenario.agent_id)
    tool_service = ScenarioToolService(session)
    tools: list[tuple[str, str]] = []
    for row in await tool_service.list_rows(scenario.id):
        definition = MCP_TOOLS.get_definition(row.tool_id)
        if definition is None:
            continue
        tools.append((definition.title, definition.description))
    apps = [
        (app.name, app.description)
        for _binding, app in await ScenarioAppService(session).list_bindings(scenario.id)
    ]
    return (
        agent.name if agent else "",
        agent.description if agent else "",
        scenario.name,
        scenario.description,
        scenario.system_prompt,
        tools,
        apps,
    )


async def _slug_in_use(session, slug: str, *, exclude_id: str) -> bool:
    rows = (
        await session.execute(
            select(AgentScenario.id, AgentScenario.extra).where(
                AgentScenario.id != exclude_id
            )
        )
    ).all()
    for _scenario_id, extra in rows:
        if normalize_mcp_expose_config(extra, strict=False)["tool_slug"] == slug:
            return True
    return False


async def _generate_unique_slug(session, *, exclude_id: str) -> str:
    for _ in range(8):
        slug = generate_tool_slug()
        if not await _slug_in_use(session, slug, exclude_id=exclude_id):
            return slug
    raise ServiceError("工具 slug 生成失败，请重试", 500)


async def _build_expose_config(
    session,
    *,
    scenario: AgentScenario | None,
    payload,
    agent_id: str,
) -> dict[str, object] | None:
    """Merge the submitted expose config with stored slug/generation time."""
    if payload is None:
        return None
    prev = normalize_mcp_expose_config(
        scenario.extra if scenario is not None else None, strict=False
    )
    merged: dict[str, object] = {
        "enabled": bool(payload.enabled),
        "title": (payload.title or "").strip(),
        "description": (payload.description or "").strip(),
        "tool_slug": prev["tool_slug"],
        "generated_at": prev["generated_at"],
    }
    if not merged["enabled"]:
        return merged

    if not merged["title"]:
        raise ServiceError("开启 MCP 工具暴露时，工具展示名不能为空", 400)
    if len(str(merged["title"])) > TITLE_MAX_CHARS:
        raise ServiceError(f"工具展示名过长（≤{TITLE_MAX_CHARS} 字）", 400)

    if not merged["description"]:
        if scenario is not None:
            (
                agent_name,
                agent_description,
                scenario_name,
                scenario_description,
                scenario_prompt,
                tools,
                apps,
            ) = await _collect_expose_context(session, scenario)
        else:
            agent = await session.get(Agent, agent_id)
            agent_name = agent.name if agent else ""
            agent_description = agent.description if agent else ""
            scenario_name = merged["title"]
            scenario_description = ""
            scenario_prompt = ""
            tools = []
            apps = []
        generated = await optimize_agent_tool_description(
            agent_name=agent_name,
            agent_description=agent_description,
            scenario_name=scenario_name,
            scenario_description=scenario_description,
            scenario_prompt=scenario_prompt,
            tools=tools,
            apps=apps,
        )
        merged["description"] = generated.strip()
        merged["generated_at"] = utcnow().isoformat()

    if len(str(merged["description"])) > DESCRIPTION_MAX_CHARS:
        raise ServiceError(f"工具说明过长（≤{DESCRIPTION_MAX_CHARS} 字）", 400)

    if not merged["tool_slug"]:
        exclude_id = scenario.id if scenario is not None else ""
        merged["tool_slug"] = await _generate_unique_slug(session, exclude_id=exclude_id)
    return merged


async def _refresh_agent_scenario_tools() -> None:
    try:
        from app.mcp import agent_scenario_tools

        await agent_scenario_tools.refresh()
    except Exception as exc:  # noqa: BLE001 - 刷新失败不影响本次保存
        logger.warning(
            "[agent-scenario-tools] refresh after save failed: {}", str(exc)[:200]
        )


async def _refresh_a2a_tools() -> None:
    try:
        from app.mcp import a2a_tools

        await a2a_tools.refresh()
    except Exception as exc:  # noqa: BLE001 - 刷新失败不影响本次保存
        logger.warning("[a2a-tools] refresh after save failed: {}", str(exc)[:200])


@router.get(
    "",
    response_model=ScenarioList,
    dependencies=[Depends(require_any_permission(*SCENARIO_VIEW))],
)
async def list_scenarios(
    session: SessionDep,
    principal: CurrentPrincipal,
    agent_id: str = "",
    keyword: str = "",
) -> ScenarioList:
    if agent_id.strip():
        ensure_agent_in_scope(principal.agent_scope, agent_id.strip())
    scenarios = await ScenarioService(session).list(
        agent_id=agent_id,
        keyword=keyword,
        agent_ids=principal.agent_scope,
    )
    items = [await scenario_out(session, scenario) for scenario in scenarios]
    return ScenarioList(items=items, total=len(items))


@router.post(
    "",
    response_model=ScenarioOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def create_scenario(
    payload: ScenarioCreate, session: SessionDep, principal: CurrentPrincipal
) -> ScenarioOut:
    ensure_agent_in_scope(principal.agent_scope, payload.agent_id)
    data = payload.model_dump(exclude={"pipeline_slots"})
    memory = data.pop("memory", None)
    display = data.pop("display", None)
    terminal = data.pop("terminal", None)
    reply_format = data.pop("reply_format", None)
    counterpart = data.pop("counterpart", None)
    mcp_expose = payload.mcp_expose
    if mcp_expose is not None:
        data.pop("mcp_expose", None)
    a2a_expose = payload.a2a_expose
    if a2a_expose is not None:
        data.pop("a2a_expose", None)
    if any(
        item is not None
        for item in (
            memory,
            display,
            terminal,
            reply_format,
            counterpart,
            mcp_expose,
            a2a_expose,
        )
    ):
        base_extra = dict(data.get("extra") or {})
        if memory is not None:
            base_extra["memory"] = memory
            base_extra["memory"] = normalize_memory_config(base_extra, strict=True)
        if display is not None:
            base_extra["display"] = display
            base_extra["display"] = normalize_display_config(base_extra, strict=True)
        if terminal is not None:
            base_extra["terminal"] = terminal
            base_extra["terminal"] = normalize_terminal_config(base_extra, strict=True)
        if reply_format is not None:
            base_extra["reply_format"] = reply_format
            base_extra["reply_format"] = normalize_reply_format_config(base_extra, strict=True)
        if counterpart is not None:
            base_extra["counterpart"] = counterpart
            base_extra["counterpart"] = normalize_counterpart_config(base_extra, strict=True)
        if mcp_expose is not None:
            merged_expose = await _build_expose_config(
                session, scenario=None, payload=mcp_expose, agent_id=payload.agent_id
            )
            base_extra["mcp_expose"] = normalize_mcp_expose_config(
                {"mcp_expose": merged_expose}, strict=True
            )
        if a2a_expose is not None:
            merged_a2a = await _build_a2a_expose_config(
                session, scenario=None, payload=a2a_expose, agent_id=payload.agent_id
            )
            base_extra["a2a_expose"] = normalize_a2a_expose_config(
                {"a2a_expose": merged_a2a}, strict=True
            )
        data["extra"] = base_extra
    scenario = await ScenarioService(session).create(data)
    tool_service = ScenarioToolService(session)
    for slot, tool_id in payload.pipeline_slots.items():
        if slot not in PIPELINE_PLUGIN_SLOT_ORDER:
            raise ServiceError(f"unknown pipeline slot: {slot}", 400)
        if (tool_id or "").strip():
            await tool_service.bind(scenario.id, tool_id.strip(), slot=slot)
    await tool_service.ensure_defaults(scenario.id)
    await session.commit()
    if mcp_expose is not None:
        await _refresh_agent_scenario_tools()
    if a2a_expose is not None:
        await _refresh_a2a_tools()
    return await scenario_out(session, scenario)


@router.post(
    "/optimize-prompt",
    response_model=PromptOptimizeOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def optimize_prompt(
    payload: ScenarioPromptOptimizeRequest,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> PromptOptimizeOut:
    agent_name = ""
    agent_description = ""
    if payload.agent_id.strip():
        agent_id = payload.agent_id.strip()
        ensure_agent_in_scope(principal.agent_scope, agent_id)
        agent = await session.get(Agent, agent_id)
        if agent is None:
            raise ServiceError("Agent 不存在", 404)
        agent_name = agent.name
        agent_description = agent.description
    started = time.monotonic()
    scope, scope_token = begin_request_scope(
        request_id=uuid.uuid4().hex,
        pipeline="prompt_optimizer",
        action="scenario",
    )
    try:
        prompt = await optimize_scenario_prompt(
            agent_name=agent_name,
            agent_description=agent_description,
            name=payload.name,
            description=payload.description,
            system_prompt=payload.system_prompt,
        )
    except Exception as exc:
        if scope is not None:
            scope.status = "error"
            scope.error = str(exc)[:500]
        raise
    finally:
        await flush_scope_safely(
            session, scope, duration_ms=int((time.monotonic() - started) * 1000)
        )
        end_request_scope(scope_token)
    return PromptOptimizeOut(system_prompt=prompt)


@router.post(
    "/{scenario_id}/expose-description",
    response_model=ExposeDescriptionOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def expose_description(
    scenario_id: str, session: SessionDep, principal: CurrentPrincipal
) -> ExposeDescriptionOut:
    scenario = await ensure_scenario_in_scope(session, principal, scenario_id)
    (
        agent_name,
        agent_description,
        scenario_name,
        scenario_description,
        scenario_prompt,
        tools,
        apps,
    ) = await _collect_expose_context(session, scenario)
    started = time.monotonic()
    scope, scope_token = begin_request_scope(
        request_id=uuid.uuid4().hex,
        pipeline="agent_tool_description_optimizer",
        action="scenario",
    )
    try:
        description = await optimize_agent_tool_description(
            agent_name=agent_name,
            agent_description=agent_description,
            scenario_name=scenario_name,
            scenario_description=scenario_description,
            scenario_prompt=scenario_prompt,
            tools=tools,
            apps=apps,
        )
    except Exception as exc:
        if scope is not None:
            scope.status = "error"
            scope.error = str(exc)[:500]
        raise
    finally:
        await flush_scope_safely(
            session, scope, duration_ms=int((time.monotonic() - started) * 1000)
        )
        end_request_scope(scope_token)
    return ExposeDescriptionOut(description=description)


@router.post(
    "/{scenario_id}/a2a-description",
    response_model=ExposeDescriptionOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def a2a_description(
    scenario_id: str, session: SessionDep, principal: CurrentPrincipal
) -> ExposeDescriptionOut:
    scenario = await ensure_scenario_in_scope(session, principal, scenario_id)
    (
        agent_name,
        agent_description,
        scenario_name,
        scenario_description,
        scenario_prompt,
        tools,
        apps,
    ) = await _collect_expose_context(session, scenario)
    started = time.monotonic()
    scope, scope_token = begin_request_scope(
        request_id=uuid.uuid4().hex,
        pipeline="agent_tool_description_optimizer",
        action="scenario",
    )
    try:
        description = await optimize_agent_tool_description(
            agent_name=agent_name,
            agent_description=agent_description,
            scenario_name=scenario_name,
            scenario_description=scenario_description,
            scenario_prompt=scenario_prompt,
            tools=tools,
            apps=apps,
        )
    except Exception as exc:
        if scope is not None:
            scope.status = "error"
            scope.error = str(exc)[:500]
        raise ServiceError("A2A 说明生成失败，请稍后重试", 502) from exc
    finally:
        await flush_scope_safely(
            session, scope, duration_ms=int((time.monotonic() - started) * 1000)
        )
        end_request_scope(scope_token)
    return ExposeDescriptionOut(description=description)


@router.get(
    "/{scenario_id}",
    response_model=ScenarioOut,
    dependencies=[Depends(require_any_permission(*SCENARIO_VIEW))],
)
async def get_scenario(
    scenario_id: str, session: SessionDep, principal: CurrentPrincipal
) -> ScenarioOut:
    scenario = await ensure_scenario_in_scope(session, principal, scenario_id)
    return await scenario_out(session, scenario)


@router.put(
    "/{scenario_id}",
    response_model=ScenarioOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def update_scenario(
    scenario_id: str,
    payload: ScenarioUpdate,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> ScenarioOut:
    scenario = await ensure_scenario_in_scope(session, principal, scenario_id)
    data = payload.model_dump(exclude_unset=True)
    memory = data.pop("memory", None)
    display = data.pop("display", None)
    terminal = data.pop("terminal", None)
    reply_format = data.pop("reply_format", None)
    counterpart = data.pop("counterpart", None)
    expose_payload = payload.mcp_expose if "mcp_expose" in data else None
    data.pop("mcp_expose", None)
    a2a_payload = payload.a2a_expose if "a2a_expose" in data else None
    data.pop("a2a_expose", None)
    if any(
        item is not None
        for item in (
            memory,
            display,
            terminal,
            reply_format,
            counterpart,
            expose_payload,
            a2a_payload,
        )
    ):
        base_extra = dict(data.get("extra") or scenario.extra or {})
        if memory is not None:
            base_extra["memory"] = memory
            base_extra["memory"] = normalize_memory_config(base_extra, strict=True)
        if display is not None:
            base_extra["display"] = display
            base_extra["display"] = normalize_display_config(base_extra, strict=True)
        if terminal is not None:
            base_extra["terminal"] = terminal
            base_extra["terminal"] = normalize_terminal_config(base_extra, strict=True)
        if reply_format is not None:
            base_extra["reply_format"] = reply_format
            base_extra["reply_format"] = normalize_reply_format_config(base_extra, strict=True)
        if counterpart is not None:
            base_extra["counterpart"] = counterpart
            base_extra["counterpart"] = normalize_counterpart_config(base_extra, strict=True)
        if expose_payload is not None:
            target_agent_id = str(data.get("agent_id") or scenario.agent_id)
            merged_expose = await _build_expose_config(
                session, scenario=scenario, payload=expose_payload, agent_id=target_agent_id
            )
            base_extra["mcp_expose"] = normalize_mcp_expose_config(
                {"mcp_expose": merged_expose}, strict=True
            )
        if a2a_payload is not None:
            target_agent_id = str(data.get("agent_id") or scenario.agent_id)
            merged_a2a = await _build_a2a_expose_config(
                session, scenario=scenario, payload=a2a_payload, agent_id=target_agent_id
            )
            base_extra["a2a_expose"] = normalize_a2a_expose_config(
                {"a2a_expose": merged_a2a}, strict=True
            )
        data["extra"] = base_extra
    if data.get("agent_id") and data["agent_id"] != scenario.agent_id:
        ensure_agent_in_scope(principal.agent_scope, data["agent_id"])
    scenario = await ScenarioService(session).update(scenario_id, data)
    await session.commit()
    if expose_payload is not None:
        await _refresh_agent_scenario_tools()
    if a2a_payload is not None:
        await _refresh_a2a_tools()
    return await scenario_out(session, scenario)


@router.delete(
    "/{scenario_id}", dependencies=[Depends(require_permission("agent:manage"))]
)
async def delete_scenario(
    scenario_id: str, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    await ScenarioService(session).delete(scenario_id)
    await session.commit()
    return {"ok": True}