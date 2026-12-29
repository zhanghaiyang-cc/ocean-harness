from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.api.deps import (
    CurrentPrincipal,
    CurrentUser,
    SessionDep,
    ensure_scenario_in_scope,
    require_any_permission,
    require_permission,
)
from app.core.errors import ServiceError
from app.core.scoping import scope_filter
from app.mcp.registry import MCP_TOOLS
from app.mcp.result_modes import effective_result_mode
from app.models.a2a_binding_config import A2aBindingConfig
from app.models.agent import Agent, AgentScenario
from app.models.tool_binding import ScenarioTool
from app.schemas import (
    A2aBindingConfigIn,
    A2aBindingConfigOut,
    A2aCandidateOut,
    PipelineDefaultsResult,
    ToolBindingCreate,
    ToolBindingList,
    ToolBindingOut,
    ToolCatalogOut,
    ToolConfigOut,
    ToolConfigUpdate,
    ToolResultModeOut,
    ToolResultModeUpdate,
    ToolTagRename,
    ToolTagRenameOut,
    ToolTagsOut,
    ToolTagsUpdate,
)
from app.services.a2a_expose import (
    REASONING_LEVELS,
    a2a_tool_id,
    normalize_a2a_expose_config,
)
from app.services.tool_bindings import ScenarioToolService
from app.services.tool_configs import McpToolConfigService
from app.services.tool_result_modes import ToolResultModeService
from app.services.tool_tags import ToolTagService

router = APIRouter(tags=["tools"])

TOOL_VIEW = ("mcp:view", "plugin:view", "agent:view")


def binding_out(row: ScenarioTool) -> ToolBindingOut:
    definition = MCP_TOOLS.get_definition(row.tool_id)
    if definition is None and row.tool_id.startswith("ag_"):
        stale = True
    elif definition is None and row.tool_id.startswith("a2a_"):
        stale = True
    else:
        stale = False
    return ToolBindingOut(
        id=row.id,
        scenario_id=row.scenario_id,
        tool_id=row.tool_id,
        title=definition.title if definition else row.tool_id,
        description=definition.description if definition else "",
        plugin_type=definition.plugin_type if definition else "",
        slot=row.slot,
        capability_type=definition.capability_type if definition else "",
        is_pipeline_default=definition.is_pipeline_default if definition else False,
        output_channel=definition.output_channel if definition else "",
        hidden_from_search=definition.hidden_from_search if definition else False,
        result_mode=(
            effective_result_mode(definition.id, definition.result_mode)
            if definition
            else ""
        ),
        stage=row.stage,
        sort=row.sort,
        is_enabled=row.is_enabled,
        stale=stale,
        app_id=row.app_id or "",
        claimed_from_manual=bool(row.claimed_from_manual),
    )


@router.get(
    "/tools",
    response_model=ToolCatalogOut,
    dependencies=[Depends(require_any_permission(*TOOL_VIEW))],
)
async def tool_catalog(session: SessionDep, _user: CurrentUser) -> ToolCatalogOut:
    service = ScenarioToolService(session)
    tags_by_tool = await ToolTagService(session).list_map()
    items = service.available_tools()
    configured = await McpToolConfigService(session).configured_ids(
        [str(item["id"]) for item in items]
    )
    for item in items:
        item["tags"] = tags_by_tool.get(item["id"], [])
        item["config_configured"] = str(item["id"]) in configured
    return ToolCatalogOut(
        items=items,
        slots=service.slot_catalog(),
        all_tags=sorted({tag for tags in tags_by_tool.values() for tag in tags}),
    )


@router.get(
    "/tools/{tool_id}/config",
    response_model=ToolConfigOut,
    dependencies=[Depends(require_any_permission(*TOOL_VIEW))],
)
async def get_tool_config(
    tool_id: str, session: SessionDep, _user: CurrentUser
) -> ToolConfigOut:
    return ToolConfigOut(**await McpToolConfigService(session).get_public(tool_id))


@router.put(
    "/tools/{tool_id}/config",
    response_model=ToolConfigOut,
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def update_tool_config(
    tool_id: str,
    payload: ToolConfigUpdate,
    session: SessionDep,
    _user: CurrentUser,
) -> ToolConfigOut:
    service = McpToolConfigService(session)
    result = await service.save(tool_id, payload.values)
    await session.commit()
    return ToolConfigOut(**result)


@router.put(
    "/tools/{tool_id}/result-mode",
    response_model=ToolResultModeOut,
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def update_tool_result_mode(
    tool_id: str,
    payload: ToolResultModeUpdate,
    session: SessionDep,
    _user: CurrentUser,
) -> ToolResultModeOut:
    from app.mcp import result_modes

    mode = await ToolResultModeService(session).set_result_mode(tool_id, payload.result_mode)
    await session.commit()
    await result_modes.load()
    return ToolResultModeOut(tool_id=tool_id, result_mode=mode)


@router.put(
    "/tools/{tool_id}/tags",
    response_model=ToolTagsOut,
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def update_tool_tags(
    tool_id: str,
    payload: ToolTagsUpdate,
    session: SessionDep,
    _user: CurrentUser,
) -> ToolTagsOut:
    tags = await ToolTagService(session).set_tags(tool_id, payload.tags)
    await session.commit()
    return ToolTagsOut(tool_id=tool_id, tags=tags)


@router.post(
    "/tools/tags/rename",
    response_model=ToolTagRenameOut,
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def rename_tool_tag(
    payload: ToolTagRename,
    session: SessionDep,
    _user: CurrentUser,
) -> ToolTagRenameOut:
    affected = await ToolTagService(session).rename_tag(payload.old_tag, payload.new_tag)
    await session.commit()
    return ToolTagRenameOut(
        old_tag=payload.old_tag.strip(),
        new_tag=payload.new_tag.strip(),
        affected_tools=affected,
    )


@router.get(
    "/scenarios/{scenario_id}/tools",
    response_model=ToolBindingList,
    dependencies=[Depends(require_any_permission(*TOOL_VIEW))],
)
async def list_bindings(
    scenario_id: str, session: SessionDep, principal: CurrentPrincipal
) -> ToolBindingList:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    rows = await ScenarioToolService(session).list_rows(scenario_id)
    return ToolBindingList(items=[binding_out(row) for row in rows])


@router.post(
    "/scenarios/{scenario_id}/tools",
    response_model=ToolBindingOut,
    dependencies=[
        Depends(require_permission("agent:manage")),
        Depends(require_permission("mcp:view")),
    ],
)
async def bind_tool(
    scenario_id: str,
    payload: ToolBindingCreate,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> ToolBindingOut:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    row = await ScenarioToolService(session).bind(
        scenario_id,
        payload.tool_id,
        slot=payload.slot,
        stage=payload.stage,
        sort=payload.sort,
    )
    await session.commit()
    return binding_out(row)


@router.delete(
    "/scenarios/{scenario_id}/tools/{binding_id}",
    dependencies=[
        Depends(require_permission("agent:manage")),
        Depends(require_permission("mcp:view")),
    ],
)
async def unbind_tool(
    scenario_id: str,
    binding_id: int,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> dict[str, bool]:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    await ScenarioToolService(session).unbind(scenario_id, binding_id)
    await session.commit()
    return {"ok": True}


@router.post(
    "/scenarios/{scenario_id}/tools/defaults",
    response_model=PipelineDefaultsResult,
    dependencies=[
        Depends(require_permission("agent:manage")),
        Depends(require_permission("mcp:view")),
    ],
)
async def install_default_plugins(
    scenario_id: str, session: SessionDep, principal: CurrentPrincipal
) -> PipelineDefaultsResult:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    result = await ScenarioToolService(session).ensure_defaults(scenario_id)
    await session.commit()
    created = [binding_out(row) for row in result["created"]]
    already = [binding_out(row) for row in result["already_bound"]]
    return PipelineDefaultsResult(
        created=created,
        already_bound=already,
        missing_default_slots=result["missing_default_slots"],
        total=len(created) + len(already),
    )

@router.get(
    "/a2a/agents",
    response_model=list[A2aCandidateOut],
    dependencies=[Depends(require_any_permission(*TOOL_VIEW))],
)
async def a2a_candidate_agents(
    session: SessionDep,
    principal: CurrentPrincipal,
    scenario_id: str = "",
) -> list[A2aCandidateOut]:
    stmt = (
        select(AgentScenario, Agent)
        .join(Agent, Agent.id == AgentScenario.agent_id)
        .where(
            AgentScenario.is_active.is_(True),
            *scope_filter(AgentScenario.agent_id, principal.agent_scope),
        )
        .order_by(AgentScenario.created_at.asc())
    )
    rows = (await session.execute(stmt)).all()
    exclude = scenario_id.strip()
    items: list[A2aCandidateOut] = []
    for scenario, agent in rows:
        cfg = normalize_a2a_expose_config(scenario.extra, strict=False)
        if not cfg["enabled"] or not cfg["agent_slug"]:
            continue
        if exclude and scenario.id == exclude:
            continue
        items.append(
            A2aCandidateOut(
                scenario_id=scenario.id,
                scenario_name=scenario.name,
                agent_id=scenario.agent_id,
                agent_name=agent.name,
                title=cfg["title"] or scenario.name,
                description=cfg["description"] or scenario.description,
                agent_slug=cfg["agent_slug"],
                tool_id=a2a_tool_id(cfg["agent_slug"]),
            )
        )
    return items


@router.get(
    "/scenarios/{scenario_id}/a2a-tools/{tool_id}/config",
    response_model=A2aBindingConfigOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def get_a2a_tool_config(
    scenario_id: str,
    tool_id: str,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> A2aBindingConfigOut:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    row = (
        await session.execute(
            select(A2aBindingConfig).where(
                A2aBindingConfig.scenario_id == scenario_id,
                A2aBindingConfig.tool_id == tool_id,
            )
        )
    ).scalar_one_or_none()
    return A2aBindingConfigOut(
        default_reasoning_level=row.default_reasoning_level if row else ""
    )


@router.put(
    "/scenarios/{scenario_id}/a2a-tools/{tool_id}/config",
    response_model=A2aBindingConfigOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def update_a2a_tool_config(
    scenario_id: str,
    tool_id: str,
    payload: A2aBindingConfigIn,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> A2aBindingConfigOut:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    level = (payload.default_reasoning_level or "").strip()
    if level and level not in REASONING_LEVELS:
        raise ServiceError("思考强度仅支持 off/low/medium/high", 400)
    binding = (
        await session.execute(
            select(ScenarioTool).where(
                ScenarioTool.scenario_id == scenario_id,
                ScenarioTool.tool_id == tool_id,
            )
        )
    ).scalar_one_or_none()
    if binding is None:
        raise ServiceError("工具未绑定", 404)
    row = (
        await session.execute(
            select(A2aBindingConfig).where(
                A2aBindingConfig.scenario_id == scenario_id,
                A2aBindingConfig.tool_id == tool_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = A2aBindingConfig(
            scenario_id=scenario_id,
            tool_id=tool_id,
            default_reasoning_level=level,
        )
        session.add(row)
    else:
        row.default_reasoning_level = level
    await session.commit()
    return A2aBindingConfigOut(default_reasoning_level=level)
