"""Admin-only MCP tools for LLM token usage and budget alerts.

These tools are deliberately kept out of ``ALL_MCP_TOOLS``: they expose global
accounting data and must never become LLM-selectable scenario tools. The
``/api/usage-mcp`` endpoint serves this collection with the same auth rules as
the regular MCP endpoint.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.core.errors import ServiceError
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolCollection, McpToolDefinition
from app.mcp.runtime import require_session
from app.models.agent import Agent, AgentScenario
from app.models.usage import TokenBudget
from app.services import usage_alerts, usage_stats

SCOPE_LABELS = {"global": "全局", "agent": "Agent", "scenario": "场景", "relay": "模型转发"}
PERIOD_LABELS = {"day": "日", "month": "月"}
STATUS_LABELS = {
    "pending": "待发送",
    "sent": "已发送",
    "failed": "发送失败",
    "skipped": "已跳过",
}
DIMENSION_LABELS = {
    "agent": "Agent",
    "scenario": "场景",
    "model": "模型",
    "call_point": "调用点",
    "user": "用户",
    "api_key": "API Key",
}


def _str(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tokens(value: Any) -> str:
    return f"{int(value or 0):,}"


def _money(value: Any) -> str:
    return f"{float(value or 0):.2f}"


def _budget_amount_text(metric: Any, used: Any, limit: Any) -> tuple[str, str]:
    if str(metric or "amount") == "tokens":
        return f"{int(used or 0):,} Token", f"{int(limit or 0):,} Token"
    return f"{_money(used)} CNY", f"{_money(limit)} CNY"


def _range_text(rng: usage_stats.UsageRange) -> str:
    return f"{rng.start.isoformat()} ~ {rng.end.isoformat()}（{rng.tz}）"


def _range_dict(rng: usage_stats.UsageRange) -> dict[str, str]:
    return {"start": rng.start.isoformat(), "end": rng.end.isoformat(), "timezone": rng.tz}


def _scope_target(
    scope: str,
    agent_id: str,
    scenario_id: str,
    agent_names: dict[str, str] | None = None,
    scenario_names: dict[str, str] | None = None,
) -> str:
    label = SCOPE_LABELS.get(scope, scope)
    if scope == "agent":
        name = (agent_names or {}).get(agent_id)
        return f"{label} {name or agent_id}"
    if scope == "scenario":
        name = (scenario_names or {}).get(scenario_id)
        return f"{label} {name or scenario_id}"
    return label


async def handle_usage_summary(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        rng = usage_stats.parse_range(_str(args.get("start")), _str(args.get("end")))
        data = await usage_stats.summary(
            require_session(),
            rng,
            agent_id=_str(args.get("agent_id")),
            scenario_id=_str(args.get("scenario_id")),
            api_key_id=_str(args.get("api_key_id")),
        )
    except ServiceError as exc:
        return tool_error(exc.message)

    totals = data["totals"]
    previous = data["previous"]
    lines = [
        f"统计区间：{_range_text(rng)}",
        f"总 Token：{_tokens(totals['total_tokens'])}"
        f"（输入 {_tokens(totals['input_tokens'])} / 输出 {_tokens(totals['output_tokens'])}）",
        f"缓存读取 {_tokens(totals['cache_read_tokens'])}，"
        f"缓存写入 {_tokens(totals['cache_creation_tokens'])}，"
        f"推理 {_tokens(totals['reasoning_tokens'])}",
        f"成功请求：{_tokens(totals['requests'])}，LLM 调用：{_tokens(totals['llm_calls'])}，"
        f"回退调用：{_tokens(totals['fallback_calls'])}，"
        f"缺失用量：{_tokens(totals['missing_usage_calls'])}",
        f"估算金额：{_money(totals['amount'])} {totals['currency']}",
    ]
    if previous["total_tokens"]:
        delta = (totals["total_tokens"] - previous["total_tokens"]) / previous["total_tokens"]
        lines.append(
            f"上一周期：{_tokens(previous['total_tokens'])} Token，环比：{delta * 100:+.1f}%"
        )
    if data["by_call_point"]:
        top = data["by_call_point"][:5]
        lines.append(
            "调用点 Top："
            + "；".join(
                f"{item['label'] or item['key']} {_tokens(item['total_tokens'])}"
                for item in top
            )
        )
    for item in data["budget_alerts"]:
        used_text, limit_text = _budget_amount_text(
            item.get("metric"), item.get("used"), item.get("limit")
        )
        lines.append(
            f"预算超限：预算 #{item['budget_id']}（{SCOPE_LABELS.get(item['scope'], item['scope'])}"
            f" · {item['period_key']}）已用 {used_text} / 上限 {limit_text}"
        )
    return tool_ok("\n".join(lines), data, usable=True)


async def handle_usage_breakdown(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    dimension = _str(args.get("dimension")) or "agent"
    try:
        rng = usage_stats.parse_range(_str(args.get("start")), _str(args.get("end")))
        items = await usage_stats.breakdown(
            require_session(),
            rng,
            dimension,
            limit=_int(args.get("limit"), 20),
            agent_id=_str(args.get("agent_id")),
            scenario_id=_str(args.get("scenario_id")),
            api_key_id=_str(args.get("api_key_id")),
        )
    except ServiceError as exc:
        return tool_error(exc.message)

    title = DIMENSION_LABELS.get(dimension, dimension)
    lines = [f"{title}用量排行（{_range_text(rng)}）"]
    if not items:
        lines.append("该区间没有用量数据")
    for item in items:
        lines.append(
            f"- {item['label'] or item['key'] or '-'}：总 Token {_tokens(item['total_tokens'])}"
            f"（输入 {_tokens(item['input_tokens'])} / 输出 {_tokens(item['output_tokens'])}），"
            f"请求 {_tokens(item['requests'])}，金额 {_money(item['amount'])} CNY，"
            f"占比 {item['share'] * 100:.1f}%"
        )
    return tool_ok(
        "\n".join(lines),
        {
            "range": _range_dict(rng),
            "dimension": dimension,
            "items": items,
        },
        usable=True,
    )


async def _name_map(session: Any, model: Any, ids: set[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = (await session.execute(select(model.id, model.name).where(model.id.in_(ids)))).all()
    return {str(row[0]): str(row[1]) for row in rows}


async def handle_usage_budget_list(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    scope = _str(args.get("scope"))
    if scope and scope not in usage_alerts.BUDGET_SCOPES:
        return tool_error(f"scope 只能是 {', '.join(usage_alerts.BUDGET_SCOPES)}")
    active_only = bool(args.get("active_only", True))
    session = require_session()
    budgets = await usage_alerts.list_budgets(session)
    if scope:
        budgets = [item for item in budgets if item["scope"] == scope]
    if active_only:
        budgets = [item for item in budgets if item["is_active"]]
    statuses = await usage_stats.budget_status(session)
    status_map = {item["budget_id"]: item for item in statuses}
    agent_names = await _name_map(
        session, Agent, {item["agent_id"] for item in budgets if item["agent_id"]}
    )
    scenario_names = await _name_map(
        session, AgentScenario, {item["scenario_id"] for item in budgets if item["scenario_id"]}
    )

    items = []
    for budget in budgets:
        status = status_map.get(budget["id"], {})
        items.append(
            {
                **budget,
                "agent_name": agent_names.get(budget["agent_id"], ""),
                "scenario_name": scenario_names.get(budget["scenario_id"], ""),
                "period_key": status.get("period_key", ""),
                "used": status.get("used", 0),
                "ratio": status.get("ratio", 0),
                "threshold_reached": status.get("threshold_reached", False),
                "alerted": status.get("alerted", False),
            }
        )

    lines = [f"预警配置：共 {len(items)} 条"]
    if not items:
        lines.append("暂无预警配置")
    for item in items:
        target = _scope_target(
            item["scope"],
            item["agent_id"],
            item["scenario_id"],
            agent_names,
            scenario_names,
        )
        emails = item["notify_emails"] or "未配置（仅站内告警）"
        state = "已超限" if item["threshold_reached"] else "正常"
        if item["alerted"]:
            state += "（本期已告警）"
        used, limit = _budget_amount_text(item.get("metric"), item.get("used"), item.get("limit"))
        lines.append(
            f"- 预算 #{item['id']} [{target} · {PERIOD_LABELS.get(item['period'], item['period'])}]"
            f" 已用 {used} / 上限 {limit}"
            f"（{item['ratio'] * 100:.1f}%），{state}；收件人：{emails}；"
            f"启用：{'是' if item['is_active'] else '否'}"
        )
    return tool_ok("\n".join(lines), {"items": items}, usable=True)


async def handle_usage_budget_upsert(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    session = require_session()
    budget_id = _int(args.get("budget_id"), 0)
    payload: dict[str, Any] = {}
    for key in ("scope", "period", "agent_id", "scenario_id", "notify_emails", "metric"):
        if key in args and args[key] is not None:
            payload[key] = args[key]
    if "limit" in args and args["limit"] is not None:
        payload["limit"] = args["limit"]
    if "limit_tokens" in args and args["limit_tokens"] is not None:
        payload["limit_tokens"] = args["limit_tokens"]
    if "is_active" in args and args["is_active"] is not None:
        payload["is_active"] = bool(args["is_active"])

    try:
        if budget_id:
            result = await usage_alerts.update_budget(session, budget_id, payload)
            action = "更新"
        else:
            scope = _str(payload.get("scope"))
            period = _str(payload.get("period"))
            if not scope or not period:
                return tool_error("新建预警必须提供 scope（global/agent/scenario/relay）和 period（day/month）")
            agent_id = _str(payload.get("agent_id"))
            scenario_id = _str(payload.get("scenario_id"))
            existing = (
                await session.execute(
                    select(TokenBudget).where(
                        TokenBudget.scope == scope,
                        TokenBudget.agent_id == agent_id,
                        TokenBudget.scenario_id == scenario_id,
                        TokenBudget.period == period,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                result = await usage_alerts.update_budget(session, existing.id, payload)
                action = "更新"
            else:
                result = await usage_alerts.create_budget(session, payload)
                action = "创建"
    except ServiceError as exc:
        return tool_error(exc.message)

    target = _scope_target(result["scope"], result["agent_id"], result["scenario_id"])
    emails = result["notify_emails"] or "未配置（仅站内告警）"
    _, limit_text = _budget_amount_text(result.get("metric"), 0, result.get("limit"))
    text = (
        f"预警已{action}：预算 #{result['id']} [{target} · "
        f"{PERIOD_LABELS.get(result['period'], result['period'])}] 上限 "
        f"{limit_text}；收件人：{emails}；"
        f"启用：{'是' if result['is_active'] else '否'}"
    )
    return tool_ok(text, result, usable=True)


async def handle_usage_alert_list(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    budget_id = _int(args.get("budget_id"), 0) or None
    try:
        items, total = await usage_alerts.list_alerts(
            require_session(),
            budget_id=budget_id,
            status=_str(args.get("status")),
            start=_str(args.get("start")),
            end=_str(args.get("end")),
            limit=_int(args.get("limit"), 50),
            offset=_int(args.get("offset"), 0),
        )
    except ServiceError as exc:
        return tool_error(exc.message)

    lines = [f"预警邮件记录：共 {total} 条，当前返回 {len(items)} 条"]
    if not items:
        lines.append("没有符合条件的预警记录")
    for item in items:
        target = _scope_target(item["scope"], item["agent_id"], item["scenario_id"])
        state = STATUS_LABELS.get(item["send_status"], item["send_status"])
        used_text, limit_text = _budget_amount_text(
            item.get("metric"), item.get("used"), item.get("limit")
        )
        lines.append(
            f"- #{item['id']} 预算 #{item['budget_id']} [{target} · {item['period_key']}]"
            f" 已用 {used_text} / 上限 {limit_text}；"
            f"收件人：{item['recipients'] or '-'}；状态：{state}；"
            f"触发时间：{item['created_at'] or '-'}"
            + (f"；发送时间：{item['sent_at']}" if item["sent_at"] else "")
            + (f"；错误：{item['send_error']}" if item["send_error"] else "")
        )
    return tool_ok("\n".join(lines), {"items": items, "total": total}, usable=True)


async def handle_usage_alert_test_email(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    recipients = _str(args.get("to")) or _str(args.get("email"))
    budget_id = _int(args.get("budget_id"), 0) or None
    try:
        data = await usage_alerts.send_test_email_to(
            require_session(), recipients, budget_id
        )
    except ServiceError as exc:
        return tool_error(exc.message)
    return tool_ok(
        f"测试邮件已发送至：{', '.join(data['recipients'])}",
        data,
        usable=True,
    )


USAGE_SUMMARY = McpToolDefinition(
    id="usage_summary",
    title="Token 用量汇总",
    description=(
        "查询指定日期区间内的 Token 总用量、输入/输出/缓存/推理 Token、请求数、LLM 调用数、"
        "回退调用数、估算金额，并附带上一周期对比和预算超限提示。"
        "start/end 省略时默认最近 30 天，日期格式 YYYY-MM-DD。"
    ),
    remark="运维 MCP：复用 usage_stats.summary；全局视角，不进管道候选池。",
    input_schema={
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "开始日期 YYYY-MM-DD，省略为 30 天前"},
            "end": {"type": "string", "description": "结束日期 YYYY-MM-DD，省略为今天"},
            "agent_id": {"type": "string", "description": "只看某个 Agent"},
            "scenario_id": {"type": "string", "description": "只看某个场景"},
            "api_key_id": {"type": "string", "description": "只看某个 API Key"},
        },
    },
    output_schema={"type": "object"},
    handler=handle_usage_summary,
    result_mode="passthrough",
    cross_scenario=True,
    read_only=True,
)

USAGE_BREAKDOWN = McpToolDefinition(
    id="usage_breakdown",
    title="Token 用量维度排行",
    description=(
        "按维度拆解 Token 消耗，用于回答「哪些 Agent / 场景 / 模型 / 调用点 / 用户 / API Key 消耗最多」。"
        "dimension 可选 agent、scenario、model、call_point、user、api_key；默认 agent。"
        "返回总 Token、输入/输出 Token、请求数、金额和占比，按总 Token 降序。"
    ),
    remark="运维 MCP：复用 usage_stats.breakdown；标签含 Agent/场景名称与模型键。",
    input_schema={
        "type": "object",
        "properties": {
            "dimension": {
                "type": "string",
                "enum": ["agent", "scenario", "model", "call_point", "user", "api_key"],
                "description": "拆解维度，默认 agent",
                "default": "agent",
            },
            "start": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
            "end": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
            "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100", "default": 20},
            "agent_id": {"type": "string", "description": "只看某个 Agent"},
            "scenario_id": {"type": "string", "description": "只看某个场景"},
            "api_key_id": {"type": "string", "description": "只看某个 API Key"},
        },
    },
    output_schema={"type": "object"},
    handler=handle_usage_breakdown,
    result_mode="passthrough",
    cross_scenario=True,
    read_only=True,
)

USAGE_BUDGET_LIST = McpToolDefinition(
    id="usage_budget_list",
    title="预警配置与当前用量",
    description=(
        "查询已配置的 Token 预算预警（全局 / Agent / 场景 / 模型转发 × 日 / 月），"
        "包含计量单位（金额或 Token）、预算上限、预警收件邮箱、当前周期已用量、是否已超限、本期是否已发过告警。"
    ),
    remark="运维 MCP：汇总 usage_alerts.list_budgets 与 usage_stats.budget_status。",
    input_schema={
        "type": "object",
        "properties": {
            "scope": {
                "type": "string",
                "enum": ["global", "agent", "scenario", "relay"],
                "description": "只看某个预算范围",
            },
            "active_only": {
                "type": "boolean",
                "description": "只返回启用的预算，默认 true",
                "default": True,
            },
        },
    },
    output_schema={"type": "object"},
    handler=handle_usage_budget_list,
    result_mode="passthrough",
    cross_scenario=True,
    read_only=True,
)

USAGE_BUDGET_UPSERT = McpToolDefinition(
    id="usage_budget_upsert",
    title="设置预警邮件与预算",
    description=(
        "创建或更新 Token 预算预警，并在超限时向 notify_emails 发邮件。"
        "scope 为 global/agent/scenario/relay，period 为 day/month。"
        "metric 为计量单位：amount（金额，用 limit 传元）或 tokens（用 limit_tokens 传 token 数，最小 1000）；"
        "notify_emails 为逗号分隔的邮箱。不传 budget_id 时按 scope+agent_id+scenario_id+period "
        "自然键查找，存在则更新、不存在则创建；传 budget_id 直接更新。"
        "is_active=false 可停用预警。"
    ),
    remark=(
        "运维 MCP：包装 usage_alerts.create/update；按自然键 upsert 避免重复 409。"
        "写操作，绑定到对话场景前请确认授权边界。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "budget_id": {"type": "integer", "description": "要更新的预算 ID；省略则按自然键 upsert"},
            "scope": {
                "type": "string",
                "enum": ["global", "agent", "scenario", "relay"],
                "description": "预算范围",
            },
            "agent_id": {"type": "string", "description": "scope=agent 时必填"},
            "scenario_id": {"type": "string", "description": "scope=scenario 时必填"},
            "period": {"type": "string", "enum": ["day", "month"], "description": "预算周期"},
            "metric": {
                "type": "string",
                "enum": ["amount", "tokens"],
                "description": "计量单位，默认 amount（金额）",
            },
            "limit": {"type": "number", "description": "预算上限（CNY），metric=amount 时使用"},
            "limit_tokens": {
                "type": "integer",
                "description": "预算上限（token 数，最小 1000），metric=tokens 时使用",
            },
            "notify_emails": {
                "type": "string",
                "description": "预警收件邮箱，逗号分隔；留空则只做站内告警",
            },
            "is_active": {"type": "boolean", "description": "是否启用，默认 true"},
        },
    },
    output_schema={"type": "object"},
    handler=handle_usage_budget_upsert,
    result_mode="passthrough",
    cross_scenario=True,
    read_only=False,
)

USAGE_ALERT_LIST = McpToolDefinition(
    id="usage_alert_list",
    title="查询预警邮件记录",
    description=(
        "查询预算超限触发的预警邮件记录，可按预算 ID、发送状态（pending/sent/failed/skipped）"
        "和触发日期区间过滤。返回已用金额、上限、收件人、发送状态、发送时间与失败原因。"
    ),
    remark="运维 MCP：新增 usage_alerts.list_alerts；按触发时间倒序分页。",
    input_schema={
        "type": "object",
        "properties": {
            "budget_id": {"type": "integer", "description": "只看某条预算的预警"},
            "status": {
                "type": "string",
                "enum": ["pending", "sent", "failed", "skipped"],
                "description": "发送状态",
            },
            "start": {"type": "string", "description": "触发开始日期 YYYY-MM-DD"},
            "end": {"type": "string", "description": "触发结束日期 YYYY-MM-DD"},
            "limit": {"type": "integer", "description": "返回条数，默认 50，最大 200", "default": 50},
            "offset": {"type": "integer", "description": "分页偏移，默认 0", "default": 0},
        },
    },
    output_schema={"type": "object"},
    handler=handle_usage_alert_list,
    result_mode="passthrough",
    cross_scenario=True,
    read_only=True,
)

USAGE_ALERT_TEST_EMAIL = McpToolDefinition(
    id="usage_alert_test_email",
    title="发送预警测试邮件",
    description=(
        "向指定邮箱发送一封预警通道测试邮件，用于验证 SMTP 配置是否可用。"
        "to 为逗号分隔的收件邮箱；可选 budget_id，带上后会展示该预算的当前用量快照。"
        "SMTP 未配置或发送失败会返回错误。"
    ),
    remark=(
        "运维 MCP：新增 usage_alerts.send_test_email_to；邮件标题带「预警邮件测试」。"
        "写操作，绑定到对话场景前请确认授权边界。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "to": {"type": "string", "description": "收件邮箱，多个用逗号分隔"},
            "budget_id": {
                "type": "integer",
                "description": "可选：用某条预算的真实用量填充邮件内容",
            },
        },
        "required": ["to"],
    },
    output_schema={"type": "object"},
    handler=handle_usage_alert_test_email,
    result_mode="passthrough",
    cross_scenario=True,
    read_only=False,
)

ADMIN_USAGE_TOOLS = McpToolCollection(
    (
        USAGE_SUMMARY,
        USAGE_BREAKDOWN,
        USAGE_BUDGET_LIST,
        USAGE_BUDGET_UPSERT,
        USAGE_ALERT_LIST,
        USAGE_ALERT_TEST_EMAIL,
    )
)