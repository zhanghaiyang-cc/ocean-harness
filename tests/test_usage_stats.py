from __future__ import annotations

from datetime import date, datetime

import pytest

from app.core.secret_codec import encrypt_secret
from app.core.usage import local_buckets
from app.models.llm import LlmProvider
from app.models.usage import AgentRequestUsage, LlmUsageEvent
from app.services import usage_stats

OCCURRED = datetime(2026, 10, 30, 2, 0)
STAT_DATE, WEEK_START, STAT_MONTH = local_buckets(OCCURRED, "Asia/Shanghai")


def make_event(
    request_id: str,
    *,
    agent_id: str = "a1",
    scenario_id: str = "s1",
    call_point: str = "intent_router",
    provider_key: str = "p1",
    model_name: str = "m1",
    input_tokens: int = 80,
    output_tokens: int = 20,
    total_tokens: int = 100,
    amount_micro: int = 320,
    status: str = "ok",
    occurred_at: datetime = OCCURRED,
    api_key_id: str = "",
    external_user_id: str = "u1",
    end_user_id: str = "",
) -> LlmUsageEvent:
    stat_date, week_start, stat_month = local_buckets(occurred_at, "Asia/Shanghai")
    return LlmUsageEvent(
        request_id=request_id,
        agent_id=agent_id,
        scenario_id=scenario_id,
        session_id="c1",
        external_user_id=external_user_id,
        end_user_id=end_user_id,
        api_key_id=api_key_id,
        call_point=call_point,
        provider_key=provider_key,
        model_name=model_name,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        input_price_micro=2_000_000,
        output_price_micro=8_000_000,
        amount_micro=amount_micro,
        status=status,
        occurred_at=occurred_at,
        stat_date=stat_date,
        week_start=week_start,
        stat_month=stat_month,
    )


def make_request(
    request_id: str,
    *,
    agent_id: str = "a1",
    scenario_id: str = "s1",
    status: str = "ok",
    total_tokens: int = 100,
    amount_micro: int = 320,
    api_key_id: str = "",
) -> AgentRequestUsage:
    return AgentRequestUsage(
        request_id=request_id,
        session_id="c1",
        message_id=None,
        agent_id=agent_id,
        scenario_id=scenario_id,
        external_user_id="u1",
        api_key_id=api_key_id,
        pipeline="plain_agent",
        action="reply",
        status=status,
        llm_calls=1,
        input_tokens=80,
        output_tokens=20,
        total_tokens=total_tokens,
        amount_micro=amount_micro,
        started_at=OCCURRED,
        finished_at=OCCURRED,
        stat_date=STAT_DATE,
        week_start=WEEK_START,
        stat_month=STAT_MONTH,
    )


async def test_summary_filters_by_agent_and_scenario(session) -> None:
    session.add_all(
        [
            make_event("req-1", agent_id="a1", scenario_id="s1"),
            make_event("req-2", agent_id="a2", scenario_id="s2"),
            make_request("req-1", agent_id="a1", scenario_id="s1"),
            make_request("req-2", agent_id="a2", scenario_id="s2"),
        ]
    )
    await session.commit()
    rng = usage_stats.UsageRange(STAT_DATE, STAT_DATE)

    filtered = await usage_stats.summary(session, rng, agent_id="a1")
    assert filtered["totals"]["requests"] == 1
    assert filtered["totals"]["llm_calls"] == 1
    assert filtered["totals"]["total_tokens"] == 100

    everything = await usage_stats.summary(session, rng)
    assert everything["totals"]["requests"] == 2
    assert everything["totals"]["llm_calls"] == 2
    assert everything["totals"]["total_tokens"] == 200


async def test_breakdown_by_call_point_and_model(session) -> None:
    session.add_all(
        [
            make_event("req-1", call_point="intent_router", total_tokens=100),
            make_event("req-2", call_point="reply_finalizer", total_tokens=300),
            make_event("req-3", call_point="reply_finalizer", total_tokens=600),
        ]
    )
    await session.commit()
    rng = usage_stats.UsageRange(STAT_DATE, STAT_DATE)

    by_point = await usage_stats.breakdown(session, rng, "call_point")
    keys = {item["key"]: item for item in by_point}
    assert set(keys) == {"intent_router", "reply_finalizer"}
    assert keys["reply_finalizer"]["total_tokens"] == 900
    assert pytest.approx(sum(item["share"] for item in by_point)) == 1.0

    by_model = await usage_stats.breakdown(session, rng, "model")
    assert by_model[0]["key"] == "p1/m1"
    assert by_model[0]["label"] == "p1/m1"


async def test_amount_uses_price_snapshot(session) -> None:
    provider = LlmProvider(
        provider_key="p1",
        display_name="P1",
        base_url="https://llm.example.com/v1",
        model_name="m1",
        api_key_cipher=encrypt_secret("sk-test-1234567890"),
        api_key_hint="sk-…",
        input_price_micro=2_000_000,
        output_price_micro=8_000_000,
        is_active=True,
    )
    session.add(provider)
    session.add(make_event("req-1", amount_micro=320))
    await session.commit()
    rng = usage_stats.UsageRange(STAT_DATE, STAT_DATE)

    before = await usage_stats.summary(session, rng)
    assert before["totals"]["amount"] == 0.00032

    provider.input_price_micro = 9_000_000
    provider.output_price_micro = 9_000_000
    await session.commit()

    after = await usage_stats.summary(session, rng)
    assert after["totals"]["amount"] == 0.00032


async def test_timeseries_fills_empty_buckets(session) -> None:
    session.add(make_event("req-1", occurred_at=datetime(2026, 10, 28, 2, 0)))
    await session.commit()

    rng = usage_stats.UsageRange(date(2026, 10, 27), date(2026, 10, 29))
    items = await usage_stats.timeseries(session, rng, "day")
    assert len(items) == 3
    assert [item["bucket"] for item in items] == ["2026-10-27", "2026-10-28", "2026-10-29"]
    assert [item["total_tokens"] for item in items] == [0, 100, 0]


