from typing import Any

import pytest
from langchain_core.messages import AIMessage

from app.pipeline.context import ACTION_REPLY, PipelineContext, ReplySegment
from app.pipeline.orchestrator import HarnessPipeline
from app.pipeline.react_types import (
    ExecutionPlan,
    PlanStep,
    ReviewVerdict,
)

EXT_WEB_SEARCH = "ext_test_web_search"


@pytest.fixture(autouse=True)
async def _ext_search_tool():
    from conftest import ext_row_from_hub, install_ext_definitions
    from fastmcp import FastMCP

    from mcp_hub.registry import register_definitions
    from mcp_hub.search.web_search import WEB_SEARCH

    mcp = FastMCP("ext-fixture")
    register_definitions(mcp, (WEB_SEARCH,))
    tool = (await mcp.list_tools())[0]
    await install_ext_definitions([ext_row_from_hub(tool)])

SLOT_IDS = [
    "pipeline_default_gatekeeper",
    "pipeline_default_reply_finalizer_sse",
]


class FakeScenarioToolService:
    def __init__(self, ids: list[str]) -> None:
        self.ids = ids

    async def list_bound_tool_ids(self, _scenario_id: str) -> list[str]:
        return list(self.ids)


class FakeSessionRepository:
    async def patch_session_metadata(self, _session_id: str, _updates: dict[str, Any]) -> None:
        return None


class FakeStructured:
    def __init__(self, payload: Any, model: "FakeModel", *, plan: bool = False) -> None:
        self.payload = payload
        self.model = model
        self.plan = plan

    async def ainvoke(self, messages: Any) -> Any:
        self.model.structured_messages.append(list(messages))
        if self.plan:
            self.model.plan_calls += 1
        return self.payload


class FakeModel:
    def __init__(
        self,
        plan: Any = None,
        verdict: Any = None,
        reply: str = "最终回答",
        fallback: Any = None,
        plans: list[Any] | None = None,
    ) -> None:
        self.plan = plan
        self.verdict = verdict
        self.reply = reply
        self.fallback = fallback
        self.plans = list(plans or [])
        self.plan_calls = 0
        self.structured_messages: list[list[Any]] = []
        self.invoke_messages: list[list[Any]] = []

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> FakeStructured:
        from app.pipeline.react_types import ExecutionPlan as PlanSchema
        from app.pipeline.react_types import ReviewVerdict as VerdictSchema

        if schema is PlanSchema:
            payload = self.plans.pop(0) if self.plans else self.plan
            return FakeStructured(payload, self, plan=True)
        if schema is VerdictSchema:
            return FakeStructured(self.verdict, self)
        if self.fallback is not None:
            return FakeStructured(self.fallback, self)
        raise AssertionError(f"unexpected structured schema: {schema}")

    async def ainvoke(self, messages: Any) -> AIMessage:
        self.invoke_messages.append(list(messages))
        return AIMessage(content=self.reply)


class FakeExecutor:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def prepare_arguments(self, _spec, **_kwargs) -> dict[str, Any]:
        return {}

    async def execute_with_arguments(self, spec, arguments, *, selected_tool, scenario_id=""):
        self.calls.append({"spec": spec["name"], "arguments": arguments, "tool": selected_tool})
        return {
            "tool_name": spec["name"],
            "description": spec.get("description", ""),
            "status": "success",
            "usable": True,
            "result_mode": "reference",
            "arguments": arguments,
            "content": "工具结果",
            "structured_content": {"ok": True},
            "error_reason": "",
            "reason": "",
        }


async def test_full_pipeline_runs_six_stages_and_emits_segment() -> None:
    executor = FakeExecutor()
    model = FakeModel(
        plan=ExecutionPlan(
            route_action="plan",
            steps=[PlanStep(step_id="s1", tool_id="web_fetch")],
        ),
        verdict=ReviewVerdict(passed=True, source="llm"),
    )
    pipeline = HarnessPipeline(
        scenario_tool_service=FakeScenarioToolService([*SLOT_IDS, "web_fetch"]),
        mcp_tool_executor=executor,
        session_repository=FakeSessionRepository(),
        model_factory=lambda **_kwargs: model,
    )
    emitted: list[ReplySegment] = []

    async def writer(segment: ReplySegment) -> None:
        emitted.append(segment)

    ctx = PipelineContext(
        scenario_id="scn",
        agent_id="agent",
        session_id="conv",
        user_message="what time is it",
        system_prompt="be helpful",
    )
    ctx.emit_stream_segment = writer
    ctx.emit_reply_segment = writer

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert outcome.action == ACTION_REPLY
    assert outcome.final_reply == "最终回答"
    assert outcome.segments_emitted is True
    assert [segment.reply for segment in emitted] == ["最终回答"]
    assert executor.calls[0]["spec"] == "web_fetch"

    stages = [entry["stage"] for entry in ctx.route_trace]
    assert stages[0] == "pipeline_start"
    assert "gatekeeper_plugin" in stages
    assert stages.index("candidate_selector") < stages.index("planner")
    assert "planner" in stages
    assert "tool_selector" in stages
    assert "react_executor" in stages
    assert "reviewer" in stages
    assert "reply_finalizer_plugin" in stages
    assert outcome.runtime_metadata["react"]["status"] == "ok"

FOLLOWUP_HISTORY = [
    {"role": "user", "content": "帮我获取一下今日百度热搜完整榜单"},
    {
        "role": "assistant",
        "content": (
            "13. 坚果脂肪这么高为什么还推荐吃 675.4万\n"
            "14. 司机用锡纸包ETC设备逃费138次 666.1万"
        ),
    },
]


def _followup_ctx() -> PipelineContext:
    ctx = PipelineContext(
        scenario_id="scn",
        agent_id="agent",
        session_id="conv",
        user_message="坚果脂肪这么高为什么还推荐吃",
        system_prompt="be helpful",
    )
    ctx.history_messages = [dict(item) for item in FOLLOWUP_HISTORY]
    return ctx


async def _run_pipeline(model: FakeModel, ctx: PipelineContext) -> tuple[Any, FakeExecutor]:
    executor = FakeExecutor()
    pipeline = HarnessPipeline(
        scenario_tool_service=FakeScenarioToolService([*SLOT_IDS, "web_fetch"]),
        mcp_tool_executor=executor,
        session_repository=FakeSessionRepository(),
        model_factory=lambda **_kwargs: model,
    )
    outcome = await pipeline.run(ctx)
    assert outcome is not None
    return outcome, executor


async def _run_two_tool_pipeline(model: FakeModel) -> Any:
    executor = FakeExecutor()
    pipeline = HarnessPipeline(
        scenario_tool_service=FakeScenarioToolService([*SLOT_IDS, "web_fetch", EXT_WEB_SEARCH]),
        mcp_tool_executor=executor,
        session_repository=FakeSessionRepository(),
        model_factory=lambda **_kwargs: model,
    )
    ctx = PipelineContext(
        scenario_id="scn",
        agent_id="agent",
        session_id="conv",
        user_message="查一下这条热搜的来龙去脉",
        system_prompt="be helpful",
    )
    outcome = await pipeline.run(ctx)
    assert outcome is not None
    return outcome


async def test_followup_detection_triggers_second_plan() -> None:
    model = FakeModel(
        plans=[
            ExecutionPlan(route_action="direct_reply", reason="通用营养学常识问题"),
            ExecutionPlan(
                route_action="plan",
                steps=[PlanStep(step_id="s1", tool_id="web_fetch")],
            ),
        ],
        verdict=ReviewVerdict(passed=True, source="llm"),
    )
    ctx = _followup_ctx()

    outcome, executor = await _run_pipeline(model, ctx)

    assert model.plan_calls == 2
    assert ctx.followup_reference == "13. 坚果脂肪这么高为什么还推荐吃 675.4万"
    assert executor.calls[0]["spec"] == "web_fetch"
    assert outcome.action == ACTION_REPLY
    stages = [entry["stage"] for entry in ctx.route_trace]
    assert "followup_detected" in stages
    assert "planner_followup_retry" in stages
    planner_entry = next(entry for entry in ctx.route_trace if entry["stage"] == "planner")
    assert planner_entry["source"] == "followup_retry"
    assert planner_entry["plan"]["route_action"] == "plan"
    assert any("最近对话" in str(messages[-1].content) for messages in model.invoke_messages)


async def test_support_steps_of_one_question_merge_into_one_reply() -> None:
    model = FakeModel(
        plan=ExecutionPlan(
            route_action="plan",
            steps=[
                PlanStep(step_id="s1", tool_id=EXT_WEB_SEARCH, params={"query": "热搜"}),
                PlanStep(step_id="s2", tool_id="web_fetch", params={"url": "https://a.test"}),
            ],
        ),
        verdict=ReviewVerdict(passed=True, source="llm"),
        reply="汇总回复",
    )

    outcome = await _run_two_tool_pipeline(model)

    assert outcome.runtime_metadata["segment_count"] == 1
    assert [segment.reply for segment in outcome.segments] == ["汇总回复"]


async def test_planner_declared_multi_intent_splits_replies() -> None:
    model = FakeModel(
        plan=ExecutionPlan(
            route_action="plan",
            reply_mode="separate",
            steps=[
                PlanStep(step_id="s1", tool_id=EXT_WEB_SEARCH, params={"query": "北京天气"}),
                PlanStep(step_id="s2", tool_id="web_fetch", params={"url": "https://b.test"}),
            ],
        ),
        verdict=ReviewVerdict(passed=True, source="llm"),
        reply="分段回复",
    )

    outcome = await _run_two_tool_pipeline(model)

    assert outcome.runtime_metadata["segment_count"] == 2
    assert [segment.reply for segment in outcome.segments] == ["分段回复", "分段回复"]
    assert [segment.intent_type for segment in outcome.segments] == ["s1", "s2"]


