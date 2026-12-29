from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select

from app.core.config import settings
from app.core.database import (
    SessionLocal,
)
from app.models.agent import Agent, AgentScenario
from app.models.end_user import EndUser, EndUserMemory
from app.models.session import ChatSession, Message
from app.services.session_state import (
    StatePatch,
    StepIn,
    empty_state,
    enforce_budget,
    extract_session_state,
    merge_state,
    parse_state,
    render_state_block,
)
from app.services.user_memory import record_candidate_observations


def _sample_state() -> dict[str, Any]:
    return {
        "v": 1,
        "seq": 9,
        "updated_turn": 10457,
        "goal": {"text": "把 B 表导出并清洗成 CSV", "status": "active", "turn": 10440},
        "steps": [
            {
                "id": "s1",
                "text": "确认 B 表字段口径",
                "status": "done",
                "turn": 10440,
                "ref_turn": 10452,
            },
            {
                "id": "s2",
                "text": "导出全量数据",
                "status": "doing",
                "turn": 10445,
                "ref_turn": 10457,
            },
            {
                "id": "s3",
                "text": "清洗后交付",
                "status": "todo",
                "turn": 10445,
                "ref_turn": 10445,
            },
        ],
        "artifacts": [
            {
                "id": "a4",
                "kind": "file",
                "handle": "oss://ocean-harness/sess/xxx/b.csv",
                "note": "原始导出",
                "turn": 10450,
                "ref_turn": 10457,
            }
        ],
        "facts": [
            {"id": "f5", "text": "B 表统计口径按自然月", "turn": 10448, "ref_turn": 10457}
        ],
        "entities": [
            {
                "id": "e6",
                "name": "B 表",
                "value": "ods.order_detail",
                "aliases": ["订单明细", "那个表"],
                "turn": 10440,
                "ref_turn": 10457,
            }
        ],
        "decisions": [
            {
                "id": "d7",
                "text": "导出用全量而非增量",
                "reason": "下游要重算历史",
                "turn": 10450,
                "ref_turn": 10450,
            }
        ],
        "dead_ends": [
            {
                "id": "x8",
                "text": "直接 SELECT * 导出",
                "why": "字段超 200 列，下游解析失败",
                "turn": 10445,
                "ref_turn": 10445,
            }
        ],
        "overrides": [{"id": "o9", "text": "本次先别动 A 表", "turn": 10452}],
    }


async def _make_agent(session, name: str) -> Agent:
    agent = Agent(name=name, system_prompt="")
    session.add(agent)
    await session.flush()
    return agent


async def _make_scenario(session, agent: Agent, name: str) -> AgentScenario:
    scenario = AgentScenario(agent_id=agent.id, name=name)
    session.add(scenario)
    await session.flush()
    return scenario


async def _make_state_session(
    session,
    *,
    user_id: str = "",
    state: dict[str, Any] | None = None,
) -> tuple[ChatSession, Message]:
    agent = await _make_agent(session, f"state-agent-{user_id or 'anon'}")
    scenario = await _make_scenario(session, agent, f"state-scn-{user_id or 'anon'}")
    chat_session = ChatSession(
        agent_id=agent.id,
        scenario_id=scenario.id,
        user_id=user_id or None,
        title="state",
        status="active",
        extra={},
        state_json=state,
    )
    session.add(chat_session)
    await session.flush()
    message = Message(session_id=chat_session.id, role="user", content="把 B 表导出来")
    session.add(message)
    await session.flush()
    return chat_session, message


class FakeExtractModel:
    def __init__(self, patch: Any = None, error: Exception | None = None) -> None:
        self.patch = patch or StatePatch()
        self.error = error
        self.calls = 0
        self.schema: Any = None
        self.method: str | None = None
        self.messages: list[list[Any]] = []

    def with_structured_output(self, schema: Any, **kwargs: Any) -> FakeExtractModel:
        self.schema = schema
        self.method = kwargs.get("method")
        return self

    async def ainvoke(self, messages: Any) -> Any:
        self.calls += 1
        self.messages.append(list(messages))
        if self.error is not None:
            raise self.error
        return self.patch


# ------------------------------------------------------------------ T1 columns / migration


# ------------------------------------------------------------------ T2 render / parse
def test_render_is_byte_identical() -> None:
    state = _sample_state()
    first = render_state_block(state)
    second = render_state_block(json.loads(json.dumps(state)))
    third = render_state_block(parse_state(state))
    assert first == second == third


# ------------------------------------------------------------------ T3 merge
def test_merge_preserves_unmentioned() -> None:
    old = parse_state(_sample_state())
    merged = merge_state(old, StatePatch(), 20000)
    assert [item["id"] for item in merged["steps"]] == ["s1", "s2", "s3"]
    assert merged["goal"]["text"] == "把 B 表导出并清洗成 CSV"
    assert merged["updated_turn"] == 20000


def test_merge_updates_by_id() -> None:
    old = parse_state(_sample_state())
    merged = merge_state(old, StatePatch(steps=[StepIn(id="s1", status="done")]), 20000)
    step = next(item for item in merged["steps"] if item["id"] == "s1")
    assert step["status"] == "done"
    assert step["text"] == "确认 B 表字段口径"


# ------------------------------------------------------------------ T3 budget
def _two_fact_state(first: tuple[int, int], second: tuple[int, int]) -> dict[str, Any]:
    state = empty_state()
    state["facts"] = [
        {"id": "f1", "text": "事实一" * 10, "turn": first[0], "ref_turn": first[1]},
        {"id": "f2", "text": "事实二" * 10, "turn": second[0], "ref_turn": second[1]},
    ]
    return state


def test_evict_keeps_referenced_longest() -> None:
    state = _two_fact_state(first=(1, 9), second=(1, 5))
    full = render_state_block(state)
    trimmed = enforce_budget(state, len(full) - 10)
    ids = [item["id"] for item in trimmed["facts"]]
    assert ids == ["f1"]


# ------------------------------------------------------------------ T4 transcript / extractor


async def test_extractor_swallows_error(session) -> None:
    chat_session, user_message = await _make_state_session(session)
    await session.commit()
    model = FakeExtractModel(error=RuntimeError("boom"))

    await extract_session_state(
        chat_session.id, user_message.id, model_factory=lambda **_kwargs: model
    )

    async with SessionLocal() as fresh:
        stored = await fresh.get(ChatSession, chat_session.id)
        assert stored.state_json is None


# ------------------------------------------------------------------ T7 candidates


async def test_candidate_promotes_at_threshold(prepared_db, monkeypatch) -> None:
    monkeypatch.setattr(settings, "state_candidate_promote_seen", 2)
    async with SessionLocal() as db:
        db.add(EndUser(id="u-cand-promote"))
        await db.commit()

    await record_candidate_observations(
        "u-cand-promote", [{"text": "喜欢咖啡"}], session_id="s1", user_message_id=1
    )
    await record_candidate_observations(
        "u-cand-promote", [{"text": "喜欢咖啡"}], session_id="s1", user_message_id=2
    )

    async with SessionLocal() as db:
        item = (
            await db.execute(
                select(EndUserMemory).where(EndUserMemory.user_id == "u-cand-promote")
            )
        ).scalar_one()
        assert item.status == "active"
        assert item.sort_order == 1
        user = await db.get(EndUser, "u-cand-promote")
        assert "喜欢咖啡" in user.profile


# ------------------------------------------------------------------ T8 deterministic goal closure
def _goal_state(
    status: str = "active", steps: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    state = empty_state()
    state["goal"] = {"text": "查快递到哪了", "status": status, "turn": 1}
    state["steps"] = steps or []
    return state


def _step(step_id: str, status: str) -> dict[str, Any]:
    return {"id": step_id, "text": f"步骤{step_id}", "status": status, "turn": 1, "ref_turn": 0}


# ------------------------------------------------------------------ T9 stale goal suspension
def _pending_goal_state(idle_turns: int = 0, *, status: str = "active") -> dict[str, Any]:
    state = _goal_state(status=status, steps=[_step("s1", "todo")])
    state["goal"]["idle_turns"] = idle_turns
    return state


def test_render_suppresses_stale_goal_and_its_steps() -> None:
    state = _pending_goal_state(idle_turns=settings.state_goal_stale_turns)
    text = render_state_block(state)
    assert "旧任务（已暂停，不要主动提及）" in text
    assert "未完成步骤" not in text
    assert "#s1" not in text
    assert "不要“顺带提一句”" in text


