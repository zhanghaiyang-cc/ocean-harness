"""OH运营 MCP tools: apps, scenario orchestration and MCP exposure."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.mcp.envelope import tool_ok
from app.mcp.models import McpToolDefinition
from app.mcp.ops_common import (
    OpsArgumentError,
    _bool,
    _clamp,
    _int,
    _list_lines,
    _ops_handler,
    _str,
    ops_tool,
)
from app.mcp.runtime import require_session

TOOL_IDS: tuple[str, ...] = (
    "ops_app_list",
    "ops_app_upsert",
    "ops_scenario_app_toggle",
    "ops_scenario_install_defaults",
    "ops_scenario_expose",
)


@_ops_handler
async def handle_app_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.apps import AppService

    apps = await AppService(require_session()).list(keyword=_str(args.get("keyword")))
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    items = [
        {
            "id": app.id,
            "name": app.name,
            "description": app.description,
            "planner_rules": app.planner_rules,
            "tool_ids": app.tool_ids_list(),
            "tool_count": len(app.tool_ids_list()),
            "is_active": app.is_active,
            "sort": app.sort,
        }
        for app in apps[:limit]
    ]
    lines = _list_lines(
        f"应用共 {len(apps)} 个，返回 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name']}（{item['id']}）："
            f"{'启用' if item['is_active'] else '停用'}，工具 {item['tool_count']}，"
            f"{item['description'] or '无描述'}"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {"items": items, "total": len(apps), "has_more": len(apps) > len(items)},
        usable=True,
    )


@_ops_handler
async def handle_app_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.apps import AppService

    session = require_session()
    service = AppService(session)
    app_id = _str(args.get("app_id"))
    fields = ("name", "description", "planner_rules", "tool_ids", "is_active", "sort")
    data = {key: args[key] for key in fields if key in args and args[key] is not None}
    if app_id:
        app = await service.update(app_id, data)
        action = "更新"
    else:
        if not _str(data.get("name")):
            raise OpsArgumentError("新建应用必须提供 name")
        app = await service.create(data)
        action = "创建"
    await session.commit()
    result = {
        "id": app.id,
        "name": app.name,
        "description": app.description,
        "planner_rules": app.planner_rules,
        "tool_ids": app.tool_ids_list(),
        "tool_count": len(app.tool_ids_list()),
        "is_active": app.is_active,
        "sort": app.sort,
    }
    return tool_ok(
        f"应用已{action}：{app.name}（{app.id}），工具 {result['tool_count']} 个，"
        f"{'启用' if app.is_active else '停用'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_scenario_app_toggle(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.apps import ScenarioAppService

    session = require_session()
    scenario_id = _str(args.get("scenario_id"))
    app_id = _str(args.get("app_id"))
    enabled = _bool(args.get("enabled"), True)
    if not scenario_id or not app_id:
        raise OpsArgumentError("scenario_id 和 app_id 不能为空")
    binding = await ScenarioAppService(session).set_enabled(scenario_id, app_id, enabled)
    await session.commit()
    result = {
        "scenario_id": binding.scenario_id,
        "app_id": binding.app_id,
        "is_enabled": binding.is_enabled,
        "sort": binding.sort,
    }
    return tool_ok(
        f"场景 {scenario_id} 的应用 {app_id} 已{'启用' if enabled else '停用'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_scenario_install_defaults(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.tool_bindings import ScenarioToolService

    session = require_session()
    scenario_id = _str(args.get("scenario_id"))
    if not scenario_id:
        raise OpsArgumentError("scenario_id 不能为空")
    result = await ScenarioToolService(session).ensure_defaults(scenario_id)
    await session.commit()
    created = [row.slot for row in result["created"]]
    already = [row.slot for row in result["already_bound"]]
    missing = list(result["missing_default_slots"])
    return tool_ok(
        f"场景 {scenario_id} 管道插件已补齐：新增 {len(created)}，已存在 {len(already)}"
        + (f"，缺少默认实现：{'/'.join(missing)}" if missing else ""),
        {
            "scenario_id": scenario_id,
            "created_slots": created,
            "already_bound_slots": already,
            "missing_default_slots": missing,
        },
        usable=True,
    )


async def _collect_expose_context(session: Any, scenario: Any) -> dict[str, Any]:
    from app.mcp.registry import MCP_TOOLS
    from app.models.agent import Agent
    from app.services.apps import ScenarioAppService
    from app.services.tool_bindings import ScenarioToolService

    agent = await session.get(Agent, scenario.agent_id)
    tools: list[tuple[str, str]] = []
    for row in await ScenarioToolService(session).list_rows(scenario.id):
        definition = MCP_TOOLS.get_definition(row.tool_id)
        if definition is None:
            continue
        tools.append((definition.title, definition.description))
    apps = [
        (app.name, app.description)
        for _binding, app in await ScenarioAppService(session).list_bindings(scenario.id)
    ]
    return {
        "agent_name": agent.name if agent else "",
        "agent_description": agent.description if agent else "",
        "scenario_name": scenario.name,
        "scenario_description": scenario.description,
        "system_prompt": scenario.system_prompt,
        "tools": tools,
        "apps": apps,
    }


async def _unique_expose_slug(session: Any, *, exclude_id: str) -> str:
    from app.models.agent import AgentScenario
    from app.services.mcp_expose import generate_tool_slug, normalize_mcp_expose_config

    rows = (
        await session.execute(
            select(AgentScenario.id, AgentScenario.extra).where(
                AgentScenario.id != exclude_id
            )
        )
    ).all()
    used = {
        normalize_mcp_expose_config(extra, strict=False)["tool_slug"]
        for _scenario_id, extra in rows
        if extra
    }
    for _ in range(8):
        slug = generate_tool_slug()
        if slug not in used:
            return slug
    raise OpsArgumentError("工具 slug 生成失败，请重试")


@_ops_handler
async def handle_scenario_expose(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp import agent_scenario_tools
    from app.models.base import utcnow
    from app.services.mcp_expose import (
        DESCRIPTION_MAX_CHARS,
        TITLE_MAX_CHARS,
        normalize_mcp_expose_config,
        scenario_tool_ids,
    )
    from app.services.prompt_optimizer import optimize_agent_tool_description
    from app.services.scenarios import ScenarioService

    session = require_session()
    scenario_id = _str(args.get("scenario_id"))
    if not scenario_id:
        raise OpsArgumentError("scenario_id 不能为空")
    service = ScenarioService(session)
    scenario = await service.get(scenario_id)
    prev = normalize_mcp_expose_config(scenario.extra, strict=False)
    enabled = _bool(args.get("enabled"), False)
    raw_title = args.get("title")
    raw_description = args.get("description")
    merged: dict[str, Any] = {
        "enabled": enabled,
        "title": (prev["title"] if raw_title is None else _str(raw_title)),
        "description": (
            prev["description"] if raw_description is None else _str(raw_description)
        ),
        "tool_slug": prev["tool_slug"],
        "generated_at": prev["generated_at"],
    }
    if enabled:
        if not merged["title"]:
            raise OpsArgumentError("开启 MCP 工具暴露时，工具展示名不能为空")
        if len(merged["title"]) > TITLE_MAX_CHARS:
            raise OpsArgumentError(f"工具展示名过长（≤{TITLE_MAX_CHARS} 字）")
        if not merged["description"]:
            context = await _collect_expose_context(session, scenario)
            merged["description"] = (
                await optimize_agent_tool_description(
                    agent_name=context["agent_name"],
                    agent_description=context["agent_description"],
                    scenario_name=scenario.name,
                    scenario_description=scenario.description,
                    scenario_prompt=scenario.system_prompt,
                    tools=context["tools"],
                    apps=context["apps"],
                )
            ).strip()
            merged["generated_at"] = utcnow().isoformat()
        if len(merged["description"]) > DESCRIPTION_MAX_CHARS:
            raise OpsArgumentError(f"工具说明过长（≤{DESCRIPTION_MAX_CHARS} 字）")
        if not merged["tool_slug"]:
            merged["tool_slug"] = await _unique_expose_slug(
                session, exclude_id=scenario.id
            )
    base_extra = dict(scenario.extra or {})
    base_extra["mcp_expose"] = normalize_mcp_expose_config(
        {"mcp_expose": merged}, strict=True
    )
    scenario = await service.update(scenario_id, {"extra": base_extra})
    await session.commit()
    if enabled or prev["enabled"]:
        await agent_scenario_tools.refresh()
    tool_ids = (
        scenario_tool_ids(merged["tool_slug"])
        if enabled and merged["tool_slug"]
        else []
    )
    result = {
        "scenario_id": scenario.id,
        "name": scenario.name,
        "enabled": enabled,
        "title": merged["title"],
        "description": merged["description"],
        "tool_slug": merged["tool_slug"],
        "tool_ids": tool_ids,
        "generated_at": merged["generated_at"],
    }
    text = (
        f"场景「{scenario.name}」已开启 MCP 暴露：工具 {', '.join(tool_ids) or '-'}，"
        f"展示名「{merged['title']}」"
        if enabled
        else f"场景「{scenario.name}」已关闭 MCP 暴露"
    )
    return tool_ok(text, result, usable=True)


NEW_OPS_TOOLS: tuple[McpToolDefinition, ...] = (
    ops_tool(
        "ops_app_list",
        "应用列表",
        "查询应用（编排包）：名称、描述、计划器规则、包含的 MCP 工具和启停状态。",
        "OH运营：复用 AppService.list，只读。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按名称/描述搜索"},
                "limit": {"type": "integer", "description": "返回条数，默认 50，最大 200"},
            },
        },
        handle_app_list,
        read_only=True,
    ),
    ops_tool(
        "ops_app_upsert",
        "创建或更新应用",
        "提供 app_id 时更新应用，否则按 name 创建。可设置描述、计划器规则（≤4KB）、"
        "工具 ID 列表、启停状态和排序值。应用可安装到场景。",
        "OH运营：复用 AppService；写操作，不开放删除。",
        {
            "type": "object",
            "properties": {
                "app_id": {"type": "string", "description": "更新时必填"},
                "name": {"type": "string", "description": "创建时必填，全局唯一"},
                "description": {"type": "string"},
                "planner_rules": {"type": "string", "description": "注入计划器的编排规则"},
                "tool_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "应用声明的 MCP 工具 ID 列表",
                },
                "is_active": {"type": "boolean"},
                "sort": {"type": "integer"},
            },
        },
        handle_app_upsert,
        read_only=False,
    ),
    ops_tool(
        "ops_scenario_app_toggle",
        "启停场景上的应用",
        "按 scenario_id + app_id 启用或停用场景已安装的应用。"
        "启用会补齐应用的工具并合并规则，停用会释放应用占用的工具。",
        "OH运营：复用 ScenarioAppService.set_enabled；写操作。",
        {
            "type": "object",
            "properties": {
                "scenario_id": {"type": "string", "description": "场景 ID"},
                "app_id": {"type": "string", "description": "应用 ID"},
                "enabled": {"type": "boolean", "description": "默认 true"},
            },
            "required": ["scenario_id", "app_id"],
        },
        handle_scenario_app_toggle,
        read_only=False,
    ),
    ops_tool(
        "ops_scenario_install_defaults",
        "补齐场景默认管道插件",
        "检查场景的管道槽位（①守门员 / ⑥回复收口等），为缺失的槽位绑定默认插件实现。"
        "幂等：已存在的槽位保持不变。",
        "OH运营：复用 ScenarioToolService.ensure_defaults；写操作。",
        {
            "type": "object",
            "properties": {
                "scenario_id": {"type": "string", "description": "场景 ID"},
            },
            "required": ["scenario_id"],
        },
        handle_scenario_install_defaults,
        read_only=False,
    ),
    ops_tool(
        "ops_scenario_expose",
        "开启或关闭场景 MCP 暴露",
        "把场景暴露为可被其他 MCP 客户端调用的工具（ag_<slug>_run / ag_<slug>_submit）。"
        "enabled=true 时必须提供 title（工具展示名），description 留空时用模型自动生成；"
        "工具 slug 首次生成后保持不变。enabled=false 关闭暴露。",
        "OH运营：写 extra.mcp_expose 并刷新动态工具注册表；会消耗一次模型调用生成说明。",
        {
            "type": "object",
            "properties": {
                "scenario_id": {"type": "string", "description": "场景 ID"},
                "enabled": {"type": "boolean", "description": "是否开启暴露"},
                "title": {"type": "string", "description": "工具展示名（开启时必填，≤60 字）"},
                "description": {"type": "string", "description": "工具说明，留空自动生成（≤800 字）"},
            },
            "required": ["scenario_id", "enabled"],
        },
        handle_scenario_expose,
        read_only=False,
    ),
)
