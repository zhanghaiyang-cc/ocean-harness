"""Admin operations MCP tools for scenario-bound ops agents.

Every tool here is explicitly bound to a scenario by an operator; none of them
is auto-selected by the pipeline. Read tools stay read-only, write tools reuse
the same services as the admin API so authorization and validation semantics
do not fork.

Tools are tagged ``OH运营`` in the admin catalog. The tag is seeded on startup
by :func:`ensure_ops_tags`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.errors import ServiceError
from app.core.secret_codec import mask_url_secrets
from app.core.timeutils import local_day_bounds
from app.mcp.admin_ops_ext import EXTENDED_OPS_TOOL_IDS, new_ops_tool_definitions
from app.mcp.envelope import tool_ok
from app.mcp.models import EXECUTION_MODE_SCHEDULED_TASK, McpToolDefinition
from app.mcp.ops_common import (
    TEXT_ROW_LIMIT,
    OpsArgumentError,
    _bool,
    _clamp,
    _float,
    _int,
    _iso,
    _list_lines,
    _money,
    _ops_handler,
    _str,
    _tokens,
)
from app.mcp.runtime import require_session
from app.models.agent import Agent, AgentScenario
from app.models.api_key import ApiKey
from app.models.app import App
from app.models.end_user import EndUser, EndUserAgent
from app.models.knowledge import KbFile, KnowledgeBase
from app.models.session import ChatSession, Message, PipelineRun
from app.models.skill import Skill
from app.models.tool_tag import McpToolTag
from app.models.trace_score import TraceScore

OPS_TAG = "OH运营"

# Already shipped through /api/usage-mcp and re-exposed in the main catalog.
USAGE_OPS_TOOL_IDS: tuple[str, ...] = (
    "usage_summary",
    "usage_breakdown",
    "usage_budget_list",
    "usage_budget_upsert",
    "usage_alert_list",
    "usage_alert_test_email",
)

OPS_TOOL_IDS: tuple[str, ...] = (
    # read-only
    "ops_dashboard_summary",
    "ops_entity_count",
    "ops_activity_rank",
    "ops_run_list",
    "ops_agent_list",
    "ops_scenario_list",
    "ops_scenario_detail",
    "ops_session_list",
    "ops_session_detail",
    "ops_session_turns",
    "ops_enduser_list",
    "ops_enduser_detail",
    "ops_knowledge_base_list",
    "ops_knowledge_file_list",
    "ops_knowledge_chunks",
    "ops_knowledge_search",
    "ops_skill_list",
    "ops_model_list",
    "ops_model_price",
    "ops_prompt_optimize",
    "ops_api_key_list",
    "ops_api_key_usage_status",
    "ops_usage_timeseries",
    "ops_usage_requests",
    "ops_trace_score_summary",
    "ops_trace_detail",
    "ops_tool_catalog",
    "ops_mcp_server_list",
    # write
    "ops_agent_upsert",
    "ops_scenario_upsert",
    "ops_scenario_bind",
    "ops_scenario_unbind",
    "ops_skill_upsert",
    "ops_enduser_upsert",
    "ops_knowledge_base_upsert",
    "ops_knowledge_file_retry",
    "ops_knowledge_reindex",
    "ops_model_binding_upsert",
    "ops_api_key_set_active",
    "ops_mcp_server_sync",
    "ops_mcp_server_tool_toggle",
    "ops_tool_tag_set",
    "ops_tool_tag_rename",
    *EXTENDED_OPS_TOOL_IDS,
)

ALL_OPS_TOOL_IDS: tuple[str, ...] = (*USAGE_OPS_TOOL_IDS, *OPS_TOOL_IDS)


async def _count(model: Any, *conditions: Any) -> int:
    stmt = select(func.count()).select_from(model)
    if conditions:
        stmt = stmt.where(*conditions)
    return int((await require_session().execute(stmt)).scalar_one())

PERIOD_LABELS = {
    "today": "今天",
    "yesterday": "昨天",
    "last_7_days": "最近 7 天",
    "last_30_days": "最近 30 天",
    "this_month": "本月",
    "all": "全部时间",
    "custom": "自定义区间",
}


@dataclass(frozen=True)
class _Window:
    period: str
    label: str
    start: date | None
    end: date | None
    lower: datetime | None
    upper: datetime | None
    previous_start: date | None = None
    previous_end: date | None = None
    previous_lower: datetime | None = None
    previous_upper: datetime | None = None


@dataclass(frozen=True)
class _EntitySpec:
    label: str
    unit: str
    model: Any
    created_at: Any
    scope: str


ENTITY_SPECS: dict[str, _EntitySpec] = {
    "end_users": _EntitySpec("终端用户", "个", EndUser, EndUser.created_at, "user"),
    "sessions": _EntitySpec("会话", "个", ChatSession, ChatSession.created_at, "session"),
    "messages": _EntitySpec("消息", "条", Message, Message.created_at, "session_related"),
    "pipeline_runs": _EntitySpec(
        "流水线运行", "次", PipelineRun, PipelineRun.created_at, "pipeline_run"
    ),
    "agents": _EntitySpec("Agent", "个", Agent, Agent.created_at, "none"),
    "scenarios": _EntitySpec("场景", "个", AgentScenario, AgentScenario.created_at, "none"),
    "skills": _EntitySpec("技能", "个", Skill, Skill.created_at, "none"),
    "apps": _EntitySpec("应用", "个", App, App.created_at, "none"),
    "knowledge_bases": _EntitySpec(
        "知识库", "个", KnowledgeBase, KnowledgeBase.created_at, "none"
    ),
    "knowledge_files": _EntitySpec(
        "知识库文件", "个", KbFile, KbFile.created_at, "knowledge_file"
    ),
    "api_keys": _EntitySpec("API Key", "个", ApiKey, ApiKey.created_at, "none"),
    "trace_scores": _EntitySpec(
        "Trace 评分", "条", TraceScore, TraceScore.created_at, "direct"
    ),
}

# Models often emit singular forms; accept them instead of failing the step.
ENTITY_ALIASES = {
    "end_user": "end_users",
    "user": "end_users",
    "users": "end_users",
    "session": "sessions",
    "message": "messages",
    "run": "pipeline_runs",
    "runs": "pipeline_runs",
    "pipeline_run": "pipeline_runs",
    "agent": "agents",
    "scenario": "scenarios",
    "skill": "skills",
    "app": "apps",
    "knowledge_base": "knowledge_bases",
    "kb": "knowledge_bases",
    "knowledge_file": "knowledge_files",
    "kb_file": "knowledge_files",
    "api_key": "api_keys",
    "apikey": "api_keys",
    "trace": "trace_scores",
    "trace_score": "trace_scores",
}


def _resolve_entity(value: str) -> tuple[str, _EntitySpec] | None:
    key = value.strip().casefold()
    canonical = key if key in ENTITY_SPECS else ENTITY_ALIASES.get(key, "")
    spec = ENTITY_SPECS.get(canonical)
    return (canonical, spec) if spec is not None else None


def _resolve_window(args: dict[str, Any], *, default_period: str = "today") -> _Window:
    from app.services import usage_stats

    today = usage_stats.local_today()
    raw_start = _str(args.get("start"))
    raw_end = _str(args.get("end"))
    if raw_start or raw_end:
        try:
            end = date.fromisoformat(raw_end) if raw_end else today
            start = date.fromisoformat(raw_start) if raw_start else end
        except ValueError as exc:
            raise OpsArgumentError("日期格式不正确，应为 YYYY-MM-DD") from exc
        if start > end:
            raise OpsArgumentError("start 不能晚于 end")
        period = "custom"
    else:
        period = _str(args.get("period"), default_period) or default_period
        if period == "all":
            return _Window(period, PERIOD_LABELS["all"], None, None, None, None)
        if period == "today":
            start = end = today
        elif period == "yesterday":
            start = end = today - timedelta(days=1)
        elif period == "last_7_days":
            start, end = today - timedelta(days=6), today
        elif period == "last_30_days":
            start, end = today - timedelta(days=29), today
        elif period == "this_month":
            start, end = date(today.year, today.month, 1), today
        else:
            raise OpsArgumentError(
                "period 只能是 today/yesterday/last_7_days/last_30_days/this_month/all，"
                "或改用 start/end 指定日期"
            )
    lower, upper = local_day_bounds(start, end, usage_stats.UsageRange(start, end).tz)
    span = (end - start).days + 1
    previous_end = start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=span - 1)
    previous_lower, previous_upper = local_day_bounds(
        previous_start, previous_end, usage_stats.UsageRange(start, end).tz
    )
    return _Window(
        period=period,
        label=PERIOD_LABELS.get(period, period),
        start=start,
        end=end,
        lower=lower,
        upper=upper,
        previous_start=previous_start,
        previous_end=previous_end,
        previous_lower=previous_lower,
        previous_upper=previous_upper,
    )


def _entity_scope_conditions(
    spec: _EntitySpec,
    *,
    agent_id: str = "",
    scenario_id: str = "",
    kb_id: str = "",
) -> list[Any]:
    if spec.scope == "none":
        return []
    if spec.scope == "session":
        conditions: list[Any] = []
        if agent_id:
            conditions.append(ChatSession.agent_id == agent_id)
        if scenario_id:
            conditions.append(ChatSession.scenario_id == scenario_id)
        return conditions
    if spec.scope == "session_related":
        if not agent_id and not scenario_id:
            return []
        subquery = select(ChatSession.id)
        if agent_id:
            subquery = subquery.where(ChatSession.agent_id == agent_id)
        if scenario_id:
            subquery = subquery.where(ChatSession.scenario_id == scenario_id)
        return [Message.session_id.in_(subquery)]
    if spec.scope == "pipeline_run":
        conditions = []
        if scenario_id:
            conditions.append(PipelineRun.scenario_id == scenario_id)
        if agent_id:
            conditions.append(
                PipelineRun.session_id.in_(
                    select(ChatSession.id).where(ChatSession.agent_id == agent_id)
                )
            )
        return conditions
    if spec.scope == "user":
        conditions = []
        if agent_id:
            conditions.append(
                EndUser.id.in_(
                    select(EndUserAgent.user_id).where(EndUserAgent.agent_id == agent_id)
                )
            )
        if scenario_id:
            conditions.append(
                EndUser.id.in_(
                    select(ChatSession.user_id).where(
                        ChatSession.scenario_id == scenario_id
                    )
                )
            )
        return conditions
    if spec.scope == "knowledge_file":
        return [KbFile.kb_id == kb_id] if kb_id else []
    if spec.scope == "direct":
        conditions = []
        if agent_id:
            conditions.append(TraceScore.agent_id == agent_id)
        if scenario_id:
            conditions.append(TraceScore.scenario_id == scenario_id)
        return conditions
    return []


def _catalog_line(item: dict[str, Any]) -> str:
    marks: list[str] = []
    if item["tags"]:
        marks.append("标签 " + "/".join(item["tags"]))
    if item["read_only"]:
        marks.append("只读")
    if item["plugin_type"]:
        marks.append(f"插件:{item['plugin_type']}")
    if item["bound"] is not None:
        marks.append("已绑定" if item["bound"] else "未绑定")
    suffix = f"（{'；'.join(marks)}）" if marks else ""
    return f"- {item['id']}：{item['title']}{suffix}"


# ------------------------------------------------------------------ read tools


@_ops_handler
async def handle_dashboard_summary(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats

    session = require_session()
    today = usage_stats.local_today()
    today_data = await usage_stats.summary(session, usage_stats.UsageRange(today, today))
    month_start = date(today.year, today.month, 1)
    month_data = await usage_stats.summary(
        session, usage_stats.UsageRange(month_start, today)
    )
    budgets = await usage_stats.budget_status(session)
    data = {
        "agents": await _count(Agent),
        "scenarios": await _count(AgentScenario),
        "sessions": await _count(ChatSession),
        "messages": await _count(Message),
        "pipeline_runs": await _count(PipelineRun),
        "skills": await _count(Skill),
        "apps": await _count(App),
        "today_tokens": today_data["totals"]["total_tokens"],
        "today_amount": today_data["totals"]["amount"],
        "month_tokens": month_data["totals"]["total_tokens"],
        "month_amount": month_data["totals"]["amount"],
        "budget_alerts": len([item for item in budgets if item["threshold_reached"]]),
        "as_of": today.isoformat(),
    }
    lines = [
        f"后台概览（{data['as_of']}）",
        f"Agent {data['agents']} / 场景 {data['scenarios']} / 应用 {data['apps']} / 技能 {data['skills']}",
        f"会话 {data['sessions']} / 消息 {data['messages']} / 流水线运行 {data['pipeline_runs']}",
        f"今日 Token：{_tokens(data['today_tokens'])}，金额 {_money(data['today_amount'])} CNY",
        f"本月 Token：{_tokens(data['month_tokens'])}，金额 {_money(data['month_amount'])} CNY",
        f"预算超限：{data['budget_alerts']} 条",
    ]
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_entity_count(args: dict[str, Any]) -> dict[str, Any]:
    entity = _str(args.get("entity"))
    resolved = _resolve_entity(entity)
    if resolved is None:
        raise OpsArgumentError(
            "entity 只能是 " + "/".join(ENTITY_SPECS) + " 之一"
        )
    entity, spec = resolved
    window = _resolve_window(args)
    agent_id = _str(args.get("agent_id"))
    scenario_id = _str(args.get("scenario_id"))
    kb_id = _str(args.get("kb_id"))
    group_by = _str(args.get("group_by"), "none") or "none"
    if group_by not in {"none", "day"}:
        raise OpsArgumentError("group_by 只能是 none 或 day")

    session = require_session()
    scope = _entity_scope_conditions(
        spec, agent_id=agent_id, scenario_id=scenario_id, kb_id=kb_id
    )
    time_conditions: list[Any] = []
    if window.lower is not None and window.upper is not None:
        time_conditions = [
            spec.created_at >= window.lower,
            spec.created_at < window.upper,
        ]
    count = await _count(spec.model, *scope, *time_conditions)
    total = await _count(spec.model, *scope)
    previous = None
    if window.previous_lower is not None and window.previous_upper is not None:
        previous = await _count(
            spec.model,
            *scope,
            spec.created_at >= window.previous_lower,
            spec.created_at < window.previous_upper,
        )

    series: list[dict[str, Any]] = []
    if group_by == "day" and window.lower is not None and window.upper is not None:
        day_col = func.date(spec.created_at)
        rows = (
            await session.execute(
                select(day_col, func.count())
                .select_from(spec.model)
                .where(*scope, *time_conditions)
                .group_by(day_col)
                .order_by(day_col)
            )
        ).all()
        series = [{"date": str(row[0]), "count": int(row[1])} for row in rows]

    if window.start is None:
        range_text = PERIOD_LABELS["all"]
    else:
        range_text = f"{window.start.isoformat()} ~ {window.end.isoformat()}（{window.label}）"
    lines = [f"{spec.label}数量（{range_text}）"]
    if window.start is None:
        lines.append(f"- 累计：{count} {spec.unit}")
    else:
        lines.append(f"- 区间内：{count} {spec.unit}")
        lines.append(f"- 全量累计：{total} {spec.unit}")
        if previous is not None:
            if previous == 0:
                delta_text = "上期为 0，无法计算环比"
            else:
                delta_text = f"{(count - previous) / previous * 100:+.1f}%"
            lines.append(f"- 上一周期：{previous} {spec.unit}，环比 {delta_text}")
    if series:
        shown = series[-31:]
        lines.append(
            "按天："
            + "；".join(f"{item['date']} {item['count']}" for item in shown)
        )
        if len(series) > len(shown):
            lines.append(f"- 仅展示最近 {len(shown)} 天，共 {len(series)} 天有数据")

    data = {
        "entity": entity,
        "label": spec.label,
        "unit": spec.unit,
        "range": {
            "period": window.period,
            "start": window.start.isoformat() if window.start else "",
            "end": window.end.isoformat() if window.end else "",
            "previous_start": (
                window.previous_start.isoformat() if window.previous_start else ""
            ),
            "previous_end": (
                window.previous_end.isoformat() if window.previous_end else ""
            ),
        },
        "count": count,
        "total": total,
        "previous": previous,
        "delta_pct": (
            round((count - previous) / previous * 100, 1)
            if previous
            else None
        ),
        "group_by": group_by,
        "series": series,
        "filters": {
            "agent_id": agent_id,
            "scenario_id": scenario_id,
            "kb_id": kb_id,
        },
    }
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_activity_rank(args: dict[str, Any]) -> dict[str, Any]:
    group_by = _str(args.get("group_by"), "agent") or "agent"
    metric = _str(args.get("metric"), "sessions") or "sessions"
    if group_by not in {"agent", "scenario", "user"}:
        raise OpsArgumentError("group_by 只能是 agent/scenario/user")
    if metric not in {"sessions", "messages", "tokens"}:
        raise OpsArgumentError("metric 只能是 sessions/messages/tokens")
    window = _resolve_window(args, default_period="last_7_days")
    limit = _clamp(_int(args.get("limit"), 10), 1, 50)
    session = require_session()
    metric_labels = {"sessions": "会话数", "messages": "消息数", "tokens": "Token"}
    group_labels = {"agent": "Agent", "scenario": "场景", "user": "用户"}
    data_label = f"{group_labels[group_by]}活跃排行"
    scope_text = (
        "全部时间" if window.start is None
        else f"{window.start.isoformat()} ~ {window.end.isoformat()}（{window.label}）"
    )

    if metric == "tokens":
        from app.services import usage_stats

        if window.start is None or window.end is None:
            raise OpsArgumentError("Token 排行需要指定 period 或 start/end")
        items = await usage_stats.breakdown(
            session,
            usage_stats.UsageRange(window.start, window.end),
            group_by,
            limit=limit,
        )
        rows = [
            {
                "key": item["key"],
                "label": item["label"] or item["key"] or "（未归属）",
                "tokens": int(item["total_tokens"]),
                "requests": int(item["requests"]),
                "amount": item["amount"],
                "share": item["share"],
            }
            for item in items
        ]
        lines = [f"{data_label}（{scope_text}，按 Token）"]
        for row in rows:
            lines.append(
                f"- {row['label']}：Token {_tokens(row['tokens'])}，"
                f"请求 {_tokens(row['requests'])}，金额 {_money(row['amount'])}，"
                f"占比 {row['share'] * 100:.1f}%"
            )
        if not rows:
            lines.append("该区间没有用量数据")
        return tool_ok(
            "\n".join(lines),
            {
                "group_by": group_by,
                "metric": metric,
                "range": {
                    "start": window.start.isoformat(),
                    "end": window.end.isoformat(),
                },
                "items": rows,
            },
            usable=True,
        )

    group_col = {
        "agent": ChatSession.agent_id,
        "scenario": ChatSession.scenario_id,
        "user": ChatSession.user_id,
    }[group_by]
    if metric == "sessions":
        conditions: list[Any] = []
        if window.lower is not None and window.upper is not None:
            conditions.extend(
                [
                    ChatSession.created_at >= window.lower,
                    ChatSession.created_at < window.upper,
                ]
            )
        if group_by == "scenario":
            conditions.extend(
                [ChatSession.scenario_id.is_not(None), ChatSession.scenario_id != ""]
            )
        if group_by == "user":
            conditions.extend(
                [ChatSession.user_id.is_not(None), ChatSession.user_id != ""]
            )
        rows = (
            await session.execute(
                select(group_col, func.count())
                .where(*conditions)
                .group_by(group_col)
                .order_by(func.count().desc())
                .limit(limit)
            )
        ).all()
    else:
        conditions = []
        if window.lower is not None and window.upper is not None:
            conditions.extend(
                [
                    Message.created_at >= window.lower,
                    Message.created_at < window.upper,
                ]
            )
        if group_by == "scenario":
            conditions.extend(
                [ChatSession.scenario_id.is_not(None), ChatSession.scenario_id != ""]
            )
        if group_by == "user":
            conditions.extend(
                [ChatSession.user_id.is_not(None), ChatSession.user_id != ""]
            )
        rows = (
            await session.execute(
                select(group_col, func.count())
                .select_from(Message)
                .join(ChatSession, Message.session_id == ChatSession.id)
                .where(*conditions)
                .group_by(group_col)
                .order_by(func.count().desc())
                .limit(limit)
            )
        ).all()
    counts = [(str(row[0]), int(row[1])) for row in rows]

    keys = {key for key, _count in counts}
    labels: dict[str, str] = {}
    if keys:
        if group_by == "agent":
            labels = {
                str(row[0]): str(row[1])
                for row in (
                    await session.execute(
                        select(Agent.id, Agent.name).where(Agent.id.in_(keys))
                    )
                ).all()
            }
        elif group_by == "scenario":
            labels = {
                str(row[0]): str(row[1])
                for row in (
                    await session.execute(
                        select(AgentScenario.id, AgentScenario.name).where(
                            AgentScenario.id.in_(keys)
                        )
                    )
                ).all()
            }
        else:
            user_rows = (
                await session.execute(
                    select(EndUser.id, EndUser.basic_info).where(EndUser.id.in_(keys))
                )
            ).all()
            for user_id, basic_info in user_rows:
                name = ""
                if isinstance(basic_info, dict):
                    name = str(basic_info.get("name") or "").strip()
                labels[str(user_id)] = name or str(user_id)

    total_count = sum(count for _key, count in counts)
    items = [
        {
            "key": key,
            "label": labels.get(key, key),
            "value": count,
            "share": round(count / total_count, 6) if total_count else 0,
        }
        for key, count in counts
    ]
    lines = [f"{data_label}（{scope_text}，按{metric_labels[metric]}）"]
    for item in items:
        lines.append(f"- {item['label']}：{item['value']}，占比 {item['share'] * 100:.1f}%")
    if not items:
        lines.append("该区间没有数据")
    return tool_ok(
        "\n".join(lines),
        {
            "group_by": group_by,
            "metric": metric,
            "range": {
                "start": window.start.isoformat() if window.start else "",
                "end": window.end.isoformat() if window.end else "",
            },
            "items": items,
        },
        usable=True,
    )


@_ops_handler
async def handle_run_list(args: dict[str, Any]) -> dict[str, Any]:
    session = require_session()
    window = _resolve_window(args)
    status = _str(args.get("status"))
    agent_id = _str(args.get("agent_id"))
    scenario_id = _str(args.get("scenario_id"))
    session_id = _str(args.get("session_id"))
    error_only = _bool(args.get("error_only"), False)
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)

    conditions: list[Any] = []
    if window.lower is not None and window.upper is not None:
        conditions.extend(
            [PipelineRun.created_at >= window.lower, PipelineRun.created_at < window.upper]
        )
    if status:
        conditions.append(PipelineRun.status == status)
    if error_only:
        conditions.append(PipelineRun.error != "")
    if scenario_id:
        conditions.append(PipelineRun.scenario_id == scenario_id)
    if session_id:
        conditions.append(PipelineRun.session_id == session_id)
    if agent_id:
        conditions.append(
            PipelineRun.session_id.in_(
                select(ChatSession.id).where(ChatSession.agent_id == agent_id)
            )
        )

    total = await _count(PipelineRun, *conditions)
    status_rows = (
        await session.execute(
            select(PipelineRun.status, func.count())
            .where(*conditions)
            .group_by(PipelineRun.status)
        )
    ).all()
    error_rows = (
        await session.execute(
            select(PipelineRun.error, func.count())
            .where(*conditions, PipelineRun.error != "")
            .group_by(PipelineRun.error)
            .order_by(func.count().desc())
            .limit(5)
        )
    ).all()
    rows = (
        await session.execute(
            select(PipelineRun)
            .where(*conditions)
            .order_by(PipelineRun.created_at.desc(), PipelineRun.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    session_ids = {row.session_id for row in rows}
    sessions = {
        item.id: item
        for item in (
            await session.execute(select(ChatSession).where(ChatSession.id.in_(session_ids)))
        ).scalars().all()
    } if session_ids else {}
    agent_names = {
        row[0]: row[1]
        for row in (
            await session.execute(
                select(Agent.id, Agent.name).where(
                    Agent.id.in_({item.agent_id for item in sessions.values()})
                )
            )
        ).all()
    } if sessions else {}
    scenario_names = {
        row[0]: row[1]
        for row in (
            await session.execute(
                select(AgentScenario.id, AgentScenario.name).where(
                    AgentScenario.id.in_(
                        {item.scenario_id for item in sessions.values() if item.scenario_id}
                    )
                )
            )
        ).all()
    } if sessions else {}

    items = []
    for run in rows:
        chat = sessions.get(run.session_id)
        items.append(
            {
                "id": run.id,
                "public_id": run.public_id,
                "session_id": run.session_id,
                "session_title": chat.title if chat else "",
                "agent_id": chat.agent_id if chat else "",
                "agent_name": agent_names.get(chat.agent_id, "") if chat else "",
                "scenario_id": run.scenario_id or "",
                "scenario_name": scenario_names.get(run.scenario_id or "", ""),
                "pipeline": run.pipeline,
                "action": run.action,
                "status": run.status,
                "error": run.error,
                "duration_ms": run.duration_ms,
                "request_id": run.request_id,
                "trace_id": run.trace_id,
                "created_at": _iso(run.created_at),
            }
        )
    by_status = {str(row[0]): int(row[1]) for row in status_rows}
    top_errors = [{"error": str(row[0])[:200], "count": int(row[1])} for row in error_rows]
    scope_text = "" if window.start is None else f"（{window.label}）"
    lines = [
        f"流水线运行共 {total} 次{scope_text}，状态：" + "；".join(
            f"{key} {value}" for key, value in by_status.items()
        ),
    ]
    for item in top_errors:
        lines.append(f"- 错误原因 × {item['count']}：{item['error']}")
    lines.extend(
        _list_lines(
            f"运行明细（offset={offset}）",
            items,
            lambda item: (
                f"- {item['public_id']} {item['status']}/{item['action']} "
                f"{item['duration_ms']}ms @ {item['session_title'] or item['session_id']}"
                f"（{item['agent_name'] or item['agent_id']}）"
                + (f" 错误:{item['error']}" if item["error"] else "")
            ),
        )
    )
    return tool_ok(
        "\n".join(lines),
        {
            "range": {
                "period": window.period,
                "start": window.start.isoformat() if window.start else "",
                "end": window.end.isoformat() if window.end else "",
            },
            "total": total,
            "by_status": by_status,
            "top_errors": top_errors,
            "items": items,
            "returned": len(items),
            "offset": offset,
            "has_more": offset + len(items) < total,
        },
        usable=True,
    )


@_ops_handler
async def handle_session_turns(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import session_turns
    from app.services.sessions import SessionRepository

    session_id = _str(args.get("session_id"))
    if not session_id:
        raise OpsArgumentError("session_id 不能为空")
    status = _str(args.get("status"))
    failed_only = _bool(args.get("failed_only"), False)
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    max_chars = _clamp(_int(args.get("max_message_chars"), 200), 40, 1000)
    session = require_session()
    repo = SessionRepository(session)
    chat_session = await repo.get(session_id)
    turns, _, _ = await session_turns.list_turns(session, chat_session, limit=200)
    runs = await repo.list_runs(session_id, limit=200)
    errors = {run.id: run.error for run in runs}
    if status:
        turns = [item for item in turns if item["status"] == status]
    if failed_only:
        turns = [
            item
            for item in turns
            if item["status"] in {"error", "failed", "aborted", "timeout"}
            or errors.get(item["run_id"] or 0)
        ]
    selected = turns[-limit:]
    items = []
    for turn in selected:
        messages = turn["messages"]
        user_text = next(
            (str(item.content or "") for item in messages if item.role == "user"), ""
        )
        reply_text = next(
            (str(item.content or "") for item in messages if item.role == "assistant"), ""
        )
        usage = turn.get("usage") or {}
        items.append(
            {
                "index": turn["index"],
                "status": turn["status"],
                "action": turn["action"],
                "pipeline": turn["pipeline"],
                "duration_ms": turn["duration_ms"],
                "request_id": turn["request_id"],
                "trace_id": turn["trace_id"],
                "run_public_id": turn["run_public_id"],
                "tokens": int(usage.get("total_tokens") or 0),
                "error": errors.get(turn["run_id"] or 0, ""),
                "user_message": user_text[:max_chars],
                "reply": reply_text[:max_chars],
                "message_count": len(messages),
                "started_at": _iso(turn["started_at"]),
            }
        )
    lines = _list_lines(
        f"会话 {chat_session.title or session_id} 共 {len(turns)} 轮，返回最近 {len(items)} 轮",
        items,
        lambda item: (
            f"- #{item['index']} [{item['status']}/{item['action']}] "
            f"{item['duration_ms']}ms，Token {item['tokens']}，"
            f"用户：{item['user_message'][:80] or '-'}"
            + (f"；错误：{item['error']}" if item["error"] else "")
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "session_id": session_id,
            "total": len(turns),
            "items": items,
            "returned": len(items),
            "has_more": len(turns) > len(items),
        },
        usable=True,
    )


@_ops_handler
async def handle_usage_timeseries(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats

    session = require_session()
    rng = usage_stats.parse_range(_str(args.get("start")), _str(args.get("end")))
    granularity = _str(args.get("granularity"), "day") or "day"
    items = await usage_stats.timeseries(
        session,
        rng,
        granularity,
        agent_id=_str(args.get("agent_id")),
        scenario_id=_str(args.get("scenario_id")),
        api_key_id=_str(args.get("api_key_id")),
    )
    total_tokens = sum(int(item["total_tokens"] or 0) for item in items)
    total_amount = sum(float(item["amount"] or 0) for item in items)
    total_requests = sum(int(item["requests"] or 0) for item in items)
    shown = items[-60:]
    lines = [
        f"用量趋势 {rng.start.isoformat()} ~ {rng.end.isoformat()}（{granularity}）",
        f"合计：Token {_tokens(total_tokens)}，请求 {_tokens(total_requests)}，"
        f"金额 {_money(total_amount)} CNY",
    ]
    for item in shown:
        lines.append(
            f"- {item['bucket']}：Token {_tokens(item['total_tokens'])}，"
            f"请求 {_tokens(item['requests'])}，金额 {_money(item['amount'])}"
        )
    if len(items) > len(shown):
        lines.append(f"- 仅展示最近 {len(shown)} 个时间桶，共 {len(items)} 个")
    return tool_ok(
        "\n".join(lines),
        {
            "granularity": granularity,
            "range": {"start": rng.start.isoformat(), "end": rng.end.isoformat()},
            "items": items,
            "totals": {
                "total_tokens": total_tokens,
                "requests": total_requests,
                "amount": round(total_amount, 2),
            },
        },
        usable=True,
    )


@_ops_handler
async def handle_usage_requests(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats

    session = require_session()
    request_id = _str(args.get("request_id"))
    if request_id:
        data = await usage_stats.get_request(session, request_id)
        request = data["request"]
        events = data["events"]
        lines = [
            f"请求 {request_id}：{request['status']}/{request['action']} "
            f"{request['duration_ms']}ms，Token {_tokens(request['total_tokens'])}，"
            f"金额 {_money(request['amount'])} {request['currency']}",
            f"Agent {request['agent_name'] or request['agent_id']} / "
            f"场景 {request['scenario_name'] or request['scenario_id'] or '-'} / "
            f"会话 {request['session_id']}",
        ]
        for event in events[:20]:
            lines.append(
                f"- {event['call_point']} {event['model_name']}："
                f"Token {_tokens(event['total_tokens'])}，{event['latency_ms']}ms，"
                f"{event['status']}"
                + (f" 错误:{event['error']}" if event["error"] else "")
            )
        if len(events) > 20:
            lines.append(f"- 其余 {len(events) - 20} 次调用未展示")
        return tool_ok(
            "\n".join(lines), {"request": request, "events": events}, usable=True
        )

    rng = usage_stats.parse_range(_str(args.get("start")), _str(args.get("end")))
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    items, total = await usage_stats.list_requests(
        session,
        rng,
        agent_id=_str(args.get("agent_id")),
        scenario_id=_str(args.get("scenario_id")),
        session_id=_str(args.get("session_id")),
        offset=offset,
        limit=limit,
        api_key_id=_str(args.get("api_key_id")),
        status=_str(args.get("status")),
    )
    lines = _list_lines(
        f"请求共 {total} 条（{rng.start.isoformat()} ~ {rng.end.isoformat()}，"
        f"返回 {len(items)} 条，offset={offset}）",
        items,
        lambda item: (
            f"- {item['started_at']} {item['status']}/{item['action']} "
            f"{item['duration_ms']}ms Token {_tokens(item['total_tokens'])} "
            f"金额 {_money(item['amount'])} @ {item['agent_name'] or item['agent_id']}"
            f"/{item['scenario_name'] or '-'}（request {item['request_id']}）"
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
async def handle_api_key_usage_status(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats

    raw_date = _str(args.get("date"))
    try:
        target = date.fromisoformat(raw_date) if raw_date else usage_stats.local_today()
    except ValueError as exc:
        raise OpsArgumentError("date 格式不正确，应为 YYYY-MM-DD") from exc
    items = await usage_stats.api_key_daily_status(require_session(), target)
    exceeded = [item for item in items if item["exceeded"]]
    ranked = sorted(items, key=lambda item: item["today_tokens"], reverse=True)
    lines = [
        f"API Key 用量（{target.isoformat()}）：共 {len(items)} 个，"
        f"超限 {len(exceeded)} 个",
    ]
    lines.extend(
        _list_lines(
            "Key 明细（按今日 Token 倒序）",
            ranked,
            lambda item: (
                f"- {item['name'] or item['api_key_id']}（{item['key_prefix']}…）："
                f"{'启用' if item['is_active'] else '停用'}，"
                f"Agent {_tokens(item['agent_today_tokens'])} / "
                f"{_tokens(item['agent_daily_token_limit']) if item['agent_daily_token_limit'] else '不限'}"
                f"，转发 {_tokens(item['relay_today_tokens'])} / "
                f"{_tokens(item['relay_daily_token_limit']) if item['relay_daily_token_limit'] else '不限'}"
                + ("（已超限）" if item["exceeded"] else "")
            ),
        )
    )
    return tool_ok(
        "\n".join(lines),
        {
            "date": target.isoformat(),
            "items": ranked,
            "total": len(items),
            "exceeded": len(exceeded),
        },
        usable=True,
    )


@_ops_handler
async def handle_model_price(args: dict[str, Any]) -> dict[str, Any]:
    from app.core import model_prices
    from app.models.llm import LlmProvider

    provider_key = _str(args.get("provider_key"))
    model_name = _str(args.get("model_name"))
    vendor = _str(args.get("vendor"))
    base_url = _str(args.get("base_url"))
    if provider_key:
        provider = (
            await require_session().execute(
                select(LlmProvider).where(LlmProvider.provider_key == provider_key)
            )
        ).scalar_one_or_none()
        if provider is None:
            raise OpsArgumentError(f"未找到模型供应商 {provider_key}")
        model_name = model_name or provider.model_name
        base_url = base_url or provider.base_url
    if not model_name:
        raise OpsArgumentError("必须提供 model_name 或 provider_key")
    resolved_vendor = vendor or model_prices.vendor_for_base_url(base_url)
    result = {
        "vendor": resolved_vendor,
        "model_name": model_name,
        "subscription": model_prices.is_subscription_base_url(base_url),
        "found": False,
    }
    hit = None
    if not result["subscription"]:
        hit = model_prices.lookup(resolved_vendor, model_name)
        result["found"] = hit is not None
        if hit:
            result.update(hit)
    if result["subscription"]:
        text = f"{resolved_vendor}/{model_name} 属于订阅制端点，不按 Token 单价计费"
    elif hit:
        text = (
            f"{resolved_vendor}/{model_name}：输入 {hit['input_price']} / "
            f"输出 {hit['output_price']}（每百万 Token，{hit.get('currency', 'CNY')}）"
        )
    else:
        text = f"未找到 {resolved_vendor}/{model_name} 的价格，可检查模型名或 vendor"
    return tool_ok(text, result, usable=True)


@_ops_handler
async def handle_knowledge_chunks(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.knowledge import KnowledgeService

    kb_id = _str(args.get("kb_id"))
    file_id = _str(args.get("file_id"))
    if not kb_id or not file_id:
        raise OpsArgumentError("kb_id 和 file_id 不能为空")
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 10), 1, 50)
    max_chars = _clamp(_int(args.get("max_chars"), 300), 50, 2000)
    result = await KnowledgeService(require_session()).list_chunks(
        kb_id, file_id, offset=offset, limit=limit
    )
    items = [
        {
            "chunk_index": item["chunk_index"],
            "content": item["content"][:max_chars],
            "truncated": len(item["content"]) > max_chars,
        }
        for item in result["items"]
    ]
    lines = _list_lines(
        f"知识库 {kb_id} 文件 {file_id} 共 {result['total']} 个切片，"
        f"返回 {len(items)} 个（offset={offset}）",
        items,
        lambda item: f"- #{item['chunk_index']}：{item['content'][:160]}",
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": result["total"],
            "offset": offset,
            "has_more": offset + len(items) < result["total"],
        },
        usable=True,
    )


@_ops_handler
async def handle_enduser_detail(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.end_users import EndUserService
    from app.services.sessions import SessionRepository
    from app.services.user_memory import (
        load_active_items,
        memory_info_items,
        render_items_text,
    )

    user_id = _str(args.get("end_user_id"))
    if not user_id:
        raise OpsArgumentError("end_user_id 不能为空")
    session = require_session()
    service = EndUserService(session)
    user = await service.get(user_id)
    items = await load_active_items(session, user.id)
    agents_map = await service.agents_for_users([user.id])
    repo = SessionRepository(session)
    rows, total_sessions = await repo.list(user_id=user.id, offset=0, limit=10)
    recent = [
        {
            "id": row.id,
            "title": row.title,
            "agent_id": row.agent_id,
            "scenario_id": row.scenario_id or "",
            "status": row.status,
            "last_message_at": _iso(row.last_message_at),
            "created_at": _iso(row.created_at),
        }
        for row in rows
    ]
    basic_items = memory_info_items(user.basic_info)
    profile_items = [
        {"id": item.id, "content": item.content, "category": item.category}
        for item in items
    ]
    profile_text = render_items_text(items) or (user.profile or "")
    lines = [
        f"终端用户 {user.id}：会话 {total_sessions} 个，"
        f"Agent {', '.join(agents_map.get(user.id, {}).get('agent_names', [])) or '-'}",
    ]
    if basic_items:
        lines.append(
            "基础信息："
            + "；".join(f"{item['key']}={item['value']}" for item in basic_items[:10])
        )
    else:
        lines.append("基础信息：-")
    lines.append(f"画像：{profile_text[:500] or '-'}")
    for item in recent:
        lines.append(
            f"- 会话 {item['title'] or item['id']}：{item['last_message_at'] or '-'}"
        )
    return tool_ok(
        "\n".join(lines),
        {
            "id": user.id,
            "basic_info": user.basic_info or {},
            "basic_items": basic_items,
            "profile_text": profile_text,
            "profile_items": profile_items,
            "session_count": total_sessions,
            "agent_ids": agents_map.get(user.id, {}).get("agent_ids", []),
            "agent_names": agents_map.get(user.id, {}).get("agent_names", []),
            "recent_sessions": recent,
            "created_at": _iso(user.created_at),
            "updated_at": _iso(user.updated_at),
        },
        usable=True,
    )


@_ops_handler
async def handle_agent_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agents import AgentService

    session = require_session()
    service = AgentService(session)
    agents = await service.list(
        keyword=_str(args.get("keyword")),
        active_only=_bool(args.get("active_only"), False),
    )
    counts = await service.scenario_counts()
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    items = [
        {
            "id": agent.id,
            "name": agent.name,
            "description": agent.description,
            "model": agent.model,
            "temperature": agent.temperature,
            "is_active": agent.is_active,
            "scenario_count": counts.get(agent.id, 0),
            "created_at": _iso(agent.created_at),
        }
        for agent in agents[:limit]
    ]
    lines = _list_lines(
        f"Agent 共 {len(agents)} 个，返回 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name']}（{item['id']}）："
            f"{'启用' if item['is_active'] else '停用'}，场景 {item['scenario_count']}，"
            f"模型 {item['model'] or '未指定'}"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {"items": items, "total": len(agents), "has_more": len(agents) > len(items)},
        usable=True,
    )


@_ops_handler
async def handle_scenario_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.apps import ScenarioAppService
    from app.services.scenarios import ScenarioService
    from app.services.tool_bindings import ScenarioToolService

    session = require_session()
    scenarios = await ScenarioService(session).list(
        agent_id=_str(args.get("agent_id")), keyword=_str(args.get("keyword"))
    )
    tool_service = ScenarioToolService(session)
    app_service = ScenarioAppService(session)
    agent_names = {
        row[0]: row[1]
        for row in (
            await session.execute(
                select(Agent.id, Agent.name).where(
                    Agent.id.in_({scenario.agent_id for scenario in scenarios})
                )
            )
        ).all()
    }
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    items = []
    for scenario in scenarios[:limit]:
        rows = await tool_service.list_rows(scenario.id)
        tool_count = len([row for row in rows if not row.slot])
        plugin_count = len([row for row in rows if row.slot])
        skills_bindings = await app_service.list_bindings(scenario.id)
        items.append(
            {
                "id": scenario.id,
                "name": scenario.name,
                "agent_id": scenario.agent_id,
                "agent_name": agent_names.get(scenario.agent_id, ""),
                "description": scenario.description,
                "is_active": scenario.is_active,
                "tool_count": tool_count,
                "plugin_count": plugin_count,
                "app_count": len(skills_bindings),
                "created_at": _iso(scenario.created_at),
            }
        )
    lines = _list_lines(
        f"场景共 {len(scenarios)} 个，返回 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name']}（{item['id']}）@ {item['agent_name'] or item['agent_id']}："
            f"工具 {item['tool_count']}，插件 {item['plugin_count']}，"
            f"应用 {item['app_count']}，{'启用' if item['is_active'] else '停用'}"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": len(scenarios),
            "has_more": len(scenarios) > len(items),
        },
        usable=True,
    )


@_ops_handler
async def handle_scenario_detail(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp.registry import MCP_TOOLS
    from app.services.apps import ScenarioAppService
    from app.services.llm_config import LlmConfigService
    from app.services.scenarios import ScenarioService
    from app.services.tool_bindings import ScenarioToolService

    scenario_id = _str(args.get("scenario_id"))
    if not scenario_id:
        raise OpsArgumentError("scenario_id 不能为空")
    session = require_session()
    scenario = await ScenarioService(session).get(scenario_id)
    agent = await session.get(Agent, scenario.agent_id)
    tool_rows = await ScenarioToolService(session).list_rows(scenario_id)
    skills_bindings = await ScenarioAppService(session).list_bindings(scenario_id)
    llm_bindings = await LlmConfigService(session).list_bindings(scenario_id=scenario_id)

    tools = []
    for row in tool_rows:
        definition = MCP_TOOLS.get_definition(row.tool_id)
        tools.append(
            {
                "binding_id": row.id,
                "tool_id": row.tool_id,
                "title": definition.title if definition else row.tool_id,
                "slot": row.slot,
                "stage": row.stage,
                "sort": row.sort,
                "is_enabled": row.is_enabled,
                "read_only": bool(definition.read_only) if definition else False,
            }
        )
    data = {
        "id": scenario.id,
        "name": scenario.name,
        "agent_id": scenario.agent_id,
        "agent_name": agent.name if agent else "",
        "description": scenario.description,
        "system_prompt": scenario.system_prompt,
        "welcome_message": scenario.welcome_message,
        "is_active": scenario.is_active,
        "extra": scenario.extra or {},
        "tools": tools,
        "apps": [
            {
                "binding_id": binding.id,
                "app_id": app.id,
                "name": app.name,
                "sort": binding.sort,
                "is_enabled": binding.is_enabled,
            }
            for binding, app in skills_bindings
        ],
        "llm_bindings": llm_bindings,
    }
    lines = [
        f"场景 {scenario.name}（{scenario.id}）@ {agent.name if agent else scenario.agent_id}",
        f"状态：{'启用' if scenario.is_active else '停用'}；工具 {len(tools)}，应用 {len(skills_bindings)}，"
        f"模型路由 {len(llm_bindings)}",
    ]
    for item in tools[:TEXT_ROW_LIMIT]:
        slot = f" [{item['slot']}]" if item["slot"] else ""
        lines.append(f"- 工具 {item['tool_id']}{slot}：{item['title']}")
    if len(tools) > TEXT_ROW_LIMIT:
        lines.append(f"- 其余 {len(tools) - TEXT_ROW_LIMIT} 个工具未展示")
    for binding, app in skills_bindings[:TEXT_ROW_LIMIT]:
        lines.append(
            f"- 应用 {app.name}（{app.id}）"
            f"{'启用' if binding.is_enabled else '停用'}"
        )
    if len(skills_bindings) > TEXT_ROW_LIMIT:
        lines.append(f"- 其余 {len(skills_bindings) - TEXT_ROW_LIMIT} 个应用未展示")
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_session_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.sessions import SessionRepository

    session = require_session()
    repo = SessionRepository(session)
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    window = _resolve_window(args, default_period="all")
    rows, total = await repo.list(
        agent_id=_str(args.get("agent_id")),
        scenario_id=_str(args.get("scenario_id")),
        user_id=_str(args.get("end_user_id")),
        offset=offset,
        limit=limit,
        created_after=window.lower,
        created_before=window.upper,
    )
    agent_names = {
        row[0]: row[1]
        for row in (
            await session.execute(
                select(Agent.id, Agent.name).where(
                    Agent.id.in_({row.agent_id for row in rows})
                )
            )
        ).all()
    }
    scenario_ids = {row.scenario_id for row in rows if row.scenario_id}
    scenario_names = {
        row[0]: row[1]
        for row in (
            await session.execute(
                select(AgentScenario.id, AgentScenario.name).where(
                    AgentScenario.id.in_(scenario_ids)
                )
            )
        ).all()
    } if scenario_ids else {}
    running = await repo.list_running_run_ids([row.id for row in rows])
    items = []
    for row in rows:
        items.append(
            {
                "id": row.id,
                "title": row.title,
                "agent_id": row.agent_id,
                "agent_name": agent_names.get(row.agent_id, ""),
                "scenario_id": row.scenario_id or "",
                "scenario_name": scenario_names.get(row.scenario_id or "", ""),
                "user_id": row.user_id or "",
                "external_user_id": row.external_user_id,
                "status": row.status,
                "message_count": await repo.message_count(row.id),
                "running_run_id": running.get(row.id) or "",
                "last_message_at": _iso(row.last_message_at),
                "created_at": _iso(row.created_at),
            }
        )
    scope_text = "" if window.start is None else f"（{window.label}）"
    lines = _list_lines(
        f"会话共 {total} 个{scope_text}，当前返回 {len(items)} 个（offset={offset}）",
        items,
        lambda item: (
            f"- {item['title'] or '(无标题)'}（{item['id']}）：{item['agent_name']} / "
            f"{item['scenario_name'] or '-'}，消息 {item['message_count']}，"
            f"创建 {item['created_at'] or '-'}，最近 {item['last_message_at'] or '-'}"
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
async def handle_session_detail(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import usage_stats
    from app.services.sessions import SessionRepository

    session_id = _str(args.get("session_id"))
    if not session_id:
        raise OpsArgumentError("session_id 不能为空")
    max_chars = _clamp(_int(args.get("max_message_chars"), 500), 80, 4000)
    max_messages = _clamp(_int(args.get("max_messages"), 50), 1, 500)
    session = require_session()
    repo = SessionRepository(session)
    chat_session = await repo.get(session_id)
    messages = await repo.list_messages(session_id, limit=max_messages)
    message_total = await repo.message_count(session_id)
    runs = await repo.list_runs(session_id)
    usage_items = await usage_stats.session_usage(session, session_id)
    usage_map = {item["message_id"]: item for item in usage_items}
    message_items = []
    for message in messages:
        content = message.content or ""
        message_items.append(
            {
                "id": message.id,
                "role": message.role,
                "content": content[:max_chars],
                "truncated": len(content) > max_chars,
                "tool_name": message.tool_name,
                "usage": usage_map.get(message.id),
                "created_at": _iso(message.created_at),
            }
        )
    data = {
        "session": {
            "id": chat_session.id,
            "title": chat_session.title,
            "agent_id": chat_session.agent_id,
            "scenario_id": chat_session.scenario_id or "",
            "user_id": chat_session.user_id or "",
            "external_user_id": chat_session.external_user_id,
            "status": chat_session.status,
            "created_at": _iso(chat_session.created_at),
            "last_message_at": _iso(chat_session.last_message_at),
        },
        "messages": message_items,
        "message_total": message_total,
        "messages_truncated": message_total > len(message_items),
        "runs": [
            {
                "id": run.id,
                "public_id": run.public_id,
                "pipeline": run.pipeline,
                "action": run.action,
                "status": run.status,
                "error": run.error,
                "duration_ms": run.duration_ms,
                "trace_id": run.trace_id,
                "created_at": _iso(run.created_at),
            }
            for run in runs
        ],
    }
    lines = [
        f"会话 {chat_session.title or chat_session.id}（{chat_session.id}）",
        f"状态 {chat_session.status}，消息 {message_total}（返回 {len(messages)}），运行 {len(runs)}",
    ]
    if message_total > len(messages):
        lines.append(
            f"- 仅返回前 {len(messages)} 条消息；可用 max_messages 调大，"
            "或缩窄排查范围"
        )
    for run in runs[:5]:
        lines.append(
            f"- 运行 {run.public_id}：{run.pipeline}/{run.action} {run.status} "
            f"{run.duration_ms}ms" + (f" 错误：{run.error}" if run.error else "")
        )
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_enduser_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.end_users import EndUserService

    session = require_session()
    service = EndUserService(session)
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    window = _resolve_window(args, default_period="all")
    users, total = await service.list(
        keyword=_str(args.get("keyword")),
        offset=offset,
        limit=limit,
        created_after=window.lower,
        created_before=window.upper,
    )
    user_ids = [user.id for user in users]
    counts = await service.session_counts(user_ids)
    agents_map = await service.agents_for_users(user_ids)
    items = [
        {
            "id": user.id,
            "basic_info": user.basic_info or {},
            "profile": user.profile,
            "session_count": counts.get(user.id, 0),
            "agent_ids": agents_map.get(user.id, {}).get("agent_ids", []),
            "agent_names": agents_map.get(user.id, {}).get("agent_names", []),
            "created_at": _iso(user.created_at),
        }
        for user in users
    ]
    scope_text = "" if window.start is None else f"（{window.label}）"
    lines = _list_lines(
        f"终端用户共 {total} 个{scope_text}，当前返回 {len(items)} 个（offset={offset}）",
        items,
        lambda item: (
            f"- {item['id']}：创建 {item['created_at'] or '-'}，"
            f"会话 {item['session_count']}，"
            f"Agent {', '.join(item['agent_names']) or '-'}"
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
async def handle_knowledge_base_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.knowledge import KnowledgeService

    bases = await KnowledgeService(require_session()).list_bases(
        keyword=_str(args.get("keyword"))
    )
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    items = [
        {
            "id": base.id,
            "name": base.name,
            "description": base.description,
            "tool_id": base.tool_id,
            "file_count": base.file_count,
            "chunk_count": base.chunk_count,
            "top_k": base.top_k,
            "semantic_ratio": base.semantic_ratio,
            "embedding_model_name": base.embedding_model_name,
            "rerank_model_name": base.rerank_model_name,
            "llm_model_name": base.llm_model_name,
            "chunk_llm_model_name": base.chunk_llm_model_name,
            "reindex_status": base.reindex_status,
            "reindex_error": base.reindex_error,
            "is_active": base.is_active,
            "created_at": _iso(base.created_at),
        }
        for base in bases[:limit]
    ]
    lines = _list_lines(
        f"知识库共 {len(bases)} 个，返回 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name']}（{item['id']}）："
            f"{'启用' if item['is_active'] else '停用'}，文件 {item['file_count']}，"
            f"切片 {item['chunk_count']}，工具 {item['tool_id']}"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": len(bases),
            "has_more": len(bases) > len(items),
        },
        usable=True,
    )


@_ops_handler
async def handle_knowledge_file_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.knowledge import KnowledgeService

    kb_id = _str(args.get("kb_id"))
    if not kb_id:
        raise OpsArgumentError("kb_id 不能为空")
    files = await KnowledgeService(require_session()).list_files(kb_id)
    status_filter = _str(args.get("status"))
    if status_filter:
        files = [row for row in files if row.status == status_filter]
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    page = files[offset : offset + limit]
    items = [
        {
            "id": row.id,
            "file_name": row.file_name,
            "ext": row.ext,
            "size_bytes": row.size_bytes,
            "status": row.status,
            "stage": row.stage,
            "chunk_count": row.chunk_count,
            "total_chunks": row.total_chunks,
            "done_chunks": row.done_chunks,
            "progress": (
                round(row.done_chunks / row.total_chunks * 100, 1)
                if row.total_chunks
                else (100.0 if row.status == "ready" else 0.0)
            ),
            "error_message": row.error_message,
            "plan_error": row.plan_error,
            "smart_chunk": row.smart_chunk,
            "created_at": _iso(row.created_at),
        }
        for row in page
    ]
    lines = _list_lines(
        f"知识库 {kb_id} 文件共 {len(files)} 个，当前返回 {len(items)} 个（offset={offset}）",
        items,
        lambda item: (
            f"- {item['file_name']}：{item['status']}/{item['stage']}，"
            f"进度 {item['progress']}%，切片 {item['chunk_count']}，"
            f"创建 {item['created_at'] or '-'}"
            + (f"，错误：{item['error_message']}" if item["error_message"] else "")
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": len(files),
            "returned": len(items),
            "offset": offset,
            "has_more": offset + len(items) < len(files),
        },
        usable=True,
    )


@_ops_handler
async def handle_knowledge_search(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.knowledge import KnowledgeService

    kb_id = _str(args.get("kb_id"))
    query = _str(args.get("query"))
    if not kb_id or not query:
        raise OpsArgumentError("kb_id 和 query 不能为空")
    top_k = _int(args.get("top_k"), 0)
    result = await KnowledgeService(require_session()).preview_search(
        kb_id,
        query,
        top_k=top_k or None,
        semantic_ratio=_float(args.get("semantic_ratio")),
    )
    lines = [
        f"知识库 {kb_id} 检索「{query}」：命中 {result['count']} 条，"
        f"top_k={result['top_k']}，语义权重 {result['semantic_ratio']}，耗时 {result['took_ms']}ms"
    ]
    if result.get("answer"):
        lines.append(f"总结：{result['answer']}")
    for item in result["items"][:5]:
        content = str(item.get("content") or "").replace("\n", " ")
        lines.append(f"- {content[:160]}")
    return tool_ok("\n".join(lines), result, usable=True)


@_ops_handler
async def handle_skill_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.skills import SkillService

    skills = await SkillService(require_session()).list(keyword=_str(args.get("keyword")))
    max_chars = _clamp(_int(args.get("max_content_chars"), 300), 80, 2000)
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    shown_skills = skills[:limit]
    items = [
        {
            "id": skill.id,
            "name": skill.name,
            "description": skill.description,
            "content_preview": (skill.content or "")[:max_chars],
            "content_truncated": len(skill.content or "") > max_chars,
            "is_active": skill.is_active,
            "created_at": _iso(skill.created_at),
        }
        for skill in shown_skills
    ]
    lines = _list_lines(
        f"技能共 {len(skills)} 个，返回 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name']}（{item['id']}）："
            f"{'启用' if item['is_active'] else '停用'}，"
            f"{item['description'] or '无描述'}"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": len(skills),
            "has_more": len(skills) > len(items),
        },
        usable=True,
    )


@_ops_handler
async def handle_model_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.llm_config import LlmConfigService

    session = require_session()
    service = LlmConfigService(session)
    providers = await service.list_providers()
    bindings = await service.list_bindings(
        call_point=_str(args.get("call_point")),
        scenario_id=_str(args.get("scenario_id")) or None,
    )
    provider_items = [
        {
            "id": item["id"],
            "provider_key": item["provider_key"],
            "display_name": item["display_name"],
            "model_name": item["model_name"],
            "model_type": item["model_type"],
            "model_task": item["model_task"],
            "base_url": item["base_url"],
            "is_active": item["is_active"],
            "relay_enabled": item["relay_enabled"],
            "verified": item["verified"],
            "last_error": item["last_error"],
        }
        for item in providers
    ]
    lines = [
        f"模型供应商 {len(provider_items)} 个，调用点绑定 {len(bindings)} 条",
        "供应商：" + "；".join(
            f"{item['provider_key']}/{item['model_name']}"
            f"({'启用' if item['is_active'] else '停用'})"
            for item in provider_items
        ),
    ]
    for binding in bindings:
        scope = binding["scenario_id"] or "全局"
        lines.append(
            f"- {binding['call_point']} @ {scope} -> "
            f"{binding['provider_key']}/{binding['model_name']}"
            f"（{'启用' if binding['is_active'] else '停用'}）"
        )
    return tool_ok(
        "\n".join(lines),
        {"providers": provider_items, "bindings": bindings},
        usable=True,
    )


@_ops_handler
async def handle_prompt_optimize(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import prompt_optimizer
    from app.services.agents import AgentService
    from app.services.scenarios import ScenarioService

    target = _str(args.get("target"), "scenario") or "scenario"
    session = require_session()
    if target == "agent":
        agent_id = _str(args.get("agent_id"))
        if not agent_id:
            raise OpsArgumentError("target=agent 时必须提供 agent_id")
        agent = await AgentService(session).get(agent_id)
        suggested = await prompt_optimizer.optimize_agent_prompt(
            name=agent.name,
            description=agent.description,
            system_prompt=_str(args.get("system_prompt")) or agent.system_prompt,
        )
        original = agent.system_prompt
        label = agent.name
        result_id = agent.id
    elif target == "scenario":
        scenario_id = _str(args.get("scenario_id"))
        if not scenario_id:
            raise OpsArgumentError("target=scenario 时必须提供 scenario_id")
        scenario = await ScenarioService(session).get(scenario_id)
        agent = await AgentService(session).get(scenario.agent_id)
        suggested = await prompt_optimizer.optimize_scenario_prompt(
            agent_name=agent.name,
            agent_description=agent.description,
            name=scenario.name,
            description=scenario.description,
            system_prompt=_str(args.get("system_prompt")) or scenario.system_prompt,
        )
        original = scenario.system_prompt
        label = scenario.name
        result_id = scenario.id
    else:
        raise OpsArgumentError("target 只能是 agent 或 scenario")
    return tool_ok(
        f"{target}「{label}」的提示词建议：\n\n{suggested}\n\n"
        "（未自动保存；确认后可调用对应的 upsert 工具写入）",
        {
            "target": target,
            "id": result_id,
            "original": original,
            "suggested": suggested,
        },
        usable=True,
    )


@_ops_handler
async def handle_api_key_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.api_keys import ApiKeyService

    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    rows, total = await ApiKeyService(require_session()).list(
        keyword=_str(args.get("keyword")), offset=offset, limit=limit
    )
    items = [
        {
            "id": row.id,
            "name": row.name,
            "key_prefix": row.key_prefix,
            "is_active": row.is_active,
            "revoked_at": _iso(row.revoked_at),
            "allowed_operations": row.allowed_operations or [],
            "allowed_agent_ids": row.allowed_agent_ids or [],
            "allowed_scenario_ids": row.allowed_scenario_ids or [],
            "allowed_provider_keys": row.allowed_provider_keys or [],
            "allowed_mcp_tool_ids": row.allowed_mcp_tool_ids or [],
            "allowed_skill_ids": row.allowed_skill_ids or [],
            "allowed_knowledge_base_ids": row.allowed_knowledge_base_ids or [],
            "can_control_reasoning": row.can_control_reasoning,
            "workstation_enabled": row.workstation_enabled,
            "agent_daily_token_limit": row.agent_daily_token_limit,
            "relay_daily_token_limit": row.relay_daily_token_limit,
            "last_used_at": _iso(row.last_used_at),
            "created_at": _iso(row.created_at),
        }
        for row in rows
    ]
    lines = _list_lines(
        f"API Key 共 {total} 个，当前返回 {len(items)} 个（offset={offset}）",
        items,
        lambda item: (
            f"- {item['name'] or item['id']}（{item['key_prefix']}…）："
            f"{'启用' if item['is_active'] else '停用'}，"
            f"Agent 日限额 {item['agent_daily_token_limit'] or '不限'}，转发日限额 {item['relay_daily_token_limit'] or '不限'}"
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
async def handle_trace_score_summary(args: dict[str, Any]) -> dict[str, Any]:
    from app.core.timeutils import local_day_bounds
    from app.services.usage_stats import parse_range

    session = require_session()
    rng = parse_range(_str(args.get("start")), _str(args.get("end")))
    lower, upper = local_day_bounds(rng.start, rng.end, rng.tz)
    filters: list[Any] = [TraceScore.created_at >= lower, TraceScore.created_at < upper]
    agent_id = _str(args.get("agent_id"))
    scenario_id = _str(args.get("scenario_id"))
    if agent_id:
        filters.append(TraceScore.agent_id == agent_id)
    if scenario_id:
        filters.append(TraceScore.scenario_id == scenario_id)

    total = int(
        (
            await session.execute(
                select(func.count()).select_from(TraceScore).where(*filters)
            )
        ).scalar_one()
    )
    avg_score = float(
        (
            await session.execute(
                select(func.avg(TraceScore.score)).where(*filters)
            )
        ).scalar_one()
        or 0.0
    )
    status_rows = (
        await session.execute(
            select(TraceScore.status, func.count())
            .where(*filters)
            .group_by(TraceScore.status)
        )
    ).all()
    reason_rows = (
        await session.execute(
            select(TraceScore.entry_summary, func.count())
            .where(*filters, TraceScore.entry_summary != "")
            .group_by(TraceScore.entry_summary)
            .order_by(func.count().desc())
            .limit(5)
        )
    ).all()
    worst_rows = (
        await session.execute(
            select(TraceScore)
            .where(*filters)
            .order_by(TraceScore.score.asc(), TraceScore.created_at.desc())
            .limit(5)
        )
    ).scalars().all()
    data = {
        "range": {"start": rng.start.isoformat(), "end": rng.end.isoformat()},
        "total": total,
        "avg_score": round(avg_score, 2),
        "by_status": {str(row[0]): int(row[1]) for row in status_rows},
        "top_entry_reasons": [
            {"reason": str(row[0]), "count": int(row[1])} for row in reason_rows
        ],
        "worst": [
            {
                "id": row.id,
                "score": row.score,
                "status": row.status,
                "agent_id": row.agent_id,
                "scenario_id": row.scenario_id,
                "session_id": row.session_id,
                "entry_summary": row.entry_summary,
                "trace_id": row.trace_id,
                "created_at": _iso(row.created_at),
            }
            for row in worst_rows
        ],
    }
    lines = [
        f"Trace 评分（{data['range']['start']} ~ {data['range']['end']}）："
        f"共 {total} 条，平均 {data['avg_score']} 分",
        "状态分布：" + "；".join(f"{key} {value}" for key, value in data["by_status"].items()),
    ]
    for item in data["top_entry_reasons"]:
        lines.append(f"- 进入原因 {item['reason']} × {item['count']}")
    for item in data["worst"]:
        lines.append(
            f"- 低分 #{item['id']} {item['score']} 分 {item['status']}"
            + (f"：{item['entry_summary']}" if item["entry_summary"] else "")
        )
    return tool_ok("\n".join(lines), data, usable=True)


@_ops_handler
async def handle_trace_detail(args: dict[str, Any]) -> dict[str, Any]:
    from app.core import langfuse

    trace_id = _str(args.get("trace_id"))
    if not trace_id:
        raise OpsArgumentError("trace_id 不能为空")
    if not langfuse.is_configured():
        raise OpsArgumentError("未配置 Langfuse：请设置 OH_LANGFUSE_ENABLED 与密钥")
    client = langfuse.get_client()
    if client is None:
        raise OpsArgumentError("Langfuse 客户端不可用")
    try:
        data = await client.read_trace(trace_id)
    except langfuse.LangfuseNotFound as exc:
        raise OpsArgumentError("Langfuse 中找不到该 trace") from exc
    except langfuse.LangfuseError as exc:
        raise OpsArgumentError(str(exc)) from exc
    max_chars = _clamp(_int(args.get("max_chars"), 300), 80, 2000)
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    observations = data.get("observations") or []
    items = []
    for item in observations[:limit]:
        usage = item.get("usage") or {}
        items.append(
            {
                "id": item.get("id", ""),
                "name": item.get("name", ""),
                "type": item.get("type", ""),
                "parent_id": item.get("parent_id", ""),
                "latency_ms": int(item.get("latency_ms") or 0),
                "level": item.get("level", "DEFAULT"),
                "model": item.get("model", ""),
                "tokens": int(sum(int(value or 0) for value in usage.values())),
                "cost": float(item.get("cost") or 0),
                "status_message": item.get("status_message", ""),
                "input": str(item.get("input") or "")[:max_chars],
                "output": str(item.get("output") or "")[:max_chars],
            }
        )
    total_tokens = sum(item["tokens"] for item in items)
    total_cost = sum(item["cost"] for item in items)
    problems = [
        item
        for item in items
        if item["level"] in {"ERROR", "WARNING"} or item["status_message"]
    ]
    slowest = sorted(items, key=lambda item: item["latency_ms"], reverse=True)[:5]
    lines = [
        f"Trace {trace_id}：{data.get('name') or ''}，"
        f"{data.get('latency_ms') or 0}ms，观察 {len(observations)} 个，"
        f"Token {_tokens(total_tokens)}，费用 {_money(total_cost)}",
        f"会话 {data.get('session_id') or '-'} / 用户 {data.get('user_id') or '-'}",
    ]
    for item in problems[:10]:
        lines.append(
            f"- 异常 {item['name']}（{item['level']}）"
            f"{item['latency_ms']}ms"
            + (f"：{item['status_message']}" if item["status_message"] else "")
        )
    for item in slowest:
        lines.append(
            f"- 耗时 {item['name']}：{item['latency_ms']}ms，"
            f"Token {_tokens(item['tokens'])}"
            + (f"，模型 {item['model']}" if item["model"] else "")
        )
    if len(observations) > len(items):
        lines.append(f"- 仅返回前 {len(items)} 个观察，共 {len(observations)} 个")
    return tool_ok(
        "\n".join(lines),
        {
            "trace_id": trace_id,
            "name": data.get("name", ""),
            "session_id": data.get("session_id", ""),
            "user_id": data.get("user_id", ""),
            "latency_ms": data.get("latency_ms") or 0,
            "total_cost": round(total_cost, 4),
            "total_tokens": total_tokens,
            "total_observations": len(observations),
            "problems": problems[:10],
            "slowest": slowest,
            "observations": items,
        },
        usable=True,
    )


@_ops_handler
async def handle_tool_catalog(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp.registry import MCP_TOOLS
    from app.mcp.result_modes import effective_result_mode
    from app.services.tool_bindings import ScenarioToolService
    from app.services.tool_configs import McpToolConfigService
    from app.services.tool_tags import ToolTagService

    session = require_session()
    tags_map = await ToolTagService(session).list_map()
    configured = await McpToolConfigService(session).configured_ids(
        [tool.id for tool in MCP_TOOLS.tools]
    )
    bound: set[str] = set()
    scenario_id = _str(args.get("scenario_id"))
    if scenario_id:
        bound = set(await ScenarioToolService(session).list_bound_tool_ids(scenario_id))
    tag = _str(args.get("tag")).casefold()
    keyword = _str(args.get("keyword")).casefold()
    origin = _str(args.get("origin"))
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    items = []
    for tool in MCP_TOOLS.tools:
        tags = tags_map.get(tool.id, [])
        if tag and tag not in {item.casefold() for item in tags}:
            continue
        if keyword and keyword not in tool.id.casefold() and keyword not in tool.title.casefold():
            continue
        if origin and tool.origin != origin:
            continue
        items.append(
            {
                "id": tool.id,
                "title": tool.title,
                "remark": tool.remark,
                "tags": tags,
                "read_only": bool(tool.read_only),
                "plugin_type": tool.plugin_type,
                "capability_type": tool.capability_type,
                "origin": tool.origin,
                "origin_name": tool.origin_name,
                "result_mode": effective_result_mode(tool.id, tool.result_mode),
                "configured": tool.id in configured,
                "bound": tool.id in bound if scenario_id else None,
            }
        )
    total = len(items)
    items = items[:limit]
    lines = _list_lines(
        f"MCP 工具共 {total} 个，返回 {len(items)} 个",
        items,
        _catalog_line,
    )
    if total > len(items):
        lines.append(
            f"- 其余 {total - len(items)} 条未展示；"
            "可调大 limit（最大 200），或用 tag/keyword/origin 收窄。"
        )
    return tool_ok(
        "\n".join(lines),
        {"items": items, "total": total, "has_more": total > len(items)},
        usable=True,
    )


@_ops_handler
async def handle_mcp_server_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.mcp_servers import McpServerService

    session = require_session()
    service = McpServerService(session)
    servers = await service.list_servers()
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    items = []
    for server in servers[:limit]:
        tools = await service.list_tools(server.id)
        items.append(
            {
                "id": server.id,
                "name": server.name,
                "display_name": server.display_name,
                "tool_slug": server.tool_slug,
                "description": server.description,
                "base_url": mask_url_secrets(server.base_url),
                "transport": server.transport or "streamable_http",
                "is_active": server.is_active,
                "tool_count": server.tool_count,
                "enabled_count": len([row for row in tools if row.enabled]),
                "last_sync_at": _iso(server.last_sync_at),
                "last_error": server.last_error,
            }
        )
    lines = _list_lines(
        f"外部 MCP 服务共 {len(servers)} 个，返回 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name']}（{item['id']}）："
            f"{'启用' if item['is_active'] else '停用'}，"
            f"工具 {item['enabled_count']}/{item['tool_count']} 启用，"
            f"最近同步 {item['last_sync_at'] or '-'}"
            + (f"，错误：{item['last_error']}" if item["last_error"] else "")
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": len(servers),
            "has_more": len(servers) > len(items),
        },
        usable=True,
    )


# ----------------------------------------------------------------- write tools


@_ops_handler
async def handle_mcp_server_tool_toggle(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp import ext_tools
    from app.services.mcp_servers import McpServerService

    session = require_session()
    server_id = _str(args.get("server_id"))
    tool_row_id = _int(args.get("tool_row_id"), 0)
    tool_id = _str(args.get("tool_id"))
    enabled = args.get("enabled")
    parallel_safe = args.get("parallel_safe")
    if not server_id:
        raise OpsArgumentError("server_id 不能为空")
    if not tool_row_id and not tool_id:
        raise OpsArgumentError("必须提供 tool_row_id 或 tool_id")
    if enabled is None and parallel_safe is None:
        raise OpsArgumentError("enabled 和 parallel_safe 至少提供一个")
    service = McpServerService(session)
    if not tool_row_id:
        rows = await service.list_tools(server_id)
        matched = next((row for row in rows if row.tool_id == tool_id), None)
        if matched is None:
            raise OpsArgumentError(f"外部 MCP 服务 {server_id} 下没有工具 {tool_id}")
        tool_row_id = matched.id
    row = await service.set_tool_flags(
        server_id,
        tool_row_id,
        enabled=None if enabled is None else _bool(enabled),
        parallel_safe=None if parallel_safe is None else _bool(parallel_safe),
    )
    await session.commit()
    await ext_tools.refresh()
    result = {
        "id": row.id,
        "server_id": row.server_id,
        "tool_id": row.tool_id,
        "enabled": row.enabled,
        "parallel_safe": row.parallel_safe,
    }
    return tool_ok(
        f"外部工具 {row.tool_id} 已更新："
        f"{'启用' if row.enabled else '停用'}"
        f"{'，并发安全' if row.parallel_safe else ''}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_knowledge_base_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.knowledge import KnowledgeService

    session = require_session()
    service = KnowledgeService(session)
    kb_id = _str(args.get("kb_id"))
    if kb_id:
        fields = (
            "name",
            "description",
            "top_k",
            "semantic_ratio",
            "rerank_provider_key",
            "llm_provider_key",
            "chunk_llm_provider_key",
            "is_active",
        )
        data = {key: args[key] for key in fields if key in args and args[key] is not None}
        base = await service.update_base(kb_id, data)
        action = "更新"
    else:
        name = _str(args.get("name"))
        if not name:
            raise OpsArgumentError("新建知识库必须提供 name")
        base = await service.create_base(
            {
                "name": name,
                "description": _str(args.get("description")),
                "is_active": _bool(args.get("is_active"), True),
            }
        )
        if args.get("top_k") is not None or args.get("semantic_ratio") is not None:
            base = await service.update_base(
                base.id,
                {
                    key: args[key]
                    for key in ("top_k", "semantic_ratio")
                    if args.get(key) is not None
                },
            )
        action = "创建"
    await session.commit()
    result = {
        "id": base.id,
        "name": base.name,
        "description": base.description,
        "tool_id": base.tool_id,
        "index_uid": base.index_uid,
        "top_k": base.top_k,
        "semantic_ratio": base.semantic_ratio,
        "is_active": base.is_active,
        "file_count": base.file_count,
        "chunk_count": base.chunk_count,
    }
    return tool_ok(
        f"知识库已{action}：{base.name}（{base.id}），工具 {base.tool_id}，"
        f"top_k={base.top_k}，语义权重 {base.semantic_ratio}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_tool_tag_rename(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.tool_tags import ToolTagService

    old_tag = _str(args.get("old_tag"))
    new_tag = _str(args.get("new_tag"))
    if not old_tag or not new_tag:
        raise OpsArgumentError("old_tag 和 new_tag 不能为空")
    session = require_session()
    affected = await ToolTagService(session).rename_tag(old_tag, new_tag)
    await session.commit()
    return tool_ok(
        f"标签 {old_tag} 已重命名为 {new_tag}，影响 {len(affected)} 个工具",
        {"old_tag": old_tag, "new_tag": new_tag, "affected_tools": affected},
        usable=True,
    )


@_ops_handler
async def handle_agent_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agents import AgentService

    session = require_session()
    service = AgentService(session)
    agent_id = _str(args.get("agent_id"))
    fields = ("name", "description", "system_prompt", "model", "temperature", "is_active", "extra")
    data = {key: args[key] for key in fields if key in args and args[key] is not None}
    if agent_id:
        agent = await service.update(agent_id, data)
        action = "更新"
    else:
        if not _str(data.get("name")):
            raise OpsArgumentError("新建 Agent 必须提供 name")
        agent = await service.create(data)
        action = "创建"
    await session.commit()
    result = {
        "id": agent.id,
        "name": agent.name,
        "description": agent.description,
        "model": agent.model,
        "temperature": agent.temperature,
        "is_active": agent.is_active,
    }
    text = (
        f"Agent 已{action}：{agent.name}（{agent.id}），模型 {agent.model or '未指定'}，"
        f"{'启用' if agent.is_active else '停用'}"
    )
    return tool_ok(text, result, usable=True)


@_ops_handler
async def handle_scenario_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp.models import PIPELINE_PLUGIN_SLOT_ORDER
    from app.services.scenarios import ScenarioService
    from app.services.tool_bindings import ScenarioToolService

    session = require_session()
    service = ScenarioService(session)
    scenario_id = _str(args.get("scenario_id"))
    tool_service = ScenarioToolService(session)
    deduplicated = False
    if scenario_id:
        fields = ("agent_id", "name", "description", "system_prompt", "welcome_message", "is_active", "extra")
        data = {key: args[key] for key in fields if key in args and args[key] is not None}
        scenario = await service.update(scenario_id, data)
        action = "更新"
    else:
        agent_id = _str(args.get("agent_id"))
        name = _str(args.get("name"))
        if not agent_id or not name:
            raise OpsArgumentError("新建场景必须提供 agent_id 和 name")
        existing = await service.find_by_name(agent_id, name)
        if existing is not None:
            deduplicated = True
            # A create request for an existing agent+name is almost always a lost
            # scenario_id; update in place instead of producing a duplicate.
            fields = (
                "agent_id",
                "name",
                "description",
                "system_prompt",
                "welcome_message",
                "is_active",
                "extra",
            )
            data = {key: args[key] for key in fields if key in args and args[key] is not None}
            scenario = await service.update(existing.id, data)
            action = "复用并更新"
        else:
            data = {
                "agent_id": agent_id,
                "name": name,
                "description": _str(args.get("description")),
                "system_prompt": _str(args.get("system_prompt")),
                "welcome_message": _str(args.get("welcome_message")),
                "is_active": _bool(args.get("is_active"), True),
                "extra": args.get("extra"),
            }
            scenario = await service.create(data)
            action = "创建"
        slots = args.get("pipeline_slots")
        if isinstance(slots, dict):
            for slot, tool_id in slots.items():
                if slot not in PIPELINE_PLUGIN_SLOT_ORDER:
                    raise OpsArgumentError(f"未知管道槽位: {slot}")
                if _str(tool_id):
                    await tool_service.bind(scenario.id, _str(tool_id), slot=slot)
        await tool_service.ensure_defaults(scenario.id)
    await session.commit()
    rows = await tool_service.list_rows(scenario.id)
    result = {
        "id": scenario.id,
        "agent_id": scenario.agent_id,
        "name": scenario.name,
        "description": scenario.description,
        "is_active": scenario.is_active,
        "tool_count": len([row for row in rows if not row.slot]),
        "plugin_count": len([row for row in rows if row.slot]),
        "deduplicated": deduplicated,
    }
    text = (
        f"场景已{action}：{scenario.name}（{scenario.id}）@ {scenario.agent_id}，"
        f"工具 {result['tool_count']}，插件 {result['plugin_count']}，"
        f"{'启用' if scenario.is_active else '停用'}"
    )
    return tool_ok(text, result, usable=True)


@_ops_handler
async def handle_scenario_bind(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.apps import ScenarioAppService
    from app.services.tool_bindings import ScenarioToolService

    session = require_session()
    scenario_id = _str(args.get("scenario_id"))
    kind = _str(args.get("kind"), "tool")
    item_id = _str(args.get("id"))
    if not scenario_id or not item_id:
        raise OpsArgumentError("scenario_id 和 id 不能为空")
    stage = _str(args.get("stage"))
    sort = _int(args.get("sort"), 0)
    if kind == "tool":
        row = await ScenarioToolService(session).bind(
            scenario_id,
            item_id,
            slot=_str(args.get("slot")),
            stage=stage or "execute",
            sort=sort,
        )
        result = {
            "kind": "tool",
            "binding_id": row.id,
            "scenario_id": row.scenario_id,
            "tool_id": row.tool_id,
            "slot": row.slot,
            "stage": row.stage,
            "sort": row.sort,
            "is_enabled": row.is_enabled,
        }
        text = f"已绑定工具 {row.tool_id} 到场景 {scenario_id}（binding #{row.id}）"
    elif kind == "app":
        binding = await ScenarioAppService(session).install(scenario_id, item_id, sort=sort)
        result = {
            "kind": "app",
            "binding_id": binding.id,
            "scenario_id": binding.scenario_id,
            "app_id": binding.app_id,
            "sort": binding.sort,
            "is_enabled": binding.is_enabled,
        }
        text = f"已安装应用 {binding.app_id} 到场景 {scenario_id}（binding #{binding.id}）"
    else:
        raise OpsArgumentError("kind 只能是 tool 或 app")
    await session.commit()
    return tool_ok(text, result, usable=True)


@_ops_handler
async def handle_scenario_unbind(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.apps import ScenarioAppService
    from app.services.tool_bindings import ScenarioToolService

    session = require_session()
    scenario_id = _str(args.get("scenario_id"))
    kind = _str(args.get("kind"), "tool")
    binding_id = _int(args.get("binding_id"), 0)
    if not scenario_id:
        raise OpsArgumentError("scenario_id 不能为空")
    if kind == "tool":
        if not binding_id:
            raise OpsArgumentError("解绑工具需要 binding_id")
        await ScenarioToolService(session).unbind(scenario_id, binding_id)
    elif kind == "app":
        app_id = _str(args.get("app_id"))
        if not app_id:
            raise OpsArgumentError("卸载应用需要 app_id")
        await ScenarioAppService(session).uninstall(scenario_id, app_id)
    else:
        raise OpsArgumentError("kind 只能是 tool 或 app")
    await session.commit()
    return tool_ok(
        f"已解绑{'工具' if kind == 'tool' else '应用'} binding #{binding_id}",
        {"kind": kind, "scenario_id": scenario_id, "binding_id": binding_id, "ok": True},
        usable=True,
    )


@_ops_handler
async def handle_skill_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.skills import SkillService

    session = require_session()
    service = SkillService(session)
    skill_id = _str(args.get("skill_id"))
    fields = ("name", "description", "content", "input_schema", "is_active")
    data = {key: args[key] for key in fields if key in args and args[key] is not None}
    if skill_id:
        skill = await service.update(skill_id, data)
        action = "更新"
    else:
        if not _str(data.get("name")):
            raise OpsArgumentError("新建技能必须提供 name")
        skill = await service.create(data)
        action = "创建"
    await session.commit()
    result = {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "is_active": skill.is_active,
    }
    return tool_ok(
        f"技能已{action}：{skill.name}（{skill.id}）"
        f"{'启用' if skill.is_active else '停用'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_enduser_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.end_users import EndUserService

    session = require_session()
    service = EndUserService(session)
    user_id = _str(args.get("end_user_id"))
    if user_id:
        if await service.get_optional(user_id) is None:
            raise ServiceError("无效用户", 404)
        user = await service.update(
            user_id,
            {
                key: args[key]
                for key in ("basic_info", "profile")
                if key in args and args[key] is not None
            },
        )
        action = "更新"
    else:
        user = await service.create(
            {
                "basic_info": args.get("basic_info"),
                "profile": _str(args.get("profile")),
            }
        )
        action = "创建"
    await session.commit()
    result = {
        "id": user.id,
        "basic_info": user.basic_info or {},
        "profile": user.profile,
    }
    return tool_ok(f"终端用户已{action}：{user.id}", result, usable=True)


@_ops_handler
async def handle_knowledge_file_retry(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import kb_jobs
    from app.services.knowledge import KnowledgeService

    session = require_session()
    kb_id = _str(args.get("kb_id"))
    file_id = _str(args.get("file_id"))
    action = _str(args.get("action"), "retry")
    if not kb_id or not file_id:
        raise OpsArgumentError("kb_id 和 file_id 不能为空")
    service = KnowledgeService(session)
    if action == "retry":
        row = await service.retry_file(kb_id, file_id)
    elif action == "rechunk":
        row = await service.rechunk_file(kb_id, file_id)
    else:
        raise OpsArgumentError("action 只能是 retry 或 rechunk")
    await session.commit()
    kb_jobs.schedule_file(kb_id, file_id)
    result = {
        "id": row.id,
        "kb_id": row.kb_id,
        "file_name": row.file_name,
        "status": row.status,
        "stage": row.stage,
        "error_message": row.error_message,
    }
    return tool_ok(
        f"文件 {row.file_name} 已提交{('重试' if action == 'retry' else '重新切分')}，"
        f"当前状态 {row.status}/{row.stage}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_knowledge_reindex(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import kb_jobs
    from app.services.knowledge import KnowledgeService

    session = require_session()
    kb_id = _str(args.get("kb_id"))
    if not kb_id:
        raise OpsArgumentError("kb_id 不能为空")
    base = await KnowledgeService(session).start_reindex(kb_id)
    await session.commit()
    kb_jobs.schedule_reindex(kb_id)
    result = {
        "id": base.id,
        "name": base.name,
        "reindex_status": base.reindex_status,
        "file_count": base.file_count,
        "chunk_count": base.chunk_count,
    }
    return tool_ok(
        f"知识库 {base.name} 已提交重建索引，状态 {base.reindex_status or 'processing'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_model_binding_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.llm_config import LlmConfigService

    session = require_session()
    call_point = _str(args.get("call_point"))
    if not call_point:
        raise OpsArgumentError("call_point 不能为空")
    scenario_id = _str(args.get("scenario_id"))
    service = LlmConfigService(session)
    existing = await service.list_bindings(
        call_point=call_point, scenario_id=scenario_id
    )
    partial = {
        key: args[key]
        for key in ("provider_key", "model_name", "temperature", "extra_body", "reasoning_level", "is_active")
        if key in args and args[key] is not None
    }
    if existing:
        result = await service.update_binding(
            existing[0]["id"],
            {"call_point": call_point, "scenario_id": scenario_id, **partial},
        )
        action = "更新"
    else:
        if "provider_key" not in partial or "model_name" not in partial:
            raise OpsArgumentError("新建绑定必须提供 provider_key 和 model_name")
        create_data = {
            "call_point": call_point,
            "scenario_id": scenario_id,
            "provider_key": _str(partial.get("provider_key")),
            "model_name": _str(partial.get("model_name")),
            "temperature": _float(partial.get("temperature")),
            "extra_body": partial.get("extra_body"),
            "reasoning_level": _str(partial.get("reasoning_level")),
            "is_active": _bool(partial.get("is_active"), True),
        }
        result = await service.create_binding(create_data)
        action = "创建"
    return tool_ok(
        f"模型路由已{action}：{call_point} @ {scenario_id or '全局'} -> "
        f"{result['provider_key']}/{result['model_name']}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_api_key_set_active(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.api_keys import ApiKeyService

    session = require_session()
    key_id = _str(args.get("key_id"))
    action = _str(args.get("action"), "revoke")
    if not key_id:
        raise OpsArgumentError("key_id 不能为空")
    service = ApiKeyService(session)
    if action == "revoke":
        key = await service.revoke(key_id)
    elif action == "activate":
        key = await service.activate(key_id)
    else:
        raise OpsArgumentError("action 只能是 revoke 或 activate")
    await session.commit()
    result = {
        "id": key.id,
        "name": key.name,
        "key_prefix": key.key_prefix,
        "is_active": key.is_active,
        "revoked_at": _iso(key.revoked_at),
    }
    return tool_ok(
        f"API Key {key.name or key.id} 已{('停用' if action == 'revoke' else '启用')}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_mcp_server_sync(args: dict[str, Any]) -> dict[str, Any]:
    from app.mcp import ext_tools
    from app.services.mcp_servers import McpServerService

    session = require_session()
    server_id = _str(args.get("server_id"))
    if not server_id:
        raise OpsArgumentError("server_id 不能为空")
    service = McpServerService(session)
    server = await service.sync(server_id)
    await session.commit()
    await ext_tools.refresh()
    tools = await service.list_tools(server.id)
    result = {
        "id": server.id,
        "name": server.name,
        "display_name": server.display_name,
        "tool_count": server.tool_count,
        "enabled_count": len([row for row in tools if row.enabled]),
        "last_sync_at": _iso(server.last_sync_at),
        "last_error": server.last_error,
    }
    return tool_ok(
        f"MCP 服务 {server.display_name or server.name} 已同步：工具 {server.tool_count} 个，"
        f"启用 {result['enabled_count']} 个"
        + (f"；错误：{server.last_error}" if server.last_error else ""),
        result,
        usable=True,
    )


@_ops_handler
async def handle_tool_tag_set(args: dict[str, Any]) -> dict[str, Any]:
    from app.services.tool_tags import ToolTagService

    session = require_session()
    tool_id = _str(args.get("tool_id"))
    raw_tags = args.get("tags")
    if not tool_id:
        raise OpsArgumentError("tool_id 不能为空")
    if not isinstance(raw_tags, list):
        raise OpsArgumentError("tags 必须是字符串数组")
    tags = await ToolTagService(session).set_tags(tool_id, [str(item) for item in raw_tags])
    await session.commit()
    return tool_ok(
        f"工具 {tool_id} 标签已更新：{'/'.join(tags) if tags else '（已清空）'}",
        {"tool_id": tool_id, "tags": tags},
        usable=True,
    )


async def ensure_ops_tags(session: Any) -> dict[str, Any]:
    """Idempotently tag every ops tool with ``OH运营``.

    Runs on startup so a fresh database (or a newly added tool) shows up under
    the same tag in the admin catalog without a manual click-through.
    """
    existing = set(
        (
            await session.execute(
                select(McpToolTag.tool_id).where(McpToolTag.tag == OPS_TAG)
            )
        ).scalars().all()
    )
    added = [tool_id for tool_id in ALL_OPS_TOOL_IDS if tool_id not in existing]
    for tool_id in added:
        session.add(McpToolTag(tool_id=tool_id, tag=OPS_TAG))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        added = []
    return {"added": added, "tag": OPS_TAG, "total": len(ALL_OPS_TOOL_IDS)}


# ------------------------------------------------------------------ definitions


def _tool(
    tool_id: str,
    title: str,
    description: str,
    remark: str,
    input_schema: dict[str, Any],
    handler: Callable[[dict[str, Any] | None], Awaitable[dict[str, Any]]],
    *,
    read_only: bool,
    forbidden_in_modes: tuple[str, ...] = (),
) -> McpToolDefinition:
    return McpToolDefinition(
        id=tool_id,
        title=title,
        description=description,
        remark=remark,
        input_schema=input_schema,
        output_schema={"type": "object"},
        handler=handler,
        result_mode="passthrough",
        read_only=read_only,
        cross_scenario=True,
        forbidden_in_modes=forbidden_in_modes,
    )


ADMIN_OPS_TOOLS: tuple[McpToolDefinition, ...] = (
    _tool(
        "ops_dashboard_summary",
        "运营概览",
        "汇总后台核心指标：Agent、场景、技能、会话、消息、流水线运行数量，"
        "今日与本月 Token 用量及金额，以及当前预算超限数量。用于运营巡检开场。",
        "OH运营：复用 dashboard 统计口径，只读全局视图。",
        {
            "type": "object",
            "properties": {},
        },
        handle_dashboard_summary,
        read_only=True,
    ),
    _tool(
        "ops_entity_count",
        "实体数量统计",
        "按实体统计新增/产生数量：支持终端用户、会话、消息、流水线运行、Agent、场景、"
        "技能、知识库、知识库文件、API Key、Trace 评分；可按今天/昨天/最近 7 天/"
        "最近 30 天/本月/全部或自定义日期区间统计，返回区间数量、全量累计、"
        "上一周期对比和可按天的数量序列。回答“今天新增多少用户”“本周有多少会话”"
        "这类计数问题时必须优先使用本工具，不要通过翻页列举明细来计数。",
        "OH运营：只读聚合统计，避免为计数拉取全量明细；同样支持按 Agent/场景过滤。",
        {
            "type": "object",
            "properties": {
                "entity": {
                    "type": "string",
                    "enum": list(ENTITY_SPECS),
                    "description": "要统计的实体",
                },
                "period": {
                    "type": "string",
                    "enum": [
                        "today",
                        "yesterday",
                        "last_7_days",
                        "last_30_days",
                        "this_month",
                        "all",
                    ],
                    "description": "统计窗口，默认 today；all 表示全部时间",
                },
                "start": {"type": "string", "description": "自定义开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "自定义结束日期 YYYY-MM-DD"},
                "group_by": {
                    "type": "string",
                    "enum": ["none", "day"],
                    "description": "day 时额外返回按天数量序列，默认 none",
                },
                "agent_id": {"type": "string", "description": "按 Agent 过滤（支持范围内）"},
                "scenario_id": {"type": "string", "description": "按场景过滤（支持范围内）"},
                "kb_id": {"type": "string", "description": "仅知识库文件：按知识库过滤"},
            },
            "required": ["entity"],
        },
        handle_entity_count,
        read_only=True,
    ),
    _tool(
        "ops_activity_rank",
        "活跃度排行",
        "按 Agent、场景或用户统计活跃度排行：会话数、消息数或 Token 消耗。"
        "用于回答“哪个场景最常用”“哪些用户最活跃”“哪个 Agent 最耗 Token”。",
        "OH运营：会话/消息走 SQL 聚合，Token 走 usage_stats.breakdown。",
        {
            "type": "object",
            "properties": {
                "group_by": {
                    "type": "string",
                    "enum": ["agent", "scenario", "user"],
                    "description": "排行维度，默认 agent",
                },
                "metric": {
                    "type": "string",
                    "enum": ["sessions", "messages", "tokens"],
                    "description": "排行指标，默认 sessions",
                },
                "period": {
                    "type": "string",
                    "enum": [
                        "today",
                        "yesterday",
                        "last_7_days",
                        "last_30_days",
                        "this_month",
                    ],
                    "description": "默认 last_7_days；Token 排行不支持 all",
                },
                "start": {"type": "string", "description": "自定义开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "自定义结束日期 YYYY-MM-DD"},
                "limit": {"type": "integer", "description": "返回前 N 名，默认 10，最大 50"},
            },
        },
        handle_activity_rank,
        read_only=True,
    ),
    _tool(
        "ops_run_list",
        "流水线运行与失败排查",
        "按时间窗口、状态、Agent、场景或会话查询流水线运行记录，"
        "同时给出状态分布和 Top 失败原因。用 status=running 可查卡住的任务，"
        "error_only=true 可只看失败运行。默认看今天。",
        "OH运营：排障核心工具；运行级错误比会话状态更接近真实失败。",
        {
            "type": "object",
            "properties": {
                "period": {
                    "type": "string",
                    "enum": [
                        "today",
                        "yesterday",
                        "last_7_days",
                        "last_30_days",
                        "this_month",
                        "all",
                    ],
                    "description": "默认 today",
                },
                "start": {"type": "string", "description": "自定义开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "自定义结束日期 YYYY-MM-DD"},
                "status": {
                    "type": "string",
                    "description": "按状态过滤：running/done/error/aborted 等",
                },
                "error_only": {"type": "boolean", "description": "只看有错误信息的运行"},
                "agent_id": {"type": "string"},
                "scenario_id": {"type": "string"},
                "session_id": {"type": "string"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_run_list,
        read_only=True,
    ),
    _tool(
        "ops_agent_list",
        "Agent 列表",
        "按关键词或启用状态查询 Agent，返回模型、温度、场景数量和创建时间。"
        "需要数量统计时用 ops_entity_count，不要翻页枚举。",
        "OH运营：复用 AgentService.list + scenario_counts。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按名称/描述搜索"},
                "active_only": {"type": "boolean", "description": "只看启用的 Agent"},
                "limit": {"type": "integer", "description": "返回条数，默认 50，最大 200"},
            },
        },
        handle_agent_list,
        read_only=True,
    ),
    _tool(
        "ops_scenario_list",
        "场景列表",
        "查询场景及其所属 Agent、启停状态、工具数、插件数和技能数。"
        "可按 agent_id 或关键词过滤；数量统计用 ops_entity_count。",
        "OH运营：聚合场景、工具绑定和技能绑定数量。",
        {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "只看某个 Agent 的场景"},
                "keyword": {"type": "string", "description": "按名称/描述搜索"},
                "limit": {"type": "integer", "description": "返回条数，默认 50，最大 200"},
            },
        },
        handle_scenario_list,
        read_only=True,
    ),
    _tool(
        "ops_scenario_detail",
        "场景详情",
        "查看单个场景的完整配置：基础信息、系统提示词、欢迎语、"
        "已绑定工具（含槽位）、已绑定技能和场景级模型路由。",
        "OH运营：绑定排查与配置核对入口。",
        {
            "type": "object",
            "properties": {
                "scenario_id": {"type": "string", "description": "场景 ID"},
            },
            "required": ["scenario_id"],
        },
        handle_scenario_detail,
        read_only=True,
    ),
    _tool(
        "ops_session_list",
        "会话列表",
        "按 Agent、场景、终端用户和时间窗口过滤会话，返回消息数、运行中的 run、"
        "创建时间和最近消息时间。统计数量请用 ops_entity_count，不要翻页遍历全量会话。",
        "OH运营：复用 SessionRepository.list，只读；文本最多展示 20 条。",
        {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "scenario_id": {"type": "string"},
                "end_user_id": {"type": "string", "description": "终端用户 ID"},
                "period": {
                    "type": "string",
                    "enum": [
                        "today",
                        "yesterday",
                        "last_7_days",
                        "last_30_days",
                        "this_month",
                        "all",
                    ],
                    "description": "按创建时间筛选，默认 all",
                },
                "start": {"type": "string", "description": "自定义开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "自定义结束日期 YYYY-MM-DD"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_session_list,
        read_only=True,
    ),
    _tool(
        "ops_session_detail",
        "会话详情",
        "查看单个会话的消息与流水线运行记录。消息正文按 max_message_chars 截断、"
        "条数按 max_messages 截断，并附每条消息的 Token 用量。",
        "OH运营：排障时定位单轮运行与工具调用；默认最多返回 50 条消息。",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "会话 ID"},
                "max_message_chars": {
                    "type": "integer",
                    "description": "每条消息保留字符数，默认 500，范围 80-4000",
                },
                "max_messages": {
                    "type": "integer",
                    "description": "最多返回的消息条数，默认 50，最大 500",
                },
            },
            "required": ["session_id"],
        },
        handle_session_detail,
        read_only=True,
    ),
    _tool(
        "ops_session_turns",
        "会话轮次诊断",
        "按轮次查看会话：每轮的状态、动作、耗时、Token、错误、用户问题与回复摘要。"
        "failed_only=true 只看失败轮次，用于定位“哪一轮坏了”。",
        "OH运营：比 session_detail 更贴近排查视角，消息正文按 max_message_chars 截断。",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "会话 ID"},
                "status": {"type": "string", "description": "按轮次状态过滤"},
                "failed_only": {"type": "boolean", "description": "只看失败/异常轮次"},
                "limit": {"type": "integer", "description": "返回最近 N 轮，默认 20，最大 100"},
                "max_message_chars": {
                    "type": "integer",
                    "description": "用户问题与回复保留字符数，默认 200",
                },
            },
            "required": ["session_id"],
        },
        handle_session_turns,
        read_only=True,
    ),
    _tool(
        "ops_enduser_list",
        "终端用户列表",
        "按关键词分页查询终端用户，返回基础信息、画像、会话数、关联 Agent 和创建时间；"
        "可用 period/start/end 只看某时间窗口新增的用户。统计数量请用 ops_entity_count，"
        "不要为了计数翻页遍历全部用户。",
        "OH运营：复用 EndUserService，只读；文本最多展示 20 条。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按 ID/画像/基础信息搜索"},
                "period": {
                    "type": "string",
                    "enum": [
                        "today",
                        "yesterday",
                        "last_7_days",
                        "last_30_days",
                        "this_month",
                        "all",
                    ],
                    "description": "按创建时间筛选，默认 all",
                },
                "start": {"type": "string", "description": "自定义开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "自定义结束日期 YYYY-MM-DD"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_enduser_list,
        read_only=True,
    ),
    _tool(
        "ops_enduser_detail",
        "终端用户详情",
        "查看单个终端用户：基础信息、画像条目、会话数、关联 Agent 和最近会话，"
        "用于回答“这个用户是谁、最近聊了什么”。",
        "OH运营：复用用户记忆条目，只读；画像与基础信息不涉密。",
        {
            "type": "object",
            "properties": {
                "end_user_id": {"type": "string", "description": "终端用户 ID"},
            },
            "required": ["end_user_id"],
        },
        handle_enduser_detail,
        read_only=True,
    ),
    _tool(
        "ops_knowledge_base_list",
        "知识库列表",
        "查询知识库及其文件数、切片数、检索参数、向量/重排/智能回答/智能拆分模型和重建索引状态。",
        "OH运营：知识库巡检入口，只读；返回条数受 limit 限制。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按名称/描述搜索"},
                "limit": {"type": "integer", "description": "返回条数，默认 50，最大 200"},
            },
        },
        handle_knowledge_base_list,
        read_only=True,
    ),
    _tool(
        "ops_knowledge_file_list",
        "知识库文件列表",
        "查看某知识库的文件处理状态、阶段、切片进度和失败原因，"
        "用于判断是否需要重试或重新切分；支持按状态过滤和分页。",
        "OH运营：知识库入库排障；文本最多展示 20 条。",
        {
            "type": "object",
            "properties": {
                "kb_id": {"type": "string", "description": "知识库 ID"},
                "status": {"type": "string", "description": "按文件状态过滤，如 ready/failed/processing"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
            "required": ["kb_id"],
        },
        handle_knowledge_file_list,
        read_only=True,
    ),
    _tool(
        "ops_knowledge_chunks",
        "知识库文件切片查看",
        "查看某个知识库文件实际入库的切片内容，用于核对切分质量、排查召回不到的原因。",
        "OH运营：复用 KnowledgeService.list_chunks；切片正文按 max_chars 截断。",
        {
            "type": "object",
            "properties": {
                "kb_id": {"type": "string", "description": "知识库 ID"},
                "file_id": {"type": "string", "description": "文件 ID"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回切片数，默认 10，最大 50"},
                "max_chars": {
                    "type": "integer",
                    "description": "每个切片保留字符数，默认 300",
                },
            },
            "required": ["kb_id", "file_id"],
        },
        handle_knowledge_chunks,
        read_only=True,
    ),
    _tool(
        "ops_knowledge_search",
        "知识库检索预览",
        "在指定知识库执行召回测试，可临时覆盖 top_k 和语义权重，"
        "返回命中片段、召回耗时和可选的总结答案。",
        "OH运营：复用 KnowledgeService.preview_search；会消耗向量/重排/总结额度。",
        {
            "type": "object",
            "properties": {
                "kb_id": {"type": "string", "description": "知识库 ID"},
                "query": {"type": "string", "description": "检索问题"},
                "top_k": {"type": "integer", "description": "临时覆盖召回条数"},
                "semantic_ratio": {
                    "type": "number",
                    "description": "临时覆盖语义权重 0-1",
                },
            },
            "required": ["kb_id", "query"],
        },
        handle_knowledge_search,
        read_only=True,
    ),
    _tool(
        "ops_skill_list",
        "技能列表",
        "查询技能及其描述、启用状态和内容预览，用于选择要绑定到场景的技能。",
        "OH运营：复用 SkillService.list；返回条数受 limit 限制。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按名称/描述搜索"},
                "max_content_chars": {
                    "type": "integer",
                    "description": "内容预览字符数，默认 300，范围 80-2000",
                },
                "limit": {"type": "integer", "description": "返回条数，默认 50，最大 200"},
            },
        },
        handle_skill_list,
        read_only=True,
    ),
    _tool(
        "ops_model_list",
        "模型配置总览",
        "查询模型供应商（不含密钥）与调用点绑定，可按 call_point 或 scenario_id 过滤。"
        "供应商条目包含 model_type、relay_enabled（是否可走模型转发）与 verified。",
        "OH运营：模型路由巡检；复用 LlmConfigService 的安全视图。",
        {
            "type": "object",
            "properties": {
                "call_point": {"type": "string", "description": "只看某个调用点"},
                "scenario_id": {"type": "string", "description": "只看某个场景的绑定"},
            },
        },
        handle_model_list,
        read_only=True,
    ),
    _tool(
        "ops_model_price",
        "模型单价查询",
        "按模型键、vendor+模型名或 base_url 查询模型输入/输出单价，"
        "识别订阅制端点，用于解释成本来源。",
        "OH运营：只读价格目录，不返回任何密钥。",
        {
            "type": "object",
            "properties": {
                "provider_key": {"type": "string", "description": "模型键，可替代 vendor/model_name"},
                "vendor": {"type": "string", "description": "厂商标识，如 bailian/deepseek"},
                "model_name": {"type": "string", "description": "厂商侧模型 ID"},
                "base_url": {"type": "string", "description": "用于推断 vendor / 订阅制"},
            },
        },
        handle_model_price,
        read_only=True,
    ),
    _tool(
        "ops_prompt_optimize",
        "优化 Agent 或场景提示词",
        "根据 Agent/场景的名称、描述和现有提示词，生成一版改进后的提示词建议。"
        "只返回建议，不自动保存；确认后可调用 ops_agent_upsert / ops_scenario_upsert 写入。"
        "会消耗一次默认模型调用额度。",
        "OH运营：复用 prompt_optimizer；只读，不写库。",
        {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["agent", "scenario"],
                    "description": "默认 scenario",
                },
                "agent_id": {"type": "string", "description": "target=agent 时必填"},
                "scenario_id": {"type": "string", "description": "target=scenario 时必填"},
                "system_prompt": {
                    "type": "string",
                    "description": "可选：用这段文本替代库里的现有提示词作为输入",
                },
            },
        },
        handle_prompt_optimize,
        read_only=True,
    ),
    _tool(
        "ops_api_key_list",
        "API Key 列表",
        "分页查询对外 API Key 的名称、前缀、启停状态、授权范围（操作/Agent/场景/"
        "转发模型白名单/工具/技能）和日限额，不返回密钥哈希或明文。"
        "allowed_provider_keys 为空表示该 Key 未开通模型转发。",
        "OH运营：复用 ApiKeyService.list，只读。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按名称/前缀搜索"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_api_key_list,
        read_only=True,
    ),
    _tool(
        "ops_api_key_usage_status",
        "API Key 当日用量与限额",
        "查看每个 API Key 当日的 Token 消耗、日限额和是否超限，"
        "用于回答“哪个 Key 快用满了/有没有 Key 超限”。",
        "OH运营：复用 usage_stats.api_key_daily_status，只读。",
        {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "日期 YYYY-MM-DD，默认今天"},
            },
        },
        handle_api_key_usage_status,
        read_only=True,
    ),
    _tool(
        "ops_usage_timeseries",
        "用量趋势",
        "按天/周/月查询 Token、请求数和金额趋势，可按 Agent、场景、API Key 过滤。"
        "回答“最近 7 天每天用了多少”“本周比上周涨了多少”。",
        "OH运营：复用 usage_stats.timeseries 聚合，不返回明细。",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD，默认 30 天前"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD，默认今天"},
                "granularity": {
                    "type": "string",
                    "enum": ["day", "week", "month"],
                    "description": "默认 day",
                },
                "agent_id": {"type": "string"},
                "scenario_id": {"type": "string"},
                "api_key_id": {"type": "string"},
            },
        },
        handle_usage_timeseries,
        read_only=True,
    ),
    _tool(
        "ops_usage_requests",
        "请求用量明细",
        "分页查询请求级 Token/金额/耗时/状态；传 request_id 可查看该请求下每次 LLM 调用"
        "（调用点、模型、Token、延迟、错误）。用于成本异常与失败请求排查。",
        "OH运营：复用 usage_stats.list_requests/get_request，只读。",
        {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "description": "传则查看单请求明细"},
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD，默认 30 天前"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD，默认今天"},
                "agent_id": {"type": "string"},
                "scenario_id": {"type": "string"},
                "session_id": {"type": "string"},
                "api_key_id": {"type": "string"},
                "status": {"type": "string", "description": "按请求状态过滤，如 ok/error"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_usage_requests,
        read_only=True,
    ),
    _tool(
        "ops_trace_score_summary",
        "Trace 评分汇总",
        "按日期区间汇总 Trace 评分：总数、平均分、状态分布、Top 失败原因和低分样本。"
        "可按 Agent 或场景过滤。",
        "OH运营：复用 trace score 表口径，低分样本带 trace_id 便于回查。",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD，默认 30 天前"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD，默认今天"},
                "agent_id": {"type": "string"},
                "scenario_id": {"type": "string"},
            },
        },
        handle_trace_score_summary,
        read_only=True,
    ),
    _tool(
        "ops_trace_detail",
        "Trace 链路详情",
        "按 trace_id 查看 Langfuse 链路：总耗时、Token、费用、异常观察和耗时 Top 5。"
        "trace_id 可从 ops_run_list、ops_session_turns、ops_trace_score_summary 获取；"
        "未配置 Langfuse 时会明确报错。",
        "OH运营：深度排障入口；只读，依赖 Langfuse 可达。",
        {
            "type": "object",
            "properties": {
                "trace_id": {"type": "string", "description": "Langfuse trace ID"},
                "max_chars": {
                    "type": "integer",
                    "description": "观察输入/输出保留字符数，默认 300",
                },
                "limit": {"type": "integer", "description": "最多返回观察数，默认 50"},
            },
            "required": ["trace_id"],
        },
        handle_trace_detail,
        read_only=True,
    ),
    _tool(
        "ops_tool_catalog",
        "MCP 工具目录",
        "查询代码/知识库/外部 MCP 工具目录，含人工标签、是否只读、是否已配置密钥；"
        "传入 scenario_id 时还会标记是否已绑定到该场景。",
        "OH运营：工具治理入口，可按 OH运营 标签筛选；返回条数受 limit 限制。",
        {
            "type": "object",
            "properties": {
                "tag": {"type": "string", "description": "按标签筛选，例如 OH运营"},
                "keyword": {"type": "string", "description": "按工具 ID/名称搜索"},
                "origin": {
                    "type": "string",
                    "description": "按来源筛选：code / knowledge_base / builtin_mcp / external_mcp",
                },
                "scenario_id": {"type": "string", "description": "标记该场景的绑定状态"},
                "limit": {"type": "integer", "description": "返回条数，默认 50，最大 200"},
            },
        },
        handle_tool_catalog,
        read_only=True,
    ),
    _tool(
        "ops_mcp_server_list",
        "外部 MCP 服务列表",
        "查询已接入的外部 MCP 服务、启用工具数、最近同步时间和同步错误。",
        "OH运营：复用 McpServerService，只读；返回条数受 limit 限制。",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_mcp_server_list,
        read_only=True,
    ),
    _tool(
        "ops_agent_upsert",
        "创建或更新 Agent",
        "提供 agent_id 时更新，否则按 name 创建 Agent。可设置描述、系统提示词、"
        "默认模型、温度和启停状态。",
        "OH运营：复用 AgentService；写操作，仅绑定给受控运营场景。",
        {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "更新时必填"},
                "name": {"type": "string", "description": "创建时必填，全局唯一"},
                "description": {"type": "string"},
                "system_prompt": {"type": "string"},
                "model": {"type": "string"},
                "temperature": {"type": "number"},
                "is_active": {"type": "boolean"},
                "extra": {"type": "object"},
            },
        },
        handle_agent_upsert,
        read_only=False,
    ),
    _tool(
        "ops_scenario_upsert",
        "创建或更新场景",
        "提供 scenario_id 时更新，否则创建场景。创建时可传 pipeline_slots 指定管道插件，"
        "并自动补齐默认插件。",
        "OH运营：复用 ScenarioService + ScenarioToolService；写操作。",
        {
            "type": "object",
            "properties": {
                "scenario_id": {"type": "string", "description": "更新时必填"},
                "agent_id": {"type": "string", "description": "创建时必填"},
                "name": {"type": "string", "description": "创建时必填"},
                "description": {"type": "string"},
                "system_prompt": {"type": "string"},
                "welcome_message": {"type": "string"},
                "is_active": {"type": "boolean"},
                "extra": {"type": "object"},
                "pipeline_slots": {
                    "type": "object",
                    "description": "可选，槽位 -> 插件工具 ID，例如 {\"gatekeeper\": \"...\"}",
                },
            },
        },
        handle_scenario_upsert,
        read_only=False,
    ),
    _tool(
        "ops_scenario_bind",
        "安装应用或绑定工具到场景",
        "kind=tool 时把 MCP 工具绑定到场景（可指定 stage/sort/slot），"
        "kind=app 时把应用安装到场景（补齐该应用的工具体并注入规则）。重复操作是幂等的。",
        "OH运营：运营编排核心写操作；复用 ScenarioToolService/ScenarioAppService。",
        {
            "type": "object",
            "properties": {
                "scenario_id": {"type": "string", "description": "场景 ID"},
                "kind": {
                    "type": "string",
                    "enum": ["tool", "app"],
                    "description": "绑定类型，默认 tool",
                },
                "id": {"type": "string", "description": "工具 ID 或应用 ID"},
                "slot": {"type": "string", "description": "仅工具：管道插件槽位"},
                "stage": {"type": "string", "description": "执行阶段"},
                "sort": {"type": "integer", "description": "排序值"},
            },
            "required": ["scenario_id", "id"],
        },
        handle_scenario_bind,
        read_only=False,
    ),
    _tool(
        "ops_scenario_unbind",
        "卸载场景应用或解绑工具",
        "按 binding_id 解绑场景上的工具；kind=app 时按 app_id 卸载场景上的应用。"
        "管道槽位插件不允许直接解绑，需改绑其他插件。",
        "OH运营：写操作；保留管道槽位必须有一个实现的约束。",
        {
            "type": "object",
            "properties": {
                "scenario_id": {"type": "string", "description": "场景 ID"},
                "kind": {
                    "type": "string",
                    "enum": ["tool", "app"],
                    "description": "解绑类型，默认 tool",
                },
                "binding_id": {"type": "integer", "description": "工具绑定记录 ID（kind=tool 必填）"},
                "app_id": {"type": "string", "description": "应用 ID（kind=app 必填）"},
            },
            "required": ["scenario_id"],
        },
        handle_scenario_unbind,
        read_only=False,
    ),
    _tool(
        "ops_skill_upsert",
        "创建或更新技能",
        "提供 skill_id 时更新，否则按 name 创建技能。可维护描述、指令内容和入参 Schema。",
        "OH运营：复用 SkillService；写操作。",
        {
            "type": "object",
            "properties": {
                "skill_id": {"type": "string", "description": "更新时必填"},
                "name": {"type": "string", "description": "创建时必填"},
                "description": {"type": "string"},
                "content": {"type": "string"},
                "input_schema": {"type": "object"},
                "is_active": {"type": "boolean"},
            },
        },
        handle_skill_upsert,
        read_only=False,
    ),
    _tool(
        "ops_enduser_upsert",
        "创建或更新终端用户",
        "提供已存在的 end_user_id 时更新基础信息和画像，否则创建用户。"
        "end_user_id 为空时自动生成。",
        "OH运营：复用 EndUserService；写操作。",
        {
            "type": "object",
            "properties": {
                "end_user_id": {"type": "string", "description": "终端用户 ID；更新时必填"},
                "basic_info": {"type": "object", "description": "基础信息 JSON"},
                "profile": {"type": "string", "description": "用户画像文本"},
            },
        },
        handle_enduser_upsert,
        read_only=False,
        forbidden_in_modes=(EXECUTION_MODE_SCHEDULED_TASK,),
    ),
    _tool(
        "ops_knowledge_base_upsert",
        "创建或更新知识库",
        "提供 kb_id 时更新知识库；否则按 name 创建。支持描述、top_k、语义权重、"
        "重排序模型、智能回答模型、智能拆分模型和启停状态。创建后仍需上传文件并建立索引。",
        "OH运营：复用 KnowledgeService；写操作，不开放删除与二进制上传。",
        {
            "type": "object",
            "properties": {
                "kb_id": {"type": "string", "description": "更新时必填"},
                "name": {"type": "string", "description": "创建时必填，全局唯一"},
                "description": {"type": "string"},
                "top_k": {"type": "integer", "description": "默认召回片段数 1-10"},
                "semantic_ratio": {"type": "number", "description": "语义权重 0-1"},
                "rerank_provider_key": {"type": "string", "description": "重排序模型键，空=关闭"},
                "llm_provider_key": {"type": "string", "description": "智能回答模型键，空=关闭"},
                "chunk_llm_provider_key": {
                    "type": "string",
                    "description": "智能拆分模型键，空=关闭",
                },
                "is_active": {"type": "boolean"},
            },
        },
        handle_knowledge_base_upsert,
        read_only=False,
    ),
    _tool(
        "ops_knowledge_file_retry",
        "重试或重新切分知识库文件",
        "对失败/异常的知识库文件执行 retry（重新解析入库）或 rechunk（重新智能切分），"
        "提交后由后台任务推进。",
        "OH运营：复用 KnowledgeService.retry_file/rechunk_file；写操作。",
        {
            "type": "object",
            "properties": {
                "kb_id": {"type": "string", "description": "知识库 ID"},
                "file_id": {"type": "string", "description": "文件 ID"},
                "action": {
                    "type": "string",
                    "enum": ["retry", "rechunk"],
                    "description": "默认 retry",
                },
            },
            "required": ["kb_id", "file_id"],
        },
        handle_knowledge_file_retry,
        read_only=False,
    ),
    _tool(
        "ops_knowledge_reindex",
        "重建知识库索引",
        "触发整个知识库的重新向量化与索引重建，提交后由后台任务推进。",
        "OH运营：复用 KnowledgeService.start_reindex；写操作，耗时较长。",
        {
            "type": "object",
            "properties": {
                "kb_id": {"type": "string", "description": "知识库 ID"},
            },
            "required": ["kb_id"],
        },
        handle_knowledge_reindex,
        read_only=False,
    ),
    _tool(
        "ops_model_binding_upsert",
        "设置模型路由绑定",
        "按 call_point + scenario_id（空为全局）创建或更新模型绑定，"
        "可设置 provider_key、model_name、温度、extra_body、思考强度和启停状态。",
        "OH运营：复用 LlmConfigService 校验；写操作。",
        {
            "type": "object",
            "properties": {
                "call_point": {"type": "string", "description": "调用点标识，必填"},
                "scenario_id": {"type": "string", "description": "场景 ID；空为全局绑定"},
                "provider_key": {"type": "string", "description": "供应商键"},
                "model_name": {"type": "string", "description": "模型 ID"},
                "temperature": {"type": "number"},
                "extra_body": {"type": "object"},
                "reasoning_level": {"type": "string", "description": "思考强度"},
                "is_active": {"type": "boolean", "description": "默认 true"},
            },
            "required": ["call_point"],
        },
        handle_model_binding_upsert,
        read_only=False,
    ),
    _tool(
        "ops_api_key_set_active",
        "停用或启用 API Key",
        "按 key_id 吊销（revoke）或恢复（activate）对外 API Key。",
        "OH运营：复用 ApiKeyService；写操作，影响对外调用。",
        {
            "type": "object",
            "properties": {
                "key_id": {"type": "string", "description": "API Key ID"},
                "action": {
                    "type": "string",
                    "enum": ["revoke", "activate"],
                    "description": "默认 revoke",
                },
            },
            "required": ["key_id"],
        },
        handle_api_key_set_active,
        read_only=False,
    ),
    _tool(
        "ops_mcp_server_sync",
        "同步外部 MCP 服务",
        "重新探测外部 MCP 服务并刷新工具清单，随后刷新动态工具注册表。",
        "OH运营：复用 McpServerService.sync；写操作，依赖远端可达。",
        {
            "type": "object",
            "properties": {
                "server_id": {"type": "string", "description": "外部 MCP 服务 ID"},
            },
            "required": ["server_id"],
        },
        handle_mcp_server_sync,
        read_only=False,
    ),
    _tool(
        "ops_mcp_server_tool_toggle",
        "启停外部 MCP 工具",
        "按 tool_id 或 tool_row_id 启用/停用外部 MCP 服务下的单个工具，"
        "也可设置并发安全标记；变更后立即刷新动态工具注册表。",
        "OH运营：复用 McpServerService.set_tool_flags；写操作，影响远端工具可用性。",
        {
            "type": "object",
            "properties": {
                "server_id": {"type": "string", "description": "外部 MCP 服务 ID"},
                "tool_row_id": {"type": "integer", "description": "工具行 ID"},
                "tool_id": {"type": "string", "description": "工具 ID，可替代 tool_row_id"},
                "enabled": {"type": "boolean", "description": "是否启用"},
                "parallel_safe": {"type": "boolean", "description": "是否允许并行调用"},
            },
            "required": ["server_id"],
        },
        handle_mcp_server_tool_toggle,
        read_only=False,
    ),
    _tool(
        "ops_tool_tag_set",
        "设置工具标签",
        "整体替换某个 MCP 工具的人工标签列表；传空数组即清空。",
        "OH运营：工具目录治理；写操作。",
        {
            "type": "object",
            "properties": {
                "tool_id": {"type": "string", "description": "MCP 工具 ID"},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "完整标签列表",
                },
            },
            "required": ["tool_id", "tags"],
        },
        handle_tool_tag_set,
        read_only=False,
    ),
    _tool(
        "ops_tool_tag_rename",
        "重命名工具标签",
        "把某个标签整体重命名为新标签；该标签下的所有工具都会同步更新。",
        "OH运营：复用 ToolTagService.rename_tag；写操作，影响所有带该标签的工具。",
        {
            "type": "object",
            "properties": {
                "old_tag": {"type": "string", "description": "原标签"},
                "new_tag": {"type": "string", "description": "新标签"},
            },
            "required": ["old_tag", "new_tag"],
        },
        handle_tool_tag_rename,
        read_only=False,
    ),
    *new_ops_tool_definitions(),
)