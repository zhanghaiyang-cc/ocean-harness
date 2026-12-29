from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, distinct, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import llm_registry
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.scoping import scope_filter
from app.core.timeutils import utc_iso
from app.models.agent import Agent, AgentScenario
from app.models.api_key import ApiKey
from app.models.end_user import EndUser
from app.models.usage import AgentRequestUsage, LlmUsageEvent, TokenAlert, TokenBudget

GRANULARITIES = ("day", "week", "month")
DIMENSIONS = ("agent", "scenario", "call_point", "model", "user", "api_key")
MAX_SPAN_DAYS = 366

# Relay (/v1 model proxy) usage is billed to an API key rather than an agent;
# agent-facing stats exclude it unless a relay-scoped filter is supplied.
RELAY_CALL_POINT_PREFIX = "relay_"
RELAY_PIPELINE = "model_proxy"

TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "reasoning_tokens",
    "total_tokens",
)


def _money(micro: int) -> float:
    return round(micro / 1_000_000, 6)


def local_today() -> date:
    return datetime.now(UTC).astimezone(ZoneInfo(settings.usage_timezone)).date()


@dataclass(frozen=True)
class UsageRange:
    start: date
    end: date
    tz: str = settings.usage_timezone

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ServiceError("start must not be after end", 400)


def parse_range(start: str = "", end: str = "") -> UsageRange:
    today = local_today()
    try:
        parsed_end = date.fromisoformat(end) if end else today
        parsed_start = date.fromisoformat(start) if start else parsed_end - timedelta(days=29)
    except ValueError as exc:
        raise ServiceError("invalid date, expected YYYY-MM-DD", 400) from exc
    return UsageRange(start=parsed_start, end=parsed_end)


def _event_filters(
    rng: UsageRange,
    agent_id: str = "",
    scenario_id: str = "",
    agent_ids: frozenset[str] | None = None,
    api_key_id: str = "",
    call_point_prefix: str = "",
    include_relay: bool = False,
    provider_key: str = "",
) -> list[Any]:
    filters: list[Any] = [
        LlmUsageEvent.stat_date >= rng.start,
        LlmUsageEvent.stat_date <= rng.end,
        *scope_filter(LlmUsageEvent.agent_id, agent_ids),
    ]
    if agent_id:
        filters.append(LlmUsageEvent.agent_id == agent_id)
    if scenario_id:
        filters.append(LlmUsageEvent.scenario_id == scenario_id)
    if api_key_id:
        filters.append(LlmUsageEvent.api_key_id == api_key_id)
    if provider_key:
        filters.append(LlmUsageEvent.provider_key == provider_key)
    if call_point_prefix:
        filters.append(LlmUsageEvent.call_point.like(f"{call_point_prefix}%"))
    if not include_relay:
        filters.append(~LlmUsageEvent.call_point.like(f"{RELAY_CALL_POINT_PREFIX}%"))
    return filters


def _request_filters(
    rng: UsageRange,
    agent_id: str = "",
    scenario_id: str = "",
    session_id: str = "",
    agent_ids: frozenset[str] | None = None,
    api_key_id: str = "",
    status: str = "",
    pipeline: str = "",
    include_relay: bool = False,
    provider_key: str = "",
) -> list[Any]:
    filters: list[Any] = [
        AgentRequestUsage.stat_date >= rng.start,
        AgentRequestUsage.stat_date <= rng.end,
        *scope_filter(AgentRequestUsage.agent_id, agent_ids),
    ]
    if agent_id:
        filters.append(AgentRequestUsage.agent_id == agent_id)
    if scenario_id:
        filters.append(AgentRequestUsage.scenario_id == scenario_id)
    if session_id:
        filters.append(AgentRequestUsage.session_id == session_id)
    if api_key_id:
        filters.append(AgentRequestUsage.api_key_id == api_key_id)
    if provider_key:
        filters.append(
            AgentRequestUsage.request_id.in_(
                select(LlmUsageEvent.request_id).where(
                    LlmUsageEvent.provider_key == provider_key
                )
            )
        )
    if status:
        filters.append(AgentRequestUsage.status == status)
    if pipeline:
        filters.append(AgentRequestUsage.pipeline == pipeline)
    elif not include_relay:
        filters.append(AgentRequestUsage.pipeline != RELAY_PIPELINE)
    return filters


def budget_visibility_filters(agent_scope: frozenset[str] | None) -> list[Any]:
    """None means unrestricted (superuser); normal admins never see global budgets."""
    if agent_scope is None:
        return []
    if not agent_scope:
        return [false()]
    scope = list(agent_scope)
    scenario_ids = select(AgentScenario.id).where(AgentScenario.agent_id.in_(scope))
    return [
        or_(
            and_(TokenBudget.scope == "agent", TokenBudget.agent_id.in_(scope)),
            and_(
                TokenBudget.scope == "scenario",
                TokenBudget.scenario_id.in_(scenario_ids),
            ),
        )
    ]


def _sum_columns() -> list[Any]:
    return [func.coalesce(func.sum(getattr(LlmUsageEvent, name)), 0) for name in TOKEN_FIELDS] + [
        func.coalesce(func.sum(LlmUsageEvent.amount_micro), 0)
    ]


async def _event_totals(session: AsyncSession, filters: list[Any]) -> dict[str, int]:
    stmt = select(
        func.count(LlmUsageEvent.id),
        func.coalesce(func.sum(case((LlmUsageEvent.via_fallback.is_(True), 1), else_=0)), 0),
        func.coalesce(func.sum(case((LlmUsageEvent.usage_missing.is_(True), 1), else_=0)), 0),
        *_sum_columns(),
    ).where(*filters)
    row = (await session.execute(stmt)).one()
    totals = {
        "llm_calls": int(row[0] or 0),
        "fallback_calls": int(row[1] or 0),
        "missing_usage_calls": int(row[2] or 0),
    }
    for index, name in enumerate(TOKEN_FIELDS):
        totals[name] = int(row[3 + index] or 0)
    totals["amount_micro"] = int(row[9] or 0)
    return totals


async def _ok_requests(session: AsyncSession, filters: list[Any]) -> int:
    stmt = (
        select(func.count())
        .select_from(AgentRequestUsage)
        .where(*filters, AgentRequestUsage.status == "ok")
    )
    return int((await session.execute(stmt)).scalar_one() or 0)


async def _totals_payload(
    session: AsyncSession,
    rng: UsageRange,
    agent_id: str = "",
    scenario_id: str = "",
    agent_ids: frozenset[str] | None = None,
    api_key_id: str = "",
    pipeline: str = "",
    call_point_prefix: str = "",
    include_relay: bool = False,
    provider_key: str = "",
) -> dict[str, Any]:
    totals = await _event_totals(
        session,
        _event_filters(
            rng,
            agent_id,
            scenario_id,
            agent_ids,
            api_key_id,
            call_point_prefix=call_point_prefix,
            include_relay=include_relay,
            provider_key=provider_key,
        ),
    )
    return {
        "requests": await _ok_requests(
            session,
            _request_filters(
                rng,
                agent_id,
                scenario_id,
                agent_ids=agent_ids,
                api_key_id=api_key_id,
                pipeline=pipeline,
                include_relay=include_relay,
                provider_key=provider_key,
            ),
        ),
        "llm_calls": totals["llm_calls"],
        "input_tokens": totals["input_tokens"],
        "output_tokens": totals["output_tokens"],
        "cache_read_tokens": totals["cache_read_tokens"],
        "cache_creation_tokens": totals["cache_creation_tokens"],
        "reasoning_tokens": totals["reasoning_tokens"],
        "total_tokens": totals["total_tokens"],
        "amount": _money(totals["amount_micro"]),
        "currency": settings.usage_currency,
        "fallback_calls": totals["fallback_calls"],
        "missing_usage_calls": totals["missing_usage_calls"],
    }


async def summary(
    session: AsyncSession,
    rng: UsageRange,
    *,
    agent_id: str = "",
    scenario_id: str = "",
    agent_ids: frozenset[str] | None = None,
    api_key_id: str = "",
    pipeline: str = "",
    call_point_prefix: str = "",
    include_relay: bool = False,
    provider_key: str = "",
    budget_kind: str = "",
) -> dict[str, Any]:
    totals = await _totals_payload(
        session,
        rng,
        agent_id,
        scenario_id,
        agent_ids,
        api_key_id,
        pipeline=pipeline,
        call_point_prefix=call_point_prefix,
        include_relay=include_relay,
        provider_key=provider_key,
    )
    span = (rng.end - rng.start).days + 1
    previous_end = rng.start - timedelta(days=1)
    previous = await _totals_payload(
        session,
        UsageRange(previous_end - timedelta(days=span - 1), previous_end, rng.tz),
        agent_id,
        scenario_id,
        agent_ids,
        api_key_id,
        pipeline=pipeline,
        call_point_prefix=call_point_prefix,
        include_relay=include_relay,
        provider_key=provider_key,
    )

    stmt = (
        select(
            LlmUsageEvent.call_point,
            func.count(distinct(LlmUsageEvent.request_id)),
            func.count(LlmUsageEvent.id),
            *_sum_columns(),
        )
        .where(
            *_event_filters(
                rng,
                agent_id,
                scenario_id,
                agent_ids,
                api_key_id,
                call_point_prefix=call_point_prefix,
                include_relay=include_relay,
                provider_key=provider_key,
            )
        )
        .group_by(LlmUsageEvent.call_point)
        .order_by(func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0).desc())
        .limit(20)
    )
    rows = (await session.execute(stmt)).all()
    by_call_point = []
    total_tokens = totals["total_tokens"]
    for row in rows:
        tokens = int(row[8] or 0)
        amount_micro = int(row[9] or 0)
        item = {
            "key": row[0] or "",
            "label": llm_registry.CALL_POINT_LABELS.get(row[0] or "", row[0] or ""),
            "requests": int(row[1] or 0),
            "llm_calls": int(row[2] or 0),
            "input_tokens": int(row[3] or 0),
            "output_tokens": int(row[4] or 0),
            "total_tokens": tokens,
            "amount": _money(amount_micro),
            "share": round(tokens / total_tokens, 6) if total_tokens else 0,
        }
        by_call_point.append(item)

    statuses = await budget_status(session, agent_scope=agent_ids, kind=budget_kind)
    return {
        "range": {"start": rng.start.isoformat(), "end": rng.end.isoformat(), "timezone": rng.tz},
        "totals": totals,
        "previous": previous,
        "by_call_point": by_call_point,
        "budget_alerts": [item for item in statuses if item["threshold_reached"]],
    }


def _bucket_starts(rng: UsageRange, granularity: str) -> list[str]:
    if granularity == "day":
        return [
            (rng.start + timedelta(days=offset)).isoformat()
            for offset in range((rng.end - rng.start).days + 1)
        ]
    if granularity == "week":
        current = rng.start - timedelta(days=rng.start.weekday())
        labels = []
        while current <= rng.end:
            labels.append(current.isoformat())
            current += timedelta(days=7)
        return labels
    labels = []
    year, month = rng.start.year, rng.start.month
    while (year, month) <= (rng.end.year, rng.end.month):
        labels.append(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            year += 1
            month = 1
    return labels


async def timeseries(
    session: AsyncSession,
    rng: UsageRange,
    granularity: str = "day",
    *,
    agent_id: str = "",
    scenario_id: str = "",
    agent_ids: frozenset[str] | None = None,
    api_key_id: str = "",
    pipeline: str = "",
    call_point_prefix: str = "",
    include_relay: bool = False,
    provider_key: str = "",
) -> list[dict[str, Any]]:
    if granularity not in GRANULARITIES:
        raise ServiceError("granularity must be day, week or month", 400)
    if (rng.end - rng.start).days + 1 > MAX_SPAN_DAYS:
        raise ServiceError(f"range must not exceed {MAX_SPAN_DAYS} days", 400)

    column = {
        "day": LlmUsageEvent.stat_date,
        "week": LlmUsageEvent.week_start,
        "month": LlmUsageEvent.stat_month,
    }[granularity]
    stmt = (
        select(
            column,
            func.count(distinct(LlmUsageEvent.request_id)),
            func.count(LlmUsageEvent.id),
            *_sum_columns(),
        )
        .where(
            *_event_filters(
                rng,
                agent_id,
                scenario_id,
                agent_ids,
                api_key_id,
                call_point_prefix=call_point_prefix,
                include_relay=include_relay,
                provider_key=provider_key,
            )
        )
        .group_by(column)
    )
    rows = (await session.execute(stmt)).all()
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row[0].isoformat() if isinstance(row[0], date) else str(row[0])
        buckets[key] = {
            "bucket": key,
            "requests": 0,
            "llm_calls": int(row[2] or 0),
            "input_tokens": int(row[3] or 0),
            "output_tokens": int(row[4] or 0),
            "total_tokens": int(row[8] or 0),
            "amount": _money(int(row[9] or 0)),
        }

    request_column = {
        "day": AgentRequestUsage.stat_date,
        "week": AgentRequestUsage.week_start,
        "month": AgentRequestUsage.stat_month,
    }[granularity]
    request_stmt = (
        select(request_column, func.count())
        .where(
            *_request_filters(
                rng,
                agent_id,
                scenario_id,
                agent_ids=agent_ids,
                api_key_id=api_key_id,
                pipeline=pipeline,
                include_relay=include_relay,
                provider_key=provider_key,
            ),
            AgentRequestUsage.status == "ok",
        )
        .group_by(request_column)
    )
    for key, count in (await session.execute(request_stmt)).all():
        label = key.isoformat() if isinstance(key, date) else str(key)
        if label in buckets:
            buckets[label]["requests"] = int(count or 0)
        else:
            buckets[label] = {
                "bucket": label,
                "requests": int(count or 0),
                "llm_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "amount": 0,
            }

    items = []
    for label in _bucket_starts(rng, granularity):
        items.append(
            buckets.get(
                label,
                {
                    "bucket": label,
                    "requests": 0,
                    "llm_calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "amount": 0,
                },
            )
        )
    return items


async def _names(session: AsyncSession, model: Any, ids: set[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = (
        await session.execute(select(model.id, model.name).where(model.id.in_(ids)))
    ).all()
    return {str(row[0]): str(row[1]) for row in rows}


async def _api_key_names(session: AsyncSession, ids: set[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(ApiKey.id, ApiKey.name, ApiKey.key_prefix).where(ApiKey.id.in_(ids))
        )
    ).all()
    return {
        str(row[0]): f"{row[1]} · {row[2]}" if row[1] else str(row[2] or row[0])
        for row in rows
    }


async def _end_user_labels(session: AsyncSession, keys: set[str]) -> dict[str, str]:
    """Readable labels for the ``user`` dimension.

    Keys are stable end-user ids; external refs are shown for context. Legacy
    rows grouped under a raw external ref simply resolve to themselves.
    """
    if not keys:
        return {}
    rows = (
        await session.execute(
            select(EndUser.id, EndUser.external_ref).where(EndUser.id.in_(keys))
        )
    ).all()
    labels: dict[str, str] = {}
    for user_id, external_ref in rows:
        ref = (external_ref or "").strip()
        labels[str(user_id)] = ref or str(user_id)
    return labels


def _limit_value(limit: int, default: int = 20, maximum: int = 100) -> int:
    if limit <= 0:
        return default
    return min(limit, maximum)


async def breakdown(
    session: AsyncSession,
    rng: UsageRange,
    dimension: str = "agent",
    *,
    limit: int = 20,
    agent_id: str = "",
    scenario_id: str = "",
    agent_ids: frozenset[str] | None = None,
    api_key_id: str = "",
    call_point_prefix: str = "",
    include_relay: bool = False,
    provider_key: str = "",
) -> list[dict[str, Any]]:
    if dimension not in DIMENSIONS:
        raise ServiceError(
            "dimension must be agent, scenario, call_point, model, user or api_key", 400
        )
    limit = _limit_value(limit)
    if dimension == "model":
        key_columns = [LlmUsageEvent.provider_key, LlmUsageEvent.model_name]
        group_columns: list[Any] = key_columns
    elif dimension == "api_key":
        key_columns = [LlmUsageEvent.api_key_id]
        group_columns = key_columns
    else:
        column = {
            "agent": LlmUsageEvent.agent_id,
            "scenario": LlmUsageEvent.scenario_id,
            "call_point": LlmUsageEvent.call_point,
            # Group on the stable end-user id; legacy rows without it fall back
            # to the external ref so historical data keeps its own bucket.
            "user": func.coalesce(
                func.nullif(LlmUsageEvent.end_user_id, ""), LlmUsageEvent.external_user_id
            ),
        }[dimension]
        key_columns = [column]
        group_columns = [column]

    token_sum = func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0)
    stmt = (
        select(
            *key_columns,
            func.count(distinct(LlmUsageEvent.request_id)),
            func.count(LlmUsageEvent.id),
            *_sum_columns(),
        )
        .where(
            *_event_filters(
                rng,
                agent_id,
                scenario_id,
                agent_ids,
                api_key_id,
                call_point_prefix=call_point_prefix,
                include_relay=include_relay,
                provider_key=provider_key,
            )
        )
        .group_by(*group_columns)
        .order_by(token_sum.desc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    offset = len(key_columns)
    totals = []
    for row in rows:
        totals.append(
            {
                "key": "/".join(str(row[index] or "") for index in range(offset)),
                "requests": int(row[offset] or 0),
                "llm_calls": int(row[offset + 1] or 0),
                "input_tokens": int(row[offset + 2] or 0),
                "output_tokens": int(row[offset + 3] or 0),
                "total_tokens": int(row[offset + 7] or 0),
                "amount_micro": int(row[offset + 8] or 0),
            }
        )

    all_tokens = int(
        (
            await session.execute(
                select(func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0)).where(
                    *_event_filters(
                        rng,
                        agent_id,
                        scenario_id,
                        agent_ids,
                        api_key_id,
                        call_point_prefix=call_point_prefix,
                        include_relay=include_relay,
                        provider_key=provider_key,
                    )
                )
            )
        ).scalar_one()
        or 0
    )

    labels: dict[str, str] = {}
    keys = {item["key"] for item in totals if item["key"]}
    if dimension == "agent":
        labels = await _names(session, Agent, keys)
    elif dimension == "scenario":
        labels = await _names(session, AgentScenario, keys)
    elif dimension == "call_point":
        labels = {
            key: llm_registry.CALL_POINT_LABELS.get(key, key)
            for key in keys
            if key
        }
    elif dimension == "api_key":
        labels = await _api_key_names(session, keys)
    elif dimension == "user":
        labels = await _end_user_labels(session, keys)

    items = []
    for item in totals:
        key = item["key"]
        label = labels.get(key) or key
        if dimension == "api_key" and not key:
            label = "未归属"
        items.append(
            {
                "key": key,
                "label": label,
                "requests": item["requests"],
                "llm_calls": item["llm_calls"],
                "input_tokens": item["input_tokens"],
                "output_tokens": item["output_tokens"],
                "total_tokens": item["total_tokens"],
                "amount": _money(item["amount_micro"]),
                "share": round(item["total_tokens"] / all_tokens, 6) if all_tokens else 0,
            }
        )
    return items


def _request_row(row: AgentRequestUsage, names: dict[str, str], scenario_names: dict[str, str]) -> dict[str, Any]:
    return {
        "request_id": row.request_id,
        "session_id": row.session_id,
        "message_id": row.message_id,
        "agent_id": row.agent_id,
        "agent_name": names.get(row.agent_id, ""),
        "scenario_id": row.scenario_id,
        "scenario_name": scenario_names.get(row.scenario_id, ""),
        "external_user_id": row.external_user_id,
        "api_key_id": row.api_key_id,
        "pipeline": row.pipeline,
        "action": row.action,
        "status": row.status,
        "llm_calls": row.llm_calls,
        "fallback_calls": row.fallback_calls,
        "missing_usage_calls": row.missing_usage_calls,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "total_tokens": row.total_tokens,
        "amount": _money(row.amount_micro),
        "currency": row.currency,
        "duration_ms": row.duration_ms,
        "started_at": utc_iso(row.started_at),
        "finished_at": utc_iso(row.finished_at),
    }


async def list_requests(
    session: AsyncSession,
    rng: UsageRange,
    *,
    agent_id: str = "",
    scenario_id: str = "",
    session_id: str = "",
    offset: int = 0,
    limit: int = 20,
    agent_ids: frozenset[str] | None = None,
    api_key_id: str = "",
    status: str = "",
    pipeline: str = "",
    include_relay: bool = False,
    provider_key: str = "",
) -> tuple[list[dict[str, Any]], int]:
    filters = _request_filters(
        rng,
        agent_id,
        scenario_id,
        session_id,
        agent_ids,
        api_key_id,
        status,
        pipeline=pipeline,
        include_relay=include_relay,
        provider_key=provider_key,
    )
    total = int(
        (
            await session.execute(select(func.count()).select_from(AgentRequestUsage).where(*filters))
        ).scalar_one()
        or 0
    )
    stmt = (
        select(AgentRequestUsage)
        .where(*filters)
        .order_by(AgentRequestUsage.started_at.desc())
        .offset(max(0, offset))
        .limit(max(1, min(limit, 100)))
    )
    rows = (await session.execute(stmt)).scalars().all()
    names = await _names(session, Agent, {row.agent_id for row in rows if row.agent_id})
    scenario_names = await _names(
        session, AgentScenario, {row.scenario_id for row in rows if row.scenario_id}
    )
    return [_request_row(row, names, scenario_names) for row in rows], total


def _event_row(row: LlmUsageEvent) -> dict[str, Any]:
    return {
        "call_point": row.call_point,
        "plugin_id": row.plugin_id,
        "provider_key": row.provider_key,
        "model_name": row.model_name,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "reasoning_tokens": row.reasoning_tokens,
        "total_tokens": row.total_tokens,
        "amount": _money(row.amount_micro),
        "usage_missing": row.usage_missing,
        "via_fallback": row.via_fallback,
        "stream": row.stream,
        "status": row.status,
        "error": row.error,
        "latency_ms": row.latency_ms,
        "occurred_at": utc_iso(row.occurred_at),
    }


async def get_request(session: AsyncSession, request_id: str) -> dict[str, Any]:
    row = await session.get(AgentRequestUsage, request_id)
    if row is None:
        raise ServiceError("request not found", 404)
    names = await _names(session, Agent, {row.agent_id} if row.agent_id else set())
    scenario_names = await _names(
        session, AgentScenario, {row.scenario_id} if row.scenario_id else set()
    )
    events = (
        await session.execute(
            select(LlmUsageEvent)
            .where(LlmUsageEvent.request_id == request_id)
            .order_by(LlmUsageEvent.occurred_at.asc(), LlmUsageEvent.id.asc())
        )
    ).scalars().all()
    return {
        "request": _request_row(row, names, scenario_names),
        "events": [_event_row(event) for event in events],
    }


async def session_usage(
    session: AsyncSession, session_id: str, *, message_ids: list[int] | None = None
) -> list[dict[str, Any]]:
    stmt = select(AgentRequestUsage).where(
        AgentRequestUsage.session_id == session_id,
        AgentRequestUsage.message_id.is_not(None),
    )
    if message_ids is not None:
        if not message_ids:
            return []
        stmt = stmt.where(AgentRequestUsage.message_id.in_(message_ids))
    rows = (
        await session.execute(stmt.order_by(AgentRequestUsage.message_id.asc()))
    ).scalars().all()
    return [
        {
            "message_id": row.message_id,
            "request_id": row.request_id,
            "llm_calls": row.llm_calls,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "total_tokens": row.total_tokens,
            "amount": _money(row.amount_micro),
            "status": row.status,
            "action": row.action,
            "pipeline": row.pipeline,
            "duration_ms": row.duration_ms,
            "started_at": utc_iso(row.started_at),
            "finished_at": utc_iso(row.finished_at),
        }
        for row in rows
    ]


async def daily_tokens_for_key(
    session: AsyncSession,
    api_key_id: str,
    day: date | None = None,
    *,
    call_point_prefix: str = "",
    exclude_call_point_prefix: str = "",
) -> int:
    if not api_key_id:
        return 0
    target = day or local_today()
    stmt = select(func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0)).where(
        LlmUsageEvent.api_key_id == api_key_id,
        LlmUsageEvent.stat_date == target,
    )
    if call_point_prefix:
        stmt = stmt.where(
            LlmUsageEvent.call_point.like(f"{call_point_prefix}%")
        )
    if exclude_call_point_prefix:
        stmt = stmt.where(
            ~LlmUsageEvent.call_point.like(f"{exclude_call_point_prefix}%")
        )
    value = (await session.execute(stmt)).scalar_one()
    return int(value or 0)


async def api_key_daily_status(
    session: AsyncSession, day: date | None = None
) -> list[dict[str, Any]]:
    target = day or local_today()
    keys = (
        await session.execute(select(ApiKey).order_by(ApiKey.created_at.desc()))
    ).scalars().all()
    if not keys:
        return []
    rows = (
        await session.execute(
            select(
                LlmUsageEvent.api_key_id,
                LlmUsageEvent.call_point,
                func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
            )
            .where(
                LlmUsageEvent.stat_date == target,
                LlmUsageEvent.api_key_id != "",
            )
            .group_by(LlmUsageEvent.api_key_id, LlmUsageEvent.call_point)
        )
    ).all()
    agent_used: dict[str, int] = {}
    relay_used: dict[str, int] = {}
    for row in rows:
        key_id = str(row[0])
        tokens = int(row[2] or 0)
        if str(row[1] or "").startswith(RELAY_CALL_POINT_PREFIX):
            relay_used[key_id] = relay_used.get(key_id, 0) + tokens
        else:
            agent_used[key_id] = agent_used.get(key_id, 0) + tokens
    items = []
    for key in keys:
        agent_tokens = agent_used.get(key.id, 0)
        relay_tokens = relay_used.get(key.id, 0)
        total = agent_tokens + relay_tokens
        agent_limit = key.agent_daily_token_limit
        relay_limit = key.relay_daily_token_limit
        agent_exceeded = bool(agent_limit) and agent_tokens >= agent_limit
        relay_exceeded = bool(relay_limit) and relay_tokens >= relay_limit
        items.append(
            {
                "api_key_id": key.id,
                "name": key.name,
                "key_prefix": key.key_prefix,
                "is_active": key.is_active,
                "agent_daily_token_limit": agent_limit,
                "relay_daily_token_limit": relay_limit,
                "agent_today_tokens": agent_tokens,
                "relay_today_tokens": relay_tokens,
                "today_tokens": total,
                "agent_ratio": round(agent_tokens / agent_limit, 6) if agent_limit else 0,
                "relay_ratio": round(relay_tokens / relay_limit, 6) if relay_limit else 0,
                "agent_exceeded": agent_exceeded,
                "relay_exceeded": relay_exceeded,
                "exceeded": agent_exceeded or relay_exceeded,
            }
        )
    return items


async def budget_usage(
    session: AsyncSession, budget: TokenBudget, period_key: str
) -> tuple[int, int, int]:
    filters: list[Any] = []
    if budget.scope == "relay":
        # Relay budget covers the whole site's /v1 traffic only.
        filters.append(LlmUsageEvent.call_point.like(f"{RELAY_CALL_POINT_PREFIX}%"))
    else:
        # Agent budgets never include relay traffic.
        filters.append(~LlmUsageEvent.call_point.like(f"{RELAY_CALL_POINT_PREFIX}%"))
        if budget.scope == "agent":
            filters.append(LlmUsageEvent.agent_id == budget.agent_id)
        elif budget.scope == "scenario":
            filters.append(LlmUsageEvent.scenario_id == budget.scenario_id)
    if budget.period == "day":
        filters.append(LlmUsageEvent.stat_date == date.fromisoformat(period_key))
        request_period = AgentRequestUsage.stat_date == date.fromisoformat(period_key)
    else:
        filters.append(LlmUsageEvent.stat_month == period_key)
        request_period = AgentRequestUsage.stat_month == period_key
    used_micro, used_tokens = (
        await session.execute(
            select(
                func.coalesce(func.sum(LlmUsageEvent.amount_micro), 0),
                func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
            ).where(*filters)
        )
    ).one()
    used_micro = int(used_micro or 0)
    used_tokens = int(used_tokens or 0)
    request_filters: list[Any] = [request_period, AgentRequestUsage.status == "ok"]
    if budget.scope == "relay":
        request_filters.append(AgentRequestUsage.pipeline == RELAY_PIPELINE)
    else:
        request_filters.append(AgentRequestUsage.pipeline != RELAY_PIPELINE)
        if budget.scope == "agent":
            request_filters.append(AgentRequestUsage.agent_id == budget.agent_id)
        elif budget.scope == "scenario":
            request_filters.append(AgentRequestUsage.scenario_id == budget.scenario_id)
    requests = int(
        (
            await session.execute(
                select(func.count()).select_from(AgentRequestUsage).where(*request_filters)
            )
        ).scalar_one()
        or 0
    )
    return used_micro, used_tokens, requests


def period_key_for(budget: TokenBudget, today: date | None = None) -> str:
    today = today or local_today()
    return today.isoformat() if budget.period == "day" else f"{today.year:04d}-{today.month:02d}"


def budget_kind_filters(kind: str) -> list[Any]:
    """Separate relay budgets from agent-side (global/agent/scenario) budgets."""
    if kind == "relay":
        return [TokenBudget.scope == "relay"]
    if kind == "agent":
        return [TokenBudget.scope != "relay"]
    return []


async def budget_status(
    session: AsyncSession,
    agent_scope: frozenset[str] | None = None,
    *,
    kind: str = "",
) -> list[dict[str, Any]]:
    budgets = (
        await session.execute(
            select(TokenBudget)
            .where(
                TokenBudget.is_active.is_(True),
                *budget_visibility_filters(agent_scope),
                *budget_kind_filters(kind),
            )
            .order_by(TokenBudget.id.asc())
        )
    ).scalars().all()
    today = local_today()
    items = []
    for budget in budgets:
        period_key = period_key_for(budget, today)
        used_micro, used_tokens, _requests = await budget_usage(session, budget, period_key)
        alerted = (
            await session.execute(
                select(TokenAlert.id).where(
                    TokenAlert.budget_id == budget.id,
                    TokenAlert.period_key == period_key,
                )
            )
        ).first() is not None
        if budget.metric == "tokens":
            used, limit = used_tokens, budget.limit_tokens
        else:
            used, limit = _money(used_micro), _money(budget.limit_micro)
        ratio = round(used / limit, 6) if limit else 0
        items.append(
            {
                "budget_id": budget.id,
                "scope": budget.scope,
                "period": budget.period,
                "period_key": period_key,
                "metric": budget.metric,
                "used": used,
                "used_micro": used_micro,
                "used_tokens": used_tokens,
                "limit": limit,
                "limit_micro": budget.limit_micro,
                "limit_tokens": budget.limit_tokens,
                "ratio": ratio,
                "alerted": alerted,
                "threshold_reached": used >= limit,
            }
        )
    return items


__all__ = [
    "GRANULARITIES",
    "UsageRange",
    "api_key_daily_status",
    "budget_kind_filters",
    "budget_status",
    "budget_usage",
    "budget_visibility_filters",
    "breakdown",
    "daily_tokens_for_key",
    "session_usage",
    "get_request",
    "list_requests",
    "parse_range",
    "period_key_for",
    "summary",
    "timeseries",
]
