"""Request-scoped LLM usage capture, pricing and persistence."""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger

from app.core import deepseek_pricing
from app.core.config import settings
from app.models.usage import AgentRequestUsage, LlmUsageEvent

# Fail fast on an invalid timezone instead of silently bucketing in UTC.
USAGE_TZ = ZoneInfo(settings.usage_timezone)


@dataclass(slots=True)
class UsageMeta:
    call_point: str
    plugin_id: str = ""
    scenario_id: str = ""
    provider_key: str = ""
    model_name: str = ""
    vendor: str = ""
    input_price_micro: int = 0
    output_price_micro: int = 0
    via_fallback: bool = False
    record: bool = True


@dataclass
class UsageDelta:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    reasoning_tokens: int
    total_tokens: int
    usage_missing: bool = False
    stream: bool = False
    status: str = "ok"
    error: str = ""
    latency_ms: int = 0
    input_text: str = ""
    output_text: str = ""
    occurred_at: datetime | None = None


def _get(source: Any, key: str) -> Any:
    if source is None:
        return None
    if isinstance(source, dict):
        return source.get(key)
    return getattr(source, key, None)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _normalize_usage(payload: Any) -> dict[str, int] | None:
    """Normalize LangChain ``usage_metadata`` or OpenAI ``token_usage`` shapes."""
    if not isinstance(payload, dict):
        return None
    input_tokens = _int(payload.get("input_tokens", payload.get("prompt_tokens")))
    output_tokens = _int(payload.get("output_tokens", payload.get("completion_tokens")))
    total_tokens = _int(payload.get("total_tokens"))
    input_details = payload.get("input_token_details") or {}
    output_details = payload.get("output_token_details") or {}
    prompt_details = payload.get("prompt_tokens_details") or {}
    cache_hit_top = _int(payload.get("prompt_cache_hit_tokens"))
    cache_miss_top = _int(payload.get("prompt_cache_miss_tokens"))
    if not input_tokens and (cache_hit_top or cache_miss_top):
        input_tokens = cache_hit_top + cache_miss_top
    cache_read = _int(
        _get(input_details, "cache_read")
        or _get(prompt_details, "cached_tokens")
        or cache_hit_top
    )
    cache_creation = _int(_get(input_details, "cache_creation"))
    reasoning = _int(_get(output_details, "reasoning"))
    if not total_tokens:
        total_tokens = input_tokens + output_tokens
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_creation,
        "reasoning_tokens": reasoning,
        "total_tokens": total_tokens,
    }


def _usage_payload(message: Any) -> dict[str, int] | None:
    meta = _get(message, "usage_metadata")
    normalized = _normalize_usage(meta)
    response_metadata = _get(message, "response_metadata") or {}
    token_usage = _get(response_metadata, "token_usage") or _get(response_metadata, "usage")
    raw = _normalize_usage(token_usage)
    if raw is None:
        return normalized
    if normalized is None:
        return raw
    # DeepSeek reports cache hits as top-level fields that langchain's
    # usage_metadata drops; merge them before pricing.
    if isinstance(token_usage, dict) and (
        "prompt_cache_hit_tokens" in token_usage
        or "prompt_cache_miss_tokens" in token_usage
    ):
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "reasoning_tokens",
            "total_tokens",
        ):
            if raw.get(key):
                normalized[key] = raw[key]
    return normalized


def extract_usage(message: Any) -> UsageDelta:
    payload = _usage_payload(message)
    if payload is None:
        return UsageDelta(0, 0, 0, 0, 0, 0, usage_missing=True)
    return UsageDelta(
        input_tokens=payload["input_tokens"],
        output_tokens=payload["output_tokens"],
        cache_read_tokens=payload["cache_read_tokens"],
        cache_creation_tokens=payload["cache_creation_tokens"],
        reasoning_tokens=payload["reasoning_tokens"],
        total_tokens=payload["total_tokens"],
    )


class UsageAccumulator:
    """Merge usage found across streaming chunks into one delta."""

    def __init__(self) -> None:
        self.chunks = 0
        self.seen_usage = False
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_creation_tokens = 0
        self.reasoning_tokens = 0
        self.total_tokens = 0

    def add(self, chunk: Any) -> None:
        self.chunks += 1
        payload = _usage_payload(chunk)
        if payload is None:
            return
        self.seen_usage = True
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "reasoning_tokens",
            "total_tokens",
        ):
            setattr(self, name, payload[name])

    def finish(self) -> UsageDelta:
        return UsageDelta(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_read_tokens=self.cache_read_tokens,
            cache_creation_tokens=self.cache_creation_tokens,
            reasoning_tokens=self.reasoning_tokens,
            total_tokens=self.total_tokens or (self.input_tokens + self.output_tokens),
            usage_missing=not self.seen_usage,
        )


@dataclass
class RequestScope:
    request_id: str
    agent_id: str = ""
    scenario_id: str = ""
    session_id: str = ""
    external_user_id: str = ""
    end_user_id: str = ""
    api_key_id: str = ""
    device_id: str = ""
    pipeline: str = ""
    action: str = ""
    status: str = "ok"
    error: str = ""
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
    events: list[tuple[UsageMeta, UsageDelta, datetime]] = field(default_factory=list)
    calls: int = 0
    fallback_calls: int = 0
    missing_calls: int = 0
    flushed: bool = False


_scope_var: ContextVar[RequestScope | None] = ContextVar("oh_usage_scope", default=None)


def begin_request_scope(
    *,
    request_id: str,
    agent_id: str = "",
    scenario_id: str = "",
    session_id: str = "",
    external_user_id: str = "",
    end_user_id: str = "",
    api_key_id: str = "",
    device_id: str = "",
    pipeline: str = "",
    action: str = "",
) -> tuple[RequestScope | None, Token | None]:
    if not settings.usage_stats_enabled:
        return None, None
    scope = RequestScope(
        request_id=request_id,
        agent_id=agent_id,
        scenario_id=scenario_id,
        session_id=session_id,
        external_user_id=external_user_id,
        end_user_id=end_user_id,
        api_key_id=api_key_id,
        device_id=device_id,
        pipeline=pipeline,
        action=action,
    )
    return scope, _scope_var.set(scope)


def end_request_scope(token: Token | None) -> None:
    if token is None:
        return
    _scope_var.reset(token)


def current_scope() -> RequestScope | None:
    return _scope_var.get()


def record_call(meta: UsageMeta, delta: UsageDelta) -> None:
    from app.core import request_context

    request_context.note_model(meta.model_name, meta.provider_key)
    request_context.note_usage(
        input_tokens=delta.input_tokens,
        output_tokens=delta.output_tokens,
        total_tokens=_total_tokens(delta),
    )
    scope = current_scope()
    if scope is None or meta.record is False:
        return
    occurred_at = delta.occurred_at or datetime.now(UTC).replace(tzinfo=None)
    if occurred_at.tzinfo is not None:
        occurred_at = occurred_at.astimezone(UTC).replace(tzinfo=None)
    scope.events.append((meta, delta, occurred_at))
    scope.calls += 1
    if meta.via_fallback:
        scope.fallback_calls += 1
    if delta.usage_missing:
        scope.missing_calls += 1


def _priced(
    delta: UsageDelta,
    meta: UsageMeta,
    occurred_at: datetime | None = None,
) -> tuple[int, str, int, int, int]:
    """Return (amount_micro, band, hit_price, miss_price, output_price)."""
    if meta.vendor == "deepseek":
        quote = deepseek_pricing.quote(delta, meta, occurred_at)
        return (
            quote.amount_micro,
            quote.band,
            quote.cache_hit_price_micro,
            quote.cache_miss_price_micro,
            quote.output_price_micro,
        )
    micro = (
        delta.input_tokens * meta.input_price_micro
        + delta.output_tokens * meta.output_price_micro
    )
    return (
        (micro + 500_000) // 1_000_000,
        "",
        0,
        meta.input_price_micro,
        meta.output_price_micro,
    )


def price_micro(
    delta: UsageDelta,
    meta: UsageMeta,
    occurred_at: datetime | None = None,
) -> int:
    return _priced(delta, meta, occurred_at)[0]


def local_buckets(occurred_at_utc: datetime, tz_name: str) -> tuple[date, date, str]:
    aware = occurred_at_utc.replace(tzinfo=UTC) if occurred_at_utc.tzinfo is None else occurred_at_utc
    zone = USAGE_TZ if tz_name == settings.usage_timezone else ZoneInfo(tz_name)
    local = aware.astimezone(zone)
    stat_date = local.date()
    week_start = stat_date - timedelta(days=stat_date.weekday())
    return stat_date, week_start, f"{stat_date.year:04d}-{stat_date.month:02d}"


def _total_tokens(delta: UsageDelta) -> int:
    return delta.total_tokens or (delta.input_tokens + delta.output_tokens)


def usage_payload(scope: RequestScope | None) -> dict[str, Any]:
    if scope is None:
        return {}
    input_tokens = output_tokens = total_tokens = amount_micro = 0
    for meta, delta, occurred in scope.events:
        input_tokens += delta.input_tokens
        output_tokens += delta.output_tokens
        total_tokens += _total_tokens(delta)
        amount_micro += price_micro(delta, meta, occurred)
    return {
        "llm_calls": scope.calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "amount": round(amount_micro / 1_000_000, 6),
        "currency": settings.usage_currency,
        "fallback_calls": scope.fallback_calls,
        "missing_usage_calls": scope.missing_calls,
    }


async def flush_usage(
    session: Any,
    scope: RequestScope | None,
    *,
    message_id: int | None,
    finished_at: datetime,
    duration_ms: int,
) -> AgentRequestUsage | None:
    if scope is None or scope.flushed or not settings.usage_stats_enabled:
        return None
    scope.flushed = True

    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
        "amount_micro": 0,
    }
    events: list[LlmUsageEvent] = []
    for meta, delta, occurred_at in scope.events:
        (
            amount_micro,
            pricing_band,
            cache_hit_price_micro,
            miss_price_micro,
            output_price_micro,
        ) = _priced(delta, meta, occurred_at)
        stat_date, week_start, stat_month = local_buckets(occurred_at, settings.usage_timezone)
        total_tokens = _total_tokens(delta)
        events.append(
            LlmUsageEvent(
                request_id=scope.request_id,
                agent_id=scope.agent_id,
                scenario_id=meta.scenario_id or scope.scenario_id,
                session_id=scope.session_id,
                external_user_id=scope.external_user_id,
                end_user_id=scope.end_user_id,
                api_key_id=scope.api_key_id,
                device_id=scope.device_id,
                call_point=meta.call_point,
                plugin_id=meta.plugin_id,
                provider_key=meta.provider_key,
                model_name=meta.model_name,
                vendor=meta.vendor,
                pricing_band=pricing_band,
                input_tokens=delta.input_tokens,
                output_tokens=delta.output_tokens,
                cache_read_tokens=delta.cache_read_tokens,
                cache_creation_tokens=delta.cache_creation_tokens,
                reasoning_tokens=delta.reasoning_tokens,
                total_tokens=total_tokens,
                input_price_micro=miss_price_micro,
                output_price_micro=output_price_micro,
                cache_hit_price_micro=cache_hit_price_micro,
                amount_micro=amount_micro,
                currency=settings.usage_currency,
                usage_missing=delta.usage_missing,
                via_fallback=meta.via_fallback,
                stream=delta.stream,
                status=delta.status,
                error=(delta.error or "")[:500],
                latency_ms=delta.latency_ms,
                occurred_at=occurred_at,
                stat_date=stat_date,
                week_start=week_start,
                stat_month=stat_month,
                created_at=finished_at,
            )
        )
        totals["input_tokens"] += delta.input_tokens
        totals["output_tokens"] += delta.output_tokens
        totals["cache_read_tokens"] += delta.cache_read_tokens
        totals["cache_creation_tokens"] += delta.cache_creation_tokens
        totals["reasoning_tokens"] += delta.reasoning_tokens
        totals["total_tokens"] += total_tokens
        totals["amount_micro"] += amount_micro

    stat_date, week_start, stat_month = local_buckets(scope.started_at, settings.usage_timezone)
    request_row = AgentRequestUsage(
        request_id=scope.request_id,
        session_id=scope.session_id,
        message_id=message_id,
        agent_id=scope.agent_id,
        scenario_id=scope.scenario_id,
        external_user_id=scope.external_user_id,
        end_user_id=scope.end_user_id,
        api_key_id=scope.api_key_id,
        pipeline=scope.pipeline or "",
        action=scope.action or "",
        status=scope.status or "ok",
        error=(scope.error or "")[:500],
        llm_calls=scope.calls,
        fallback_calls=scope.fallback_calls,
        missing_usage_calls=scope.missing_calls,
        input_tokens=totals["input_tokens"],
        output_tokens=totals["output_tokens"],
        cache_read_tokens=totals["cache_read_tokens"],
        cache_creation_tokens=totals["cache_creation_tokens"],
        reasoning_tokens=totals["reasoning_tokens"],
        total_tokens=totals["total_tokens"],
        amount_micro=totals["amount_micro"],
        currency=settings.usage_currency,
        duration_ms=duration_ms,
        started_at=scope.started_at,
        finished_at=finished_at,
        stat_date=stat_date,
        week_start=week_start,
        stat_month=stat_month,
    )
    if events:
        session.add_all(events)
    session.add(request_row)
    await session.flush()
    logger.debug(
        "[usage] flushed request_id={} calls={} tokens={}",
        scope.request_id,
        scope.calls,
        totals["total_tokens"],
    )
    return request_row


async def flush_scope_safely(
    session: Any,
    scope: RequestScope | None,
    *,
    duration_ms: int,
    message_id: int | None = None,
) -> None:
    """Flush usage without letting statistics failures break the caller."""
    if scope is None or not scope.events:
        return
    try:
        await flush_usage(
            session,
            scope,
            message_id=message_id,
            finished_at=datetime.now(UTC).replace(tzinfo=None),
            duration_ms=duration_ms,
        )
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - statistics are best effort
        await session.rollback()
        logger.warning("[usage] flush failed err={}", str(exc)[:200])
