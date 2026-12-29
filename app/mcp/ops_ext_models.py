"""OH运营 MCP tools: model relay usage, provider management and API key updates."""

from __future__ import annotations

from typing import Any

from app.mcp.envelope import tool_ok
from app.mcp.models import McpToolDefinition
from app.mcp.ops_common import (
    OpsArgumentError,
    _bool,
    _clamp,
    _int,
    _list_lines,
    _money,
    _ops_handler,
    _str,
    _tokens,
    ops_tool,
)
from app.mcp.runtime import require_session

TOOL_IDS: tuple[str, ...] = (
    "ops_model_routing",
    "ops_model_provider_set_active",
    "ops_model_provider_test",
    "ops_model_binding_delete",
    "ops_model_prices_refresh",
    "ops_relay_usage_summary",
    "ops_relay_usage_breakdown",
    "ops_relay_usage_requests",
    "ops_deepseek_balance_overview",
    "ops_api_key_update",
)


@_ops_handler
async def handle_model_routing(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.llm_config import LlmConfigService

    data = await LlmConfigService(require_session()).describe_routing()
    default_effective = data.get("default_effective") or {}
    lines = [
        f"模型路由：动态配置 {'开启' if data.get('dynamic_enabled') else '关闭'}，"
        f"快照已加载 {data.get('snapshot', {}).get('loaded')}，"
        f"年龄 {data.get('snapshot', {}).get('age_seconds', 0)}s",
        "默认路由："
        + (
            f"{default_effective.get('provider_key')}/{default_effective.get('model_name')}"
            if default_effective
            else "未解析"
        ),
    ]
    for stage in data.get("stages", []):
        effective = stage.get("effective") or {}
        if effective:
            lines.append(
                f"- {stage.get('label') or stage.get('call_point')}："
                f"{effective.get('provider_key')}/{effective.get('model_name')}"
                f"（来源 {effective.get('source') or '-'}）"
            )
    embedding = (data.get("embedding_default") or {}).get("effective") or {}
    if embedding:
        lines.append(
            f"- 默认向量模型：{embedding.get('provider_key')}/{embedding.get('model_name')}"
        )
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_model_provider_set_active(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.llm_config import LlmConfigService

    session = require_session()
    provider_id = _int(args.get("provider_id"), 0)
    if not provider_id:
        raise OpsArgumentError("provider_id 不能为空")
    is_active = _bool(args.get("is_active"), True)
    data = await LlmConfigService(session).update_provider(
        provider_id, {"is_active": is_active}
    )
    await session.commit()
    result = {
        "id": data["id"],
        "provider_key": data["provider_key"],
        "display_name": data["display_name"],
        "is_active": data["is_active"],
    }
    return tool_ok(
        f"模型 {data['display_name'] or data['provider_key']} 已{'启用' if is_active else '停用'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_model_provider_test(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.llm_config import LlmConfigService

    provider_id = _int(args.get("provider_id"), 0)
    if not provider_id:
        raise OpsArgumentError("provider_id 不能为空")
    result = await LlmConfigService(require_session()).test_provider(
        provider_id, _str(args.get("model_name"))
    )
    text = (
        f"连通性测试{'通过' if result.get('ok') else '失败'}："
        f"{result.get('model') or ''}，{result.get('latency_ms', 0)}ms"
        + (f"，错误：{result.get('error')}" if result.get("error") else "")
    )
    return tool_ok(text, result, usable=True)


@_ops_handler
async def handle_model_binding_delete(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.llm_config import LlmConfigService

    session = require_session()
    binding_id = _int(args.get("binding_id"), 0)
    if not binding_id:
        raise OpsArgumentError("binding_id 不能为空")
    service = LlmConfigService(session)
    existing = await service.get_binding(binding_id)
    await service.delete_binding(binding_id)
    result = {
        "id": binding_id,
        "call_point": existing.call_point,
        "scenario_id": existing.scenario_id,
        "deleted": True,
    }
    return tool_ok(
        f"模型路由绑定 #{binding_id}（{existing.call_point} @ {existing.scenario_id or '全局'}）已删除",
        result,
        usable=True,
    )


@_ops_handler
async def handle_model_prices_refresh(args: dict[str, Any]) -> dict[str, Any]:
    from app.core import model_prices

    result = await model_prices.refresh()
    return tool_ok(
        f"模型价格已刷新：更新 {result.get('updated', 0)} 个，缺失 {result.get('missing', 0)} 个",
        result,
        usable=True,
    )


@_ops_handler
async def handle_relay_usage_summary(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats

    session = require_session()
    rng = usage_stats.parse_range(_str(args.get("start")), _str(args.get("end")))
    data = await usage_stats.summary(
        session,
        rng,
        pipeline="model_proxy",
        call_point_prefix=usage_stats.RELAY_CALL_POINT_PREFIX,
        include_relay=True,
        budget_kind="relay",
        api_key_id=_str(args.get("api_key_id")),
        provider_key=_str(args.get("provider_key")),
    )
    totals = data["totals"]
    lines = [
        f"模型转发用量 {rng.start.isoformat()} ~ {rng.end.isoformat()}",
        f"Token {_tokens(totals['total_tokens'])}"
        f"（输入 {_tokens(totals['input_tokens'])} / 输出 {_tokens(totals['output_tokens'])}），"
        f"请求 {_tokens(totals['requests'])}，金额 {_money(totals['amount'])} {totals['currency']}",
    ]
    for item in data.get("by_call_point", [])[:5]:
        lines.append(
            f"- {item.get('label') or item.get('key')}：Token {_tokens(item.get('total_tokens'))}，"
            f"金额 {_money(item.get('amount'))}"
        )
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_relay_usage_breakdown(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats

    session = require_session()
    dimension = _str(args.get("dimension"), "model") or "model"
    if dimension not in {"model", "api_key"}:
        raise OpsArgumentError("dimension 只能是 model 或 api_key")
    rng = usage_stats.parse_range(_str(args.get("start")), _str(args.get("end")))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    items = await usage_stats.breakdown(
        session,
        rng,
        dimension,
        limit=limit,
        call_point_prefix=usage_stats.RELAY_CALL_POINT_PREFIX,
        include_relay=True,
        api_key_id=_str(args.get("api_key_id")),
        provider_key=_str(args.get("provider_key")),
    )
    lines = _list_lines(
        f"模型转发用量排行（{dimension}，{rng.start.isoformat()} ~ {rng.end.isoformat()}）",
        items,
        lambda item: (
            f"- {item.get('label') or item.get('key')}: Token {_tokens(item.get('total_tokens'))}，"
            f"请求 {_tokens(item.get('requests'))}，金额 {_money(item.get('amount'))}，"
            f"占比 {item.get('share', 0) * 100:.1f}%"
        ),
    )
    if not items:
        lines.append("该区间没有转发用量")
    return tool_ok(
        "\n".join(lines),
        {
            "range": {"start": rng.start.isoformat(), "end": rng.end.isoformat()},
            "dimension": dimension,
            "items": items,
        },
        usable=True,
    )


@_ops_handler
async def handle_relay_usage_requests(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats

    session = require_session()
    rng = usage_stats.parse_range(_str(args.get("start")), _str(args.get("end")))
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    items, total = await usage_stats.list_requests(
        session,
        rng,
        offset=offset,
        limit=limit,
        pipeline="model_proxy",
        include_relay=True,
        api_key_id=_str(args.get("api_key_id")),
        provider_key=_str(args.get("provider_key")),
    )
    lines = _list_lines(
        f"模型转发请求共 {total} 条，返回 {len(items)} 条（offset={offset}）",
        items,
        lambda item: (
            f"- {item.get('started_at')} {item.get('status')} "
            f"{_tokens(item.get('total_tokens'))} Token {_money(item.get('amount'))} "
            f"{item.get('provider_key') or ''}（{item.get('request_id')}）"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": total,
            "returned": len(items),
            "offset": offset,
            "has_more": offset + len(items) < total,
        },
        usable=True,
    )


@_ops_handler
async def handle_deepseek_balance_overview(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats, vendor_balance

    session = require_session()
    rng = usage_stats.parse_range(_str(args.get("start")), _str(args.get("end")))
    dimension = _str(args.get("dimension"), "agent") or "agent"
    data = await vendor_balance.overview(session, rng.start, rng.end, dimension=dimension)
    lines = [
        f"DeepSeek 余额概览（{rng.start.isoformat()} ~ {rng.end.isoformat()}）",
        f"启用：{data.get('enabled')}，可用：{data.get('available')}，币种：{data.get('currency')}",
    ]
    for account in data.get("accounts", []):
        lines.append(
            f"- 账户 {account.get('account_key')}: 余额 {account.get('total_balance', 0)}，"
            f"可用 {account.get('available')}"
        )
    reconciliation = data.get("reconciliation") or {}
    totals = reconciliation.get("totals") or {}
    if totals:
        lines.append(
            f"对账：官方 {totals.get('official')} / 本地 {totals.get('local')}，"
            f"差异 {totals.get('diff')}"
        )
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_api_key_update(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.api_keys import (
        ApiKeyService,
        validate_relay_provider_keys,
    )
    from app.services.mcp_groups import validate_grants
    from app.services.knowledge import validate_kb_grants
    from app.services.skills import validate_skill_grants

    session = require_session()
    key_id = _str(args.get("key_id"))
    if not key_id:
        raise OpsArgumentError("key_id 不能为空")
    service = ApiKeyService(session)
    key = await service.get(key_id)
    data: dict[str, Any] = {}
    for field in (
        "name",
        "allowed_agent_ids",
        "allowed_scenario_ids",
        "allowed_provider_keys",
        "allowed_mcp_tool_ids",
        "allowed_skill_ids",
        "allowed_knowledge_base_ids",
        "agent_daily_token_limit",
        "relay_daily_token_limit",
        "can_control_reasoning",
        "workstation_enabled",
    ):
        if field in args and args[field] is not None:
            data[field] = args[field]
    if "allowed_provider_keys" in data:
        await validate_relay_provider_keys(session, data["allowed_provider_keys"])
    if "allowed_mcp_tool_ids" in data:
        await validate_grants(session, data["allowed_mcp_tool_ids"], key.allowed_mcp_tool_ids)
    if "allowed_skill_ids" in data:
        await validate_skill_grants(session, data["allowed_skill_ids"])
    if "allowed_knowledge_base_ids" in data:
        await validate_kb_grants(session, data["allowed_knowledge_base_ids"])
    status_flag = _str(args.get("status"))
    updated = await service.update(key_id, data)
    if status_flag == "revoke":
        updated = await service.revoke(key_id)
    elif status_flag == "activate":
        updated = await service.activate(key_id)
    await session.commit()
    result = {
        "id": updated.id,
        "name": updated.name,
        "is_active": updated.is_active,
        "allowed_agent_ids": updated.allowed_agent_ids or [],
        "allowed_scenario_ids": updated.allowed_scenario_ids or [],
        "allowed_provider_keys": updated.allowed_provider_keys or [],
        "allowed_mcp_tool_ids": updated.allowed_mcp_tool_ids or [],
        "allowed_skill_ids": updated.allowed_skill_ids or [],
        "allowed_knowledge_base_ids": updated.allowed_knowledge_base_ids or [],
        "agent_daily_token_limit": updated.agent_daily_token_limit,
        "relay_daily_token_limit": updated.relay_daily_token_limit,
        "can_control_reasoning": updated.can_control_reasoning,
        "workstation_enabled": updated.workstation_enabled,
    }
    return tool_ok(
        f"API Key {updated.name or updated.id} 已更新："
        f"{'启用' if updated.is_active else '停用'}，"
        f"Agent 日限额 {updated.agent_daily_token_limit or '不限'}，"
        f"转发日限额 {updated.relay_daily_token_limit or '不限'}",
        result,
        usable=True,
    )


NEW_OPS_TOOLS: tuple[McpToolDefinition, ...] = (
    ops_tool(
        "ops_model_routing",
        "模型路由解析总览",
        "查看当前实际生效的模型路由：默认路由、各管道阶段、插件槽位、默认向量模型及模型配置快照状态。",
        "OH运营：复用 LlmConfigService.describe_routing，只读，不返回密钥。",
        {"type": "object", "properties": {}},
        handle_model_routing,
        read_only=True,
    ),
    ops_tool(
        "ops_model_provider_set_active",
        "启停模型供应商",
        "按 provider_id 启用或停用模型供应商，变更后刷新运行时模型注册表。",
        "OH运营：复用 LlmConfigService.update_provider；写操作。",
        {
            "type": "object",
            "properties": {
                "provider_id": {"type": "integer", "description": "模型供应商 ID"},
                "is_active": {"type": "boolean", "description": "true 启用 / false 停用"},
            },
            "required": ["provider_id"],
        },
        handle_model_provider_set_active,
        read_only=False,
    ),
    ops_tool(
        "ops_model_provider_test",
        "测试模型连通性",
        "对指定模型供应商发起一次连通性探测，可临时指定 model_name；返回是否通过、延迟、错误及向量维度。",
        "OH运营：复用 LlmConfigService.test_provider；会消耗一次真实模型调用。",
        {
            "type": "object",
            "properties": {
                "provider_id": {"type": "integer", "description": "模型供应商 ID"},
                "model_name": {"type": "string", "description": "可选：覆盖探测模型名"},
            },
            "required": ["provider_id"],
        },
        handle_model_provider_test,
        read_only=False,
    ),
    ops_tool(
        "ops_model_binding_delete",
        "删除模型路由绑定",
        "按 binding_id 删除一条模型路由绑定（call_point + scenario/全局）。",
        "OH运营：复用 LlmConfigService.delete_binding；写操作。",
        {
            "type": "object",
            "properties": {
                "binding_id": {"type": "integer", "description": "路由绑定 ID"},
            },
            "required": ["binding_id"],
        },
        handle_model_binding_delete,
        read_only=False,
    ),
    ops_tool(
        "ops_model_prices_refresh",
        "刷新模型价格目录",
        "从上游价格源重新抓取并更新本地模型价格/汇率快照。",
        "OH运营：复用 model_prices.refresh；写操作，依赖外网。",
        {"type": "object", "properties": {}},
        handle_model_prices_refresh,
        read_only=False,
    ),
    ops_tool(
        "ops_relay_usage_summary",
        "模型转发用量汇总",
        "查询模型转发（/v1）在指定区间的 Token、请求数、金额，可按 provider_key 或 api_key_id 过滤。",
        "OH运营：复用 usage_stats.summary 的转发口径，只读。",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD，默认 30 天前"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD，默认今天"},
                "provider_key": {"type": "string", "description": "只看某个转发模型"},
                "api_key_id": {"type": "string", "description": "只看某个 API Key"},
            },
        },
        handle_relay_usage_summary,
        read_only=True,
    ),
    ops_tool(
        "ops_relay_usage_breakdown",
        "模型转发用量排行",
        "按 dimension（model 或 api_key）拆分模型转发的 Token、请求数、金额与占比。",
        "OH运营：复用 usage_stats.breakdown 的转发口径，只读。",
        {
            "type": "object",
            "properties": {
                "dimension": {
                    "type": "string",
                    "enum": ["model", "api_key"],
                    "description": "拆解维度，默认 model",
                },
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
                "provider_key": {"type": "string"},
                "api_key_id": {"type": "string"},
            },
        },
        handle_relay_usage_breakdown,
        read_only=True,
    ),
    ops_tool(
        "ops_relay_usage_requests",
        "模型转发请求明细",
        "分页查询模型转发的请求级记录（时间、状态、Token、金额、模型、request_id）。",
        "OH运营：复用 usage_stats.list_requests 的转发口径，只读。",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
                "provider_key": {"type": "string"},
                "api_key_id": {"type": "string"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_relay_usage_requests,
        read_only=True,
    ),
    ops_tool(
        "ops_deepseek_balance_overview",
        "DeepSeek 余额与对账概览",
        "查看 DeepSeek 官方账户余额、本地消耗对账结果与归因排行，可按时间区间和维度（agent/model）过滤。",
        "OH运营：复用 vendor_balance.overview；只读，仅超级管理员可用。",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
                "dimension": {
                    "type": "string",
                    "enum": ["agent", "model"],
                    "description": "归因维度，默认 agent",
                },
            },
        },
        handle_deepseek_balance_overview,
        read_only=True,
    ),
    ops_tool(
        "ops_api_key_update",
        "更新 API Key 授权与限额",
        "按 key_id 更新对外 API Key：名称、允许的 Agent/场景/转发模型/MCP 工具/技能/知识库白名单、"
        "Agent 与转发日 Token 限额、思考强度控制、工作站开关，可选 status（revoke/activate）启停。"
        "不会返回或生成明文密钥。",
        "OH运营：复用 ApiKeyService 并执行授权校验；写操作，影响对外调用权限。",
        {
            "type": "object",
            "properties": {
                "key_id": {"type": "string", "description": "API Key ID"},
                "name": {"type": "string"},
                "allowed_agent_ids": {"type": "array", "items": {"type": "string"}},
                "allowed_scenario_ids": {"type": "array", "items": {"type": "string"}},
                "allowed_provider_keys": {"type": "array", "items": {"type": "string"}},
                "allowed_mcp_tool_ids": {"type": "array", "items": {"type": "string"}},
                "allowed_skill_ids": {"type": "array", "items": {"type": "string"}},
                "allowed_knowledge_base_ids": {"type": "array", "items": {"type": "string"}},
                "agent_daily_token_limit": {"type": "integer"},
                "relay_daily_token_limit": {"type": "integer"},
                "can_control_reasoning": {"type": "boolean"},
                "workstation_enabled": {"type": "boolean"},
                "status": {
                    "type": "string",
                    "enum": ["revoke", "activate"],
                    "description": "可选：同时启停 Key",
                },
            },
            "required": ["key_id"],
        },
        handle_api_key_update,
        read_only=False,
    ),
)
