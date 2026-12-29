from typing import Any

from langchain_core.messages import AIMessage

from app.core.config import settings
from app.pipeline.context import PipelineContext
from app.pipeline.default_planner import DefaultPlanner, _blocked_tools, _sanitize
from app.pipeline.react_types import (
    CandidateSelection,
    ExecutionPlan,
    PlanStep,
    ReviewIssue,
    ReviewVerdict,
    StepResult,
)

CANDIDATES = [
    {
        "name": "web_fetch",
        "description": "返回当前时间",
        "annotations": {"readOnlyHint": True},
    }
]
SELECTION = CandidateSelection(tools=CANDIDATES, exhaustive=True)


def _ctx() -> PipelineContext:
    return PipelineContext(scenario_id="scn", session_id="conv", user_message="现在几点")


class FakeStructured:
    def __init__(self, model: "CapturingModel", payload: Any) -> None:
        self.model = model
        self.payload = payload

    async def ainvoke(self, messages: Any) -> Any:
        self.model.messages.append(list(messages))
        return self.payload


class CapturingModel:
    def __init__(self, payload: Any = None, raw: str = "", fail: bool = False) -> None:
        self.payload = payload
        self.raw = raw
        self.fail = fail
        self.messages: list[list[Any]] = []

    def with_structured_output(self, _schema: Any, **_kwargs: Any) -> FakeStructured:
        if self.fail:
            raise RuntimeError("structured output unavailable")
        return FakeStructured(self, self.payload)

    async def ainvoke(self, messages: Any) -> AIMessage:
        self.messages.append(list(messages))
        if self.fail:
            raise RuntimeError("model unavailable")
        return AIMessage(content=self.raw)


def _planner(model: CapturingModel) -> DefaultPlanner:
    return DefaultPlanner(lambda: model)


async def test_plan_rejects_unknown_tool() -> None:
    payload = ExecutionPlan(
        route_action="plan",
        steps=[
            PlanStep(step_id="s1", tool_id="missing_tool"),
            PlanStep(step_id="s2", tool_id="web_fetch"),
        ],
    )
    plan = await _planner(CapturingModel(payload=payload)).plan(_ctx(), SELECTION)

    assert [step.step_id for step in plan.steps] == ["s2"]
    assert "missing_tool" in plan.reason


async def test_plan_caps_steps() -> None:
    payload = ExecutionPlan(
        route_action="plan",
        steps=[
            PlanStep(step_id=f"s{index}", tool_id="web_fetch")
            for index in range(1, 11)
        ],
    )
    plan = await _planner(CapturingModel(payload=payload)).plan(_ctx(), SELECTION)

    assert len(plan.steps) == settings.react_max_steps


async def test_plan_empty_becomes_direct_reply() -> None:
    payload = ExecutionPlan(route_action="plan", steps=[], reason="nothing to do")
    plan = await _planner(CapturingModel(payload=payload)).plan(_ctx(), SELECTION)

    assert plan.route_action == "direct_reply"


def test_blocked_tools_bans_config_failures_but_not_param_errors() -> None:
    config_failed = StepResult(
        step_id="s1",
        action="call_tool",
        tool_id="web_fetch",
        status="failed",
        error_code="config_missing",
        error="尚未配置 API Key",
    )
    param_failed = StepResult(
        step_id="s2",
        action="call_tool",
        tool_id="pdd_search_goods",
        status="failed",
        error_code="upstream_bad_param",
        error="参数被上游拒绝",
    )

    blocked = _blocked_tools([config_failed, param_failed])

    assert set(blocked) == {"web_fetch"}


def test_sanitize_drops_blocked_tools() -> None:
    plan = ExecutionPlan(
        route_action="plan",
        steps=[PlanStep(step_id="s1", tool_id="web_fetch")],
    )

    out = _sanitize(
        plan,
        SELECTION,
        failed_step_ids=set(),
        blocked_tools={"web_fetch": "config_missing"},
    )

    assert out.steps == []
    assert out.route_action == "direct_reply"
    assert "blocked tool web_fetch" in out.reason


async def test_replan_blocks_tool_after_non_retryable_failure() -> None:
    payload = ExecutionPlan(
        route_action="plan",
        steps=[PlanStep(step_id="s1", tool_id="web_fetch", retry_of="s1")],
    )
    model = CapturingModel(payload=payload)
    ctx = _ctx()
    ctx.react_state.replan_count = 1
    results = [
        StepResult(
            step_id="s1",
            action="call_tool",
            tool_id="web_fetch",
            status="failed",
            error_code="config_missing",
            error="联网搜索尚未配置 API Key",
        )
    ]
    verdict = ReviewVerdict(
        passed=False,
        issues=[ReviewIssue(step_id="s1", code="step_failed", detail="config_missing")],
        source="rules",
    )

    plan = await _planner(model).replan(
        ctx, ExecutionPlan(route_action="plan", steps=[]), results, verdict, SELECTION
    )

    assert plan is not None
    assert plan.steps == []
    assert plan.route_action == "direct_reply"
    human_prompt = model.messages[-1][1].content
    assert "禁止再次调用" in human_prompt
    assert "config_missing" in human_prompt


async def test_replan_prompt_contains_issues() -> None:
    payload = ExecutionPlan(
        route_action="plan",
        steps=[
            PlanStep(step_id="s2", tool_id="web_fetch", retry_of="s1"),
            PlanStep(step_id="s1", tool_id="missing_tool"),
        ],
    )
    model = CapturingModel(payload=payload)
    planner = _planner(model)
    ctx = _ctx()
    ctx.react_state.replan_count = 1
    results = [
        StepResult(
            step_id="s1",
            action="call_tool",
            tool_id="web_fetch",
            status="failed",
            error_code="tool_failed",
        )
    ]
    verdict = ReviewVerdict(
        passed=False,
        issues=[
            ReviewIssue(
                step_id="s1",
                code="missing_step",
                detail="缺少最终时间结果",
                replan_hint="重新调用 web_fetch",
            )
        ],
        source="llm",
    )

    plan = await planner.replan(
        ctx, ExecutionPlan(route_action="plan", steps=[]), results, verdict, SELECTION
    )

    assert plan is not None
    human_prompt = model.messages[-1][1].content
    assert "missing_step" in human_prompt
    assert "重新调用 web_fetch" in human_prompt
    assert "retry_of" in human_prompt
    assert plan.steps[0].retry_of == "s1"


class SequencedModel(CapturingModel):
    def __init__(self, payloads: list[Any]) -> None:
        super().__init__()
        self.payloads = list(payloads)

    def with_structured_output(self, _schema: Any, **_kwargs: Any) -> FakeStructured:
        return FakeStructured(self, self.payloads.pop(0))


def _complete_fetch_case() -> tuple[ExecutionPlan, list[StepResult]]:
    prior_plan = ExecutionPlan(
        route_action="plan",
        steps=[
            PlanStep(
                step_id="s1",
                tool_id="web_fetch",
                params={"url": "https://top.baidu.com/board", "max_chars": 30000},
            )
        ],
    )
    results = [
        StepResult(
            step_id="s1",
            action="call_tool",
            tool_id="web_fetch",
            status="ok",
            usable=True,
            output="[HTTP 200 | 正文 18,340 字符]\n...",
            structured_output={"truncated": False},
        )
    ]
    return prior_plan, results


def _duplicate_plan(max_chars: int) -> ExecutionPlan:
    return ExecutionPlan(
        route_action="plan",
        steps=[
            PlanStep(
                step_id="s1",
                tool_id="web_fetch",
                retry_of="s1",
                params={"url": "https://top.baidu.com/board", "max_chars": max_chars},
            )
        ],
    )


async def test_planner_failure_degrades_to_direct_reply() -> None:
    planner = _planner(CapturingModel(fail=True))
    ctx = _ctx()

    plan = await planner.plan(ctx, SELECTION)
    assert plan.route_action == "direct_reply"
    assert plan.reason == "planner_failed"

    replan = await planner.replan(
        ctx, ExecutionPlan(), [], ReviewVerdict(passed=False), SELECTION
    )
    assert replan is None


SCHEMA_CANDIDATES = [
    {
        "name": "fetch",
        "description": "抓取网页",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["url"],
            "properties": {
                "url": {"type": "string", "description": "URL to fetch"},
                "max_length": {"type": "integer"},
            },
        },
    }
]
SCHEMA_SELECTION = CandidateSelection(tools=SCHEMA_CANDIDATES, exhaustive=True)


def test_sanitize_cannot_complete_requires_reason() -> None:
    out = _sanitize(
        ExecutionPlan(route_action="cannot_complete"), SELECTION, failed_step_ids=set()
    )

    assert out.route_action == "direct_reply"
    assert out.reason == "planner_missing_cannot_complete_reason"


