"""OH运营 MCP tools: MCP servers, publish groups, tool packages and tenant plugins."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.core.secret_codec import mask_url_secrets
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
from app.models.mcp_server import McpGroup

TOOL_IDS: tuple[str, ...] = (
    "ops_mcp_group_list",
    "ops_mcp_group_upsert",
    "ops_mcp_server_upsert",
    "ops_mcp_server_set_active",
    "ops_zipkit_package_list",
    "ops_zipkit_package_control",
    "ops_zipkit_package_logs",
    "ops_tenant_plugin_list",
    "ops_tenant_plugin_control",
    "ops_tenant_plugin_logs",
)


@_ops_handler
async def handle_mcp_group_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.mcp_groups import available, summary
    from app.services.tool_tags import ToolTagService

    session = require_session()
    groups = await session.scalars(select(McpGroup).order_by(McpGroup.name))
    tags_map = await ToolTagService(session).list_map()
    pool = await available(session)
    group_items = [
        {
            "id": group.id,
            "name": group.name,
            "enabled": group.enabled,
            "tool_ids": list(group.tool_ids or []),
            "tool_count": len(group.tool_ids or []),
        }
        for group in groups
    ]
    limit = _clamp(_int(args.get("limit"), 100), 1, 200)
    tools = [summary(tool, tags_map.get(tool.id, [])) for tool in list(pool.values())[:limit]]
    lines = [f"MCP 发布组共 {len(group_items)} 个，可发布工具 {len(pool)} 个"]
    for item in group_items:
        lines.append(
            f"- {item['name']}（{item['id']}）：{'启用' if item['enabled'] else '停用'}，"
            f"工具 {item['tool_count']}"
        )
    return tool_ok(
        "\n".join(lines),
        {"groups": group_items, "tools": tools, "tool_total": len(pool)},
        usable=True,
    )


@_ops_handler
async def handle_mcp_group_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.mcp_groups import available

    session = require_session()
    group_id = _str(args.get("group_id"))
    name = _str(args.get("name"))
    enabled = _bool(args.get("enabled"), False)
    raw_ids = args.get("tool_ids")
    if raw_ids is not None and not isinstance(raw_ids, list):
        raise OpsArgumentError("tool_ids 必须是字符串数组")
    tool_ids = list(dict.fromkeys(str(item).strip() for item in (raw_ids or []) if str(item).strip()))
    if not name:
        raise OpsArgumentError("name 不能为空")
    if enabled and not tool_ids:
        raise OpsArgumentError("发布组启用时至少要选择一个工具")
    if group_id:
        group = await session.get(McpGroup, group_id)
        if group is None:
            raise OpsArgumentError("发布组不存在")
        action = "更新"
        previous_ids = set(group.tool_ids or [])
    else:
        group = None
        action = "创建"
        previous_ids = set()
    new_ids = set(tool_ids) - previous_ids
    if new_ids - set((await available(session)).keys()):
        raise OpsArgumentError("存在不可发布的工具 ID")
    if group is None:
        group = McpGroup(name=name.strip(), enabled=enabled, tool_ids=tool_ids)
        session.add(group)
    else:
        group.name = name.strip()
        group.enabled = enabled
        group.tool_ids = tool_ids
    await session.commit()
    result = {
        "id": group.id,
        "name": group.name,
        "enabled": group.enabled,
        "tool_ids": list(group.tool_ids or []),
    }
    return tool_ok(
        f"发布组已{action}：{group.name}（{group.id}），"
        f"{'启用' if group.enabled else '停用'}，工具 {len(result['tool_ids'])} 个",
        result,
        usable=True,
    )


@_ops_handler
async def handle_mcp_server_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.core.config import settings
    from app.mcp import ext_tools
    from app.services.mcp_servers import McpServerService

    session = require_session()
    service = McpServerService(session)
    server_id = _str(args.get("server_id"))
    if server_id:
        changes = {
            key: args[key]
            for key in (
                "name",
                "display_name",
                "base_url",
                "transport",
                "description",
                "headers",
                "is_active",
            )
            if key in args and args[key] is not None
        }
        callback_base = (settings.mcp_oauth_callback_base_url or "").strip().rstrip("/")
        redirect_uri = (
            f"{callback_base}{settings.api_prefix}/mcp-oauth/callback"
            if callback_base
            else ""
        )
        server = await service.update(server_id, changes, redirect_uri=redirect_uri)
        action = "更新"
    else:
        name = _str(args.get("name"))
        base_url = _str(args.get("base_url"))
        if not name or not base_url:
            raise OpsArgumentError("新建外部 MCP 服务必须提供 name 和 base_url")
        server = await service.create(
            name=name,
            display_name=_str(args.get("display_name")),
            base_url=base_url,
            description=_str(args.get("description")),
            headers=args.get("headers") or {},
            transport=_str(args.get("transport"), "streamable_http") or "streamable_http",
        )
        action = "创建"
    await session.commit()
    await ext_tools.refresh()
    result = {
        "id": server.id,
        "name": server.name,
        "display_name": server.display_name,
        "tool_slug": server.tool_slug,
        "base_url": mask_url_secrets(server.base_url),
        "transport": server.transport or "streamable_http",
        "is_active": server.is_active,
        "tool_count": server.tool_count,
        "last_error": server.last_error,
    }
    return tool_ok(
        f"外部 MCP 服务已{action}：{server.display_name or server.name}（{server.id}），"
        f"工具 {server.tool_count} 个，{'启用' if server.is_active else '停用'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_mcp_server_set_active(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp import ext_tools
    from app.services.mcp_servers import McpServerService

    session = require_session()
    server_id = _str(args.get("server_id"))
    if not server_id:
        raise OpsArgumentError("server_id 不能为空")
    is_active = _bool(args.get("is_active"), True)
    service = McpServerService(session)
    server = await service.update(server_id, {"is_active": is_active})
    await session.commit()
    await ext_tools.refresh()
    result = {
        "id": server.id,
        "name": server.name,
        "display_name": server.display_name,
        "is_active": server.is_active,
    }
    return tool_ok(
        f"外部 MCP 服务 {server.display_name or server.name} 已{'启用' if is_active else '停用'}",
        result,
        usable=True,
    )


async def _zipkit_package_rows(session: Any) -> dict[str, Any]:
    from app.services import zipkit_client, zipkit_registry

    client = zipkit_client.get_client()
    if client is None:
        return {"enabled": False, "items": []}
    packages = await client.list_packages()
    items: list[dict[str, Any]] = []
    for item in packages:
        slug = str(item.get("slug") or "")
        server = await zipkit_registry.find_by_slug(session, slug) if slug else None
        items.append(
            {
                "pkg_id": str(item.get("pkg_id") or ""),
                "name": str(item.get("name") or ""),
                "slug": slug,
                "version": str(item.get("version") or ""),
                "enabled": bool(item.get("enabled")),
                "port": int(item.get("port") or 0),
                "server_id": server.id if server else "",
                "server_active": bool(server and server.is_active),
                "last_error": str(item.get("last_error") or ""),
            }
        )
    return {"enabled": True, "items": items}


@_ops_handler
async def handle_zipkit_package_list(args: dict[str, Any]) -> dict[str, Any]:
    session = require_session()
    data = await _zipkit_package_rows(session)
    items = data["items"]
    if not data["enabled"]:
        return tool_ok("工具包服务未启用", {"enabled": False, "items": []}, usable=True)
    lines = _list_lines(
        f"MCP 工具包共 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name'] or item['pkg_id']}（{item['pkg_id']}，slug={item['slug']}）："
            f"v{item['version']}，{'启用' if item['enabled'] else '停用'}，端口 {item['port']}"
            + (f"，错误：{item['last_error']}" if item["last_error"] else "")
        ),
    )
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_zipkit_package_control(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp import ext_tools
    from app.services import zipkit_client, zipkit_registry

    session = require_session()
    pkg_id = _str(args.get("pkg_id"))
    action = _str(args.get("action"))
    if not pkg_id:
        raise OpsArgumentError("pkg_id 不能为空")
    if action not in {"activate", "toggle", "restart"}:
        raise OpsArgumentError("action 只能是 activate / toggle / restart")
    client = zipkit_client.require_client()
    if action == "activate":
        version = _str(args.get("version"))
        if not version:
            raise OpsArgumentError("action=activate 时必须提供 version")
        result = await client.activate(pkg_id, version)
        port = int(result.get("port") or 0)
        await _switch_package_url(session, pkg_id, port)
        payload = {"ok": True, "action": action, "pkg_id": pkg_id, "version": version, "port": port}
        text = f"工具包 {pkg_id} 已切换到版本 {version}"
    elif action == "toggle":
        enabled = _bool(args.get("enabled"), True)
        result = await client.toggle(pkg_id, enabled)
        server = await zipkit_registry.find_by_pkg(session, pkg_id)
        if server is not None:
            if enabled:
                port = int(result.get("port") or 0)
                await _switch_package_url(session, pkg_id, port)
            else:
                server.is_active = False
                await session.commit()
                await ext_tools.refresh()
        payload = {"ok": True, "action": action, "pkg_id": pkg_id, "enabled": enabled}
        text = f"工具包 {pkg_id} 已{'启用' if enabled else '停用'}"
    else:
        result = await client.restart(pkg_id)
        port = int(result.get("port") or 0)
        await _switch_package_url(session, pkg_id, port)
        payload = {"ok": True, "action": action, "pkg_id": pkg_id, "port": port}
        text = f"工具包 {pkg_id} 已重启"
    return tool_ok(text, payload, usable=True)


async def _switch_package_url(session: Any, pkg_id: str, port: int) -> None:
    from app.core.errors import ServiceError
    from app.services import zipkit_client, zipkit_registry

    if not port:
        raise ServiceError("工具包服务未返回端口", 502)
    server = await zipkit_registry.find_by_pkg(session, pkg_id)
    if server is None:
        return
    old_url = server.base_url
    base_url = zipkit_client.base_url_for(pkg_id, port)
    try:
        await zipkit_registry.switch_base_url(session, server, base_url)
    except Exception:
        server.base_url = old_url
        await session.commit()
        from app.mcp import ext_tools

        await ext_tools.refresh()
        raise


@_ops_handler
async def handle_zipkit_package_logs(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import zipkit_client

    pkg_id = _str(args.get("pkg_id"))
    if not pkg_id:
        raise OpsArgumentError("pkg_id 不能为空")
    limit = _clamp(_int(args.get("limit"), 50), 1, 500)
    client = zipkit_client.require_client()
    items = await client.logs(pkg_id, limit)
    lines = _list_lines(
        f"工具包 {pkg_id} 日志共 {len(items)} 条",
        items,
        lambda item: f"- {str(item)[:200]}",
    )
    return tool_ok("\n".join(lines), {"pkg_id": pkg_id, "items": items}, usable=True)


@_ops_handler
async def handle_tenant_plugin_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.models.tool_binding import ScenarioTool
    from app.tenant_plugins import loader

    session = require_session()
    agent_id = _str(args.get("agent_id"))
    if not agent_id:
        raise OpsArgumentError("agent_id 不能为空")
    items = loader.list_agent_plugins(agent_id)
    for item in items:
        tool_id = loader.tool_id_for(agent_id, item["plugin_id"])
        rows = (
            await session.execute(
                select(ScenarioTool.scenario_id).where(ScenarioTool.tool_id == tool_id)
            )
        ).scalars().all()
        item["tool_id"] = tool_id
        item["bound_scenario_ids"] = sorted(set(rows))
    lines = _list_lines(
        f"Agent {agent_id} 的租户插件共 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name']}（{item['plugin_id']}）：槽位 {item['hook']}，"
            f"active {item['active_version'] or '-'}，"
            f"{'启用' if item['enabled'] else '停用'}，"
            f"已绑定场景 {len(item['bound_scenario_ids'])}"
        ),
    )
    return tool_ok("\n".join(lines), {"agent_id": agent_id, "items": items}, usable=True)


@_ops_handler
async def handle_tenant_plugin_control(args: dict[str, Any]) -> dict[str, Any]:
    from app.tenant_plugins import loader

    agent_id = _str(args.get("agent_id"))
    plugin_id = _str(args.get("plugin_id"))
    action = _str(args.get("action"))
    if not agent_id or not plugin_id:
        raise OpsArgumentError("agent_id 和 plugin_id 不能为空")
    if action not in {"activate", "toggle"}:
        raise OpsArgumentError("action 只能是 activate 或 toggle")
    if action == "activate":
        version = _str(args.get("version"))
        if not version:
            raise OpsArgumentError("action=activate 时必须提供 version")
        result = await loader.activate(agent_id, plugin_id, version)
        payload = {"agent_id": agent_id, "plugin_id": plugin_id, "action": action, **result}
        text = f"租户插件 {plugin_id} 已切换到版本 {version}"
    else:
        enabled = _bool(args.get("enabled"), True)
        result = await loader.toggle(agent_id, plugin_id, enabled)
        payload = {"agent_id": agent_id, "plugin_id": plugin_id, "action": action, **result}
        text = f"租户插件 {plugin_id} 已{'启用' if enabled else '停用'}"
    return tool_ok(text, payload, usable=True)


@_ops_handler
async def handle_tenant_plugin_logs(args: dict[str, Any]) -> dict[str, Any]:
    from app.tenant_plugins import executor, loader

    agent_id = _str(args.get("agent_id"))
    plugin_id = _str(args.get("plugin_id"))
    if not agent_id or not plugin_id:
        raise OpsArgumentError("agent_id 和 plugin_id 不能为空")
    if not loader.plugin_exists(agent_id, plugin_id):
        raise OpsArgumentError(f"包不存在：{plugin_id}")
    items = executor.get_logs(agent_id, plugin_id)
    lines = _list_lines(
        f"租户插件 {plugin_id} 执行日志共 {len(items)} 条",
        items,
        lambda item: (
            f"- {item.get('ts', '')} {item.get('hook', '')}/{item.get('verdict', '')}"
            f" {item.get('duration_ms', 0)}ms"
            + (f" 错误：{item.get('error')}" if item.get("error") else "")
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {"agent_id": agent_id, "plugin_id": plugin_id, "items": items},
        usable=True,
    )


NEW_OPS_TOOLS: tuple[McpToolDefinition, ...] = (
    ops_tool(
        "ops_mcp_group_list",
        "MCP 发布组列表",
        "查询对外 MCP 发布组（名称、启停、包含工具）以及当前可发布的 MCP 工具池。",
        "OH运营：复用 services.mcp_groups，只读。",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "可发布工具展示条数，默认 100，最大 200"},
            },
        },
        handle_mcp_group_list,
        read_only=True,
    ),
    ops_tool(
        "ops_mcp_group_upsert",
        "创建或更新 MCP 发布组",
        "提供 group_id 时更新发布组，否则创建设名发布组。可设置名称、启停状态和工具 ID 列表。"
        "启用的发布组至少要有一个可发布工具。",
        "OH运营：写 oh_mcp_group；影响终端用户可调用的 MCP 工具范围。",
        {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "更新时必填"},
                "name": {"type": "string", "description": "发布组名称，必填"},
                "enabled": {"type": "boolean", "description": "是否启用，默认 false"},
                "tool_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "发布组包含的 MCP 工具 ID 列表",
                },
            },
            "required": ["name"],
        },
        handle_mcp_group_upsert,
        read_only=False,
    ),
    ops_tool(
        "ops_mcp_server_upsert",
        "创建或更新外部 MCP 服务",
        "提供 server_id 时更新服务，否则按 name + base_url 创建并探测工具列表。"
        "可设置备注名、描述、传输协议、请求头和启停状态；认证头不会回显。",
        "OH运营：复用 McpServerService.create/update 并刷新动态工具池；写操作。",
        {
            "type": "object",
            "properties": {
                "server_id": {"type": "string", "description": "更新时必填"},
                "name": {"type": "string", "description": "创建时必填，全局唯一"},
                "display_name": {"type": "string", "description": "备注名（仅展示）"},
                "base_url": {"type": "string", "description": "MCP 端点地址"},
                "transport": {
                    "type": "string",
                    "enum": ["streamable_http", "sse"],
                    "description": "传输协议，默认 streamable_http",
                },
                "description": {"type": "string"},
                "headers": {"type": "object", "description": "自定义请求头（加密存储）"},
                "is_active": {"type": "boolean"},
            },
        },
        handle_mcp_server_upsert,
        read_only=False,
    ),
    ops_tool(
        "ops_mcp_server_set_active",
        "启停外部 MCP 服务",
        "按 server_id 启用或停用外部 MCP 服务，变更后立即刷新动态工具注册表。",
        "OH运营：复用 McpServerService.update；写操作。",
        {
            "type": "object",
            "properties": {
                "server_id": {"type": "string", "description": "服务 ID"},
                "is_active": {"type": "boolean", "description": "true 启用 / false 停用"},
            },
            "required": ["server_id"],
        },
        handle_mcp_server_set_active,
        read_only=False,
    ),
    ops_tool(
        "ops_zipkit_package_list",
        "MCP 工具包列表",
        "查询 zipkit 管理面已安装的 MCP 工具包：版本、启停、端口、对应服务与错误信息。",
        "OH运营：复用 zipkit 客户端与注册表，只读；工具包服务未启用时返回 enabled=false。",
        {
            "type": "object",
            "properties": {},
        },
        handle_zipkit_package_list,
        read_only=True,
    ),
    ops_tool(
        "ops_zipkit_package_control",
        "控制 MCP 工具包",
        "对工具包执行 activate（切换版本，需 version）、toggle（启停，需 enabled）"
        "或 restart（重启并重新探测工具）。",
        "OH运营：调用 zipkit 管理面并切换注册服务地址；写操作，依赖工具包服务可达。",
        {
            "type": "object",
            "properties": {
                "pkg_id": {"type": "string", "description": "工具包 ID"},
                "action": {
                    "type": "string",
                    "enum": ["activate", "toggle", "restart"],
                    "description": "操作类型",
                },
                "version": {"type": "string", "description": "action=activate 时必填"},
                "enabled": {"type": "boolean", "description": "action=toggle 时必填"},
            },
            "required": ["pkg_id", "action"],
        },
        handle_zipkit_package_control,
        read_only=False,
    ),
    ops_tool(
        "ops_zipkit_package_logs",
        "MCP 工具包日志",
        "查看某个 zipkit 工具包最近的运行日志。",
        "OH运营：复用 zipkit 客户端 logs，只读。",
        {
            "type": "object",
            "properties": {
                "pkg_id": {"type": "string", "description": "工具包 ID"},
                "limit": {"type": "integer", "description": "返回条数，默认 50，最大 500"},
            },
            "required": ["pkg_id"],
        },
        handle_zipkit_package_logs,
        read_only=True,
    ),
    ops_tool(
        "ops_tenant_plugin_list",
        "租户插件列表",
        "查看某个 Agent 已安装的租户定制插件包：槽位、现役版本、启停、已绑定场景。",
        "OH运营：复用 tenant_plugins.loader.list_agent_plugins，只读。",
        {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "Agent ID（小写 UUID）"},
            },
            "required": ["agent_id"],
        },
        handle_tenant_plugin_list,
        read_only=True,
    ),
    ops_tool(
        "ops_tenant_plugin_control",
        "切换版本或启停租户插件",
        "对 Agent 的租户插件包执行 activate（切换现役版本，需 version）或 toggle（启停，需 enabled）。",
        "OH运营：复用 tenant_plugins.loader，写操作，影响管道槽位行为。",
        {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "Agent ID"},
                "plugin_id": {"type": "string", "description": "插件 ID"},
                "action": {
                    "type": "string",
                    "enum": ["activate", "toggle"],
                    "description": "操作类型",
                },
                "version": {"type": "string", "description": "action=activate 时必填"},
                "enabled": {"type": "boolean", "description": "action=toggle 时必填"},
            },
            "required": ["agent_id", "plugin_id", "action"],
        },
        handle_tenant_plugin_control,
        read_only=False,
    ),
    ops_tool(
        "ops_tenant_plugin_logs",
        "租户插件执行日志",
        "查看某个租户插件最近的执行日志（时间、槽位、判定、耗时、错误）。",
        "OH运营：复用 tenant_plugins.executor.get_logs，只读。",
        {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "Agent ID"},
                "plugin_id": {"type": "string", "description": "插件 ID"},
            },
            "required": ["agent_id", "plugin_id"],
        },
        handle_tenant_plugin_logs,
        read_only=True,
    ),
)
