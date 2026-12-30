import json
from typing import Any

from langchain_core.messages import AIMessage

from app.core.config import settings
from app.pipeline.context import ACTION_REPLY, PipelineContext
from app.pipeline.orchestrator import HarnessPipeline, _review_signature
from app.pipeline.react_types import (
    ExecutionPlan,
    PhaseDecision,
    PlanStep,
    ReviewIssue,
    ReviewVerdict,
    StepResult,
)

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


class FakeExecutor:
    def __init__(
        self, fail_steps: set[str] | None = None, *, vary_output: bool = False
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_steps = set(fail_steps or {})
        self.vary_output = vary_output

    async def prepare_arguments(self, _spec, **kwargs) -> dict[str, Any]:
        text = kwargs.get("user_message", "")
        if self.vary_output:
            text = f"{text}-{len(self.calls) + 1}"
        return {"text": text}

    async def execute_with_arguments(self, spec, arguments, *, selected_tool, scenario_id=""):
        self.calls.append({"spec": spec["name"], "arguments": arguments, "tool": selected_tool})
        failed = str(selected_tool.get("reason") or "") in self.fail_steps
        return {
            "tool_name": spec["name"],
            "description": spec.get("description", ""),
            "status": "failed" if failed else "success",
            "usable": not failed,
            "result_mode": "reference",
            "arguments": arguments,
            "content": (
                ""
                if failed
                else f"工具结果-{len(self.calls)}" if self.vary_output else "工具结果"
            ),
            "structured_content": {} if failed else {"ok": True},
            "error_reason": "tool_failed" if failed else "",
            "reason": "",
        }


class FakeStructured:
    def __init__(self, model: "FakeModel", schema: Any) -> None:
        self.model = model
        self.schema = schema

    async def ainvoke(self, _messages: Any) -> Any:
        self.model.structured_messages.append((self.schema, list(_messages)))
        if self.schema is ExecutionPlan:
            return self.model.next_plan()
        if self.schema is ReviewVerdict:
            return self.model.next_verdict()
        if self.schema is PhaseDecision:
            return self.model.next_decision()
        raise AssertionError(f"unexpected structured schema: {self.schema}")


class FakeModel:
    def __init__(
        self,
        plans: list[ExecutionPlan] | None = None,
        verdicts: list[ReviewVerdict] | None = None,
        decisions: list[PhaseDecision] | None = None,
        reply: str = "最终回答",
    ) -> None:
        self.plans = list(plans or [])
        self.verdicts = list(verdicts or [])
        self.decisions = list(decisions or [])
        self.reply = reply
        self.invoke_calls = 0
        self.messages: list[list[Any]] = []
        self.structured_messages: list[tuple[Any, list[Any]]] = []

    def next_plan(self) -> ExecutionPlan:
        if self.plans:
            return self.plans.pop(0)
        return ExecutionPlan(route_action="direct_reply", reason="no_more_plans")

    def next_verdict(self) -> ReviewVerdict:
        if self.verdicts:
            return self.verdicts.pop(0)
        return ReviewVerdict(passed=True)

    def next_decision(self) -> PhaseDecision:
        if self.decisions:
            return self.decisions.pop(0)
        return PhaseDecision(next="done")

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> FakeStructured:
        return FakeStructured(self, schema)

    async def ainvoke(self, _messages: Any) -> AIMessage:
        self.invoke_calls += 1
        self.messages.append(list(_messages))
        return AIMessage(content=self.reply)


def _ctx() -> PipelineContext:
    return PipelineContext(
        scenario_id="scn",
        agent_id="agent",
        session_id="conv",
        user_message="what time is it",
        system_prompt="be helpful",
    )


def _pipeline(model: FakeModel, executor: FakeExecutor | None = None) -> tuple[HarnessPipeline, FakeExecutor]:
    executor = executor or FakeExecutor()
    pipeline = HarnessPipeline(
        scenario_tool_service=FakeScenarioToolService([*SLOT_IDS, "web_fetch"]),
        mcp_tool_executor=executor,
        session_repository=FakeSessionRepository(),
        model_factory=lambda **_kwargs: model,
    )
    return pipeline, executor


def _plan(*steps: tuple[str, str]) -> ExecutionPlan:
    return ExecutionPlan(
        route_action="plan",
        steps=[PlanStep(step_id=step_id, tool_id=tool_id) for step_id, tool_id in steps],
    )


def _fail_verdict(code: str = "answer_mismatch") -> ReviewVerdict:
    return ReviewVerdict(
        passed=False,
        issues=[ReviewIssue(step_id="s1", code=code, detail="答非所问")],
        replan_hint="重新执行 s1",
        source="llm",
    )


async def test_six_stage_one_pass() -> None:
    model = FakeModel(
        plans=[_plan(("s1", "web_fetch"))],
        verdicts=[ReviewVerdict(passed=True, source="llm")],
    )
    pipeline, executor = _pipeline(model)
    ctx = _ctx()

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert outcome.action == ACTION_REPLY
    assert outcome.final_reply == "最终回答"
    assert len(executor.calls) == 1
    stages = [entry["stage"] for entry in ctx.route_trace]
    for stage in (
        "candidate_selector",
        "planner",
        "tool_selector",
        "react_executor",
        "reviewer",
        "reply_finalizer_plugin",
    ):
        assert stage in stages
    assert outcome.runtime_metadata["react"]["status"] == "ok"
    assert outcome.runtime_metadata["react"]["step_success"] == 1


async def test_replan_then_pass() -> None:
    model = FakeModel(
        plans=[_plan(("s1", "web_fetch")), _plan(("s1", "web_fetch"))],
        verdicts=[_fail_verdict(), ReviewVerdict(passed=True, source="llm")],
    )
    pipeline, _executor = _pipeline(model)
    ctx = _ctx()

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert outcome.runtime_metadata["react"]["status"] == "ok"
    assert outcome.runtime_metadata["react"]["replan_count"] == 1
    stages = [entry["stage"] for entry in ctx.route_trace]
    assert "react_replan" in stages
    assert "planner_replan" in stages


async def test_replan_exhausted_falls_into_finalizer() -> None:
    model = FakeModel(
        plans=[_plan(("s1", "web_fetch")) for _ in range(3)],
        verdicts=[
            _fail_verdict("answer_mismatch"),
            _fail_verdict("missing_step"),
            _fail_verdict("wrong_tool"),
        ],
    )
    pipeline, _executor = _pipeline(model, FakeExecutor(vary_output=True))
    ctx = _ctx()

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert outcome.final_reply
    react = outcome.runtime_metadata["react"]
    assert react["status"] == "replan_exhausted"
    assert react["replan_count"] == settings.react_max_replans


async def test_repeated_failure_stalls_before_budget_is_exhausted() -> None:
    model = FakeModel(
        plans=[_plan(("s1", "web_fetch")) for _ in range(3)],
        verdicts=[_fail_verdict() for _ in range(3)],
    )
    pipeline, _executor = _pipeline(model)
    ctx = _ctx()

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert outcome.final_reply
    react = outcome.runtime_metadata["react"]
    assert react["status"] == "stalled"
    assert react["replan_count"] == 1
    assert any(
        entry.get("reason") == "no_new_evidence" for entry in ctx.route_trace
    )


async def test_review_replan_not_worthwhile_stops_immediately() -> None:
    model = FakeModel(
        plans=[_plan(("s1", "web_fetch")), _plan(("s1", "web_fetch"))],
        verdicts=[
            ReviewVerdict(
                passed=False,
                sufficiency="insufficient",
                replan_worthwhile=False,
                issues=[ReviewIssue(step_id="s1", code="missing_step")],
                source="llm",
            )
        ],
    )
    pipeline, _executor = _pipeline(model)
    ctx = _ctx()

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert outcome.final_reply
    react = outcome.runtime_metadata["react"]
    assert react["status"] == "stalled"
    assert react["replan_count"] == 0
    assert "planner_replan" not in [entry["stage"] for entry in ctx.route_trace]


async def test_successful_step_not_reexecuted() -> None:
    model = FakeModel(
        plans=[_plan(("s1", "web_fetch")), _plan(("s1", "web_fetch"))],
        verdicts=[_fail_verdict(), ReviewVerdict(passed=True, source="llm")],
    )
    pipeline, executor = _pipeline(model)
    ctx = _ctx()

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert len(executor.calls) == 1
    step_results = outcome.runtime_metadata["react"]["step_results"]
    assert step_results[0]["reused"] is True


async def test_direct_reply_skips_loop() -> None:
    model = FakeModel(
        plans=[ExecutionPlan(route_action="direct_reply", reason="chat")],
    )
    pipeline, executor = _pipeline(model)
    ctx = _ctx()

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert outcome.final_reply == "最终回答"
    assert executor.calls == []
    stages = [entry["stage"] for entry in ctx.route_trace]
    assert "planner" in stages
    assert "react_executor" not in stages
    assert outcome.runtime_metadata["react"]["status"] == "ok"


def _evidence(tool_id: str, output: str, step_id: str = "s1") -> StepResult:
    return StepResult(
        step_id=step_id, action="call_tool", tool_id=tool_id, status="ok", output=output
    )


async def test_checkpoint_snapshots_follow_loop_boundaries() -> None:
    recorded: list[tuple[str, dict[str, Any]]] = []

    async def sink(kind: str, state: dict[str, Any]) -> None:
        recorded.append((kind, state))

    model = FakeModel(
        plans=[_plan(("s1", "web_fetch")), _plan(("s1", "web_fetch"))],
        verdicts=[_fail_verdict(), ReviewVerdict(passed=True, source="llm")],
    )
    executor = FakeExecutor()
    pipeline = HarnessPipeline(
        scenario_tool_service=FakeScenarioToolService([*SLOT_IDS, "web_fetch"]),
        mcp_tool_executor=executor,
        session_repository=FakeSessionRepository(),
        model_factory=lambda **_kwargs: model,
        checkpoint_sink=sink,
    )
    ctx = _ctx()

    await pipeline.run(ctx)

    kinds = [kind for kind, _state in recorded]
    assert kinds == ["step_merged", "replanned", "step_merged", "terminal"]
    assert recorded[0][1]["react_state"]["step_results"][0]["step_id"] == "s1"
    assert recorded[-1][1]["react_state"]["status"] == "ok"
    assert "emit_stream_segment" not in recorded[0][1]["context"]


async def test_checkpoint_snapshot_skipped_without_sink() -> None:
    model = FakeModel(plans=[_plan(("s1", "web_fetch"))])
    pipeline, _executor = _pipeline(model)
    ctx = _ctx()

    outcome = await pipeline.run(ctx)

    assert outcome is not None
    assert outcome.runtime_metadata["react"]["status"] == "ok"


def test_stall_signature_ignores_rephrased_search_query() -> None:
    page = "x" * 5000
    first = [
        _evidence(
            "bing_search",
            json.dumps(
                {"query": "百度热搜", "results": [{"url": "https://top.baidu.com/board"}]}
            ),
        ),
        _evidence("crawl_webpage", page, step_id="s2"),
    ]
    second = [
        _evidence(
            "bing_search",
            json.dumps(
                {
                    "query": "百度热搜榜 实时",
                    "results": [{"url": "https://top.baidu.com/board"}],
                }
            ),
        ),
        _evidence("crawl_webpage", page, step_id="s2"),
    ]

    assert _review_signature(first) == _review_signature(second)


