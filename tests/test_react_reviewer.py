import asyncio
from typing import Any

from app.core.config import settings
from app.pipeline.context import PipelineContext
from app.pipeline.react_reviewer import (
    ReactReviewer,
    review_llm_timeout_seconds,
    rule_review_cannot_complete,
)
from app.pipeline.react_types import (
    CandidateSelection,
    ExecutionPlan,
    PlanStep,
    SelectedStep,
    StepResult,
)


def _ctx() -> PipelineContext:
    return PipelineContext(scenario_id="scn", session_id="conv", user_message="现在几点")


def _plan() -> ExecutionPlan:
    return ExecutionPlan(
        route_action="plan",
        steps=[PlanStep(step_id="s1", tool_id="web_fetch")],
    )


def _selected() -> list[SelectedStep]:
    return [SelectedStep(step_id="s1", action="call_tool", tool_id="web_fetch")]


def _ok_results() -> list[StepResult]:
    return [
        StepResult(
            step_id="s1",
            action="call_tool",
            tool_id="web_fetch",
            status="ok",
            output="12:00",
        )
    ]


def _detail_ctx() -> PipelineContext:
    return PipelineContext(scenario_id="scn", session_id="conv", user_message="第5条")


def _fetch_selection() -> CandidateSelection:
    return CandidateSelection(
        exhaustive=True, tools=[{"name": "web_fetch", "description": "网页抓取"}]
    )


def _detail_results() -> list[StepResult]:
    return [
        StepResult(
            step_id="s1",
            action="task",
            status="ok",
            output=(
                "第5条定位结果：\n"
                "- 详情/搜索链接：https://www.baidu.com/s?wd=x\n"
                "- 摘要：近期中方多位特使... 查看更多>"
            ),
        )
    ]


class FakeStructured:
    def __init__(self, payload: Any, model: "FakeModel") -> None:
        self.payload = payload
        self.model = model

    async def ainvoke(self, messages: Any) -> Any:
        self.model.messages.append(list(messages))
        return self.payload


class FakeModel:
    def __init__(self, payload: Any = None, fail: bool = False) -> None:
        self.payload = payload
        self.fail = fail
        self.calls = 0
        self.messages: list[list[Any]] = []

    def with_structured_output(self, _schema: Any, **_kwargs: Any) -> FakeStructured:
        self.calls += 1
        if self.fail:
            raise RuntimeError("review model unavailable")
        return FakeStructured(self.payload, self)

    async def ainvoke(self, _messages: Any):
        self.calls += 1
        if self.fail:
            raise RuntimeError("review model unavailable")
        raise AssertionError("fallback path is not exercised in this test")


class HangingStructured:
    async def ainvoke(self, _messages: Any) -> Any:
        await asyncio.sleep(60)
        raise AssertionError("unreachable")


class HangingModel:
    def with_structured_output(self, _schema: Any, **_kwargs: Any) -> HangingStructured:
        return HangingStructured()


async def test_rule_failed_step_blocks_without_llm() -> None:
    model = FakeModel()
    reviewer = ReactReviewer(lambda: model)
    results = [
        StepResult(
            step_id="s1",
            action="call_tool",
            tool_id="web_fetch",
            status="failed",
            error_code="tool_failed",
        )
    ]

    verdict = await reviewer.review(_ctx(), _plan(), _selected(), results)

    assert verdict.passed is False
    assert verdict.source == "rules"
    assert [issue.code for issue in verdict.issues] == ["step_failed"]
    assert model.calls == 0


async def test_detail_gap_blocks_before_llm() -> None:
    model = FakeModel()
    reviewer = ReactReviewer(lambda: model)
    ctx = _detail_ctx()
    ctx.react_state.selection = _fetch_selection()

    verdict = await reviewer.review(ctx, _plan(), _selected(), _detail_results())

    assert verdict.passed is False
    assert verdict.source == "rules"
    assert [issue.code for issue in verdict.issues] == ["missing_step"]
    assert verdict.replan_worthwhile is True
    assert "https://www.baidu.com/s?wd=x" in verdict.replan_hint
    assert model.calls == 0


async def test_direct_reply_skips_review() -> None:
    model = FakeModel()
    reviewer = ReactReviewer(lambda: model)
    plan = ExecutionPlan(route_action="direct_reply", reason="chat")

    verdict = await reviewer.review(_ctx(), plan, [], [])

    assert verdict.passed is True
    assert verdict.source == "skipped"
    assert model.calls == 0


async def test_llm_review_failure_degrades_to_pass() -> None:
    reviewer = ReactReviewer(lambda: FakeModel(fail=True))
    ctx = _ctx()

    verdict = await reviewer.review(ctx, _plan(), _selected(), _ok_results())

    assert verdict.passed is True
    assert verdict.source == "degraded"
    assert ctx.react_state.degraded is True


def test_review_timeout_is_capped_at_30_seconds(monkeypatch) -> None:
    monkeypatch.setattr(settings, "react_review_timeout_seconds", 120.0)

    assert review_llm_timeout_seconds() == 30.0


async def test_llm_verdict_maps_issues() -> None:
    model = FakeModel(
        payload={
            "passed": False,
            "issues": [
                {
                    "step_id": "s1",
                    "code": "missing_step",
                    "severity": "blocking",
                    "detail": "缺少最终时间",
                }
            ],
            "missing_steps": ["s1"],
            "replan_hint": "重新调用 web_fetch",
        }
    )
    reviewer = ReactReviewer(lambda: model)

    verdict = await reviewer.review(_ctx(), _plan(), _selected(), _ok_results())

    assert verdict.passed is False
    assert verdict.source == "llm"
    assert verdict.issues[0].code == "missing_step"
    assert verdict.replan_hint == "重新调用 web_fetch"


def test_cannot_complete_rule_requires_reason() -> None:
    verdict = rule_review_cannot_complete(
        ExecutionPlan(route_action="cannot_complete"),
        CandidateSelection(exhaustive=True),
    )

    assert verdict.passed is False
    assert [issue.code for issue in verdict.issues] == ["cannot_complete_reason_missing"]


async def test_skipped_dependency_blocks_without_llm() -> None:
    model = FakeModel()
    reviewer = ReactReviewer(lambda: model)
    results = [
        StepResult(
            step_id="s2",
            action="call_tool",
            tool_id="fetch",
            status="skipped",
            error_code="dependency_failed",
            usable=False,
        )
    ]

    verdict = await reviewer.review(_ctx(), _plan(), _selected(), results)

    assert verdict.passed is False
    assert [issue.code for issue in verdict.issues] == ["step_skipped"]
    assert model.calls == 0


def _hot_board_markdown(count: int = 50) -> str:
    parts = [
        "[HTTP 200 | 正文 18,000 字符]\n来源：https://top.baidu.com/board\n\n百度热搜\n"
    ]
    for index in range(1, count + 1):
        parts.append(
            f"[{index}](https://www.baidu.com/s?wd=title{index}&sa=fyb_news)\n\n"
            f"{9000000 - index}\n\n热搜指数\n\n热搜标题第{index}条\n\n"
            f"摘要{index} " + "正文内容" * 40 + " 查看更多>\n"
        )
    return "\n".join(parts)


