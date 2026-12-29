from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk

from app.pipeline.context import PipelineContext
from app.pipeline.react_executor import ReactExecutor
from app.pipeline.react_types import SelectedStep, StepResult, step_fingerprint

CANDIDATES = [
    {
        "name": "web_fetch",
        "description": "返回当前时间",
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "create_order",
        "description": "创建订单",
        "annotations": {},
    },
]


def _ctx() -> PipelineContext:
    return PipelineContext(scenario_id="scn", session_id="conv", user_message="现在几点")


class FakeRunner:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = data or {
            "status": "success",
            "content": "12:00",
            "structured_content": {"time": "12:00"},
            "error_reason": "",
            "reason": "",
            "duration_ms": 8,
            "retry_count": 0,
        }
        self.prepared = 0
        self.executed = 0
        self.last_intent = None

    async def prepare_step_arguments(self, _ctx, _spec, _intent, **_kwargs):
        self.prepared += 1
        self.last_intent = _intent
        return {"text": "now"}

    async def execute_step(self, _ctx, _spec, _intent, *, arguments=None, **_kwargs):
        self.executed += 1
        return dict(self.data)


class FakeModel:
    def __init__(self, reply: str = "任务完成") -> None:
        self.reply = reply
        self.calls = 0
        self.messages = None

    async def ainvoke(self, _messages):
        self.calls += 1
        self.messages = _messages
        return AIMessage(content=self.reply)


def _executor(runner: FakeRunner, model: FakeModel | None = None) -> ReactExecutor:
    model = model or FakeModel()
    return ReactExecutor(runner, lambda **_kwargs: model)


def _step(step_id: str = "s1", **kwargs: Any) -> SelectedStep:
    data = {"step_id": step_id, "action": "call_tool", "tool_id": "web_fetch"}
    data.update(kwargs)
    return SelectedStep(**data)


async def test_execute_success_maps_ok() -> None:
    runner = FakeRunner()
    results = await _executor(runner).execute(_ctx(), [_step()], CANDIDATES, [])

    assert len(results) == 1
    assert results[0].status == "ok"
    assert results[0].output == "12:00"
    assert results[0].structured_output == {"time": "12:00"}
    assert results[0].fingerprint
    assert runner.executed == 1


async def test_failed_step_maps_failed() -> None:
    runner = FakeRunner(
        {
            "status": "failed",
            "content": "",
            "structured_content": {},
            "error_reason": "tool exploded",
            "reason": "tool exploded",
            "duration_ms": 3,
            "retry_count": 2,
        }
    )
    results = await _executor(runner).execute(_ctx(), [_step()], CANDIDATES, [])

    assert results[0].status == "failed"
    assert results[0].error_code == "tool_failed"
    assert results[0].error == "tool exploded"
    assert results[0].retry_count == 2


async def test_failed_step_carries_structured_error_code() -> None:
    runner = FakeRunner(
        {
            "status": "failed",
            "content": "",
            "structured_content": {"ok": False, "code": "CONFIG_MISSING"},
            "error_reason": "联网搜索尚未配置 API Key",
            "reason": "",
            "duration_ms": 3,
            "retry_count": 0,
        }
    )
    results = await _executor(runner).execute(_ctx(), [_step()], CANDIDATES, [])

    assert results[0].status == "failed"
    assert results[0].error_code == "config_missing"
    assert results[0].structured_output == {"ok": False, "code": "CONFIG_MISSING"}


async def test_success_fingerprint_reused_without_tool_call() -> None:
    fingerprint = step_fingerprint("web_fetch", {"text": "now"})
    prior = [
        StepResult(
            step_id="s0",
            action="call_tool",
            tool_id="web_fetch",
            status="ok",
            fingerprint=fingerprint,
            output="缓存结果",
            structured_output={"cached": True},
        )
    ]
    runner = FakeRunner()
    results = await _executor(runner).execute(_ctx(), [_step()], CANDIDATES, prior)

    assert results[0].status == "ok"
    assert results[0].reused is True
    assert results[0].duration_ms == 0
    assert results[0].output == "缓存结果"
    assert runner.executed == 0


async def test_unusable_result_propagates_and_is_not_reused() -> None:
    fingerprint = step_fingerprint("web_fetch", {"text": "now"})
    prior = [
        StepResult(
            step_id="s0",
            action="call_tool",
            tool_id="web_fetch",
            status="ok",
            usable=False,
            fingerprint=fingerprint,
            output="<error>bad page</error>",
        )
    ]
    runner = FakeRunner(
        {
            "status": "success",
            "usable": False,
            "content": "<error>bad page</error>",
            "structured_content": {"usable": False},
            "error_reason": "",
            "reason": "",
            "duration_ms": 3,
            "retry_count": 0,
            "result_mode": "reference",
        }
    )

    results = await _executor(runner).execute(_ctx(), [_step()], CANDIDATES, prior)

    assert results[0].usable is False
    assert results[0].reused is False
    assert runner.executed == 1


async def test_write_retry_cap_exceeded() -> None:
    ctx = _ctx()
    ctx.react_state.retry_counters["s0"] = 1
    runner = FakeRunner()
    step = _step(tool_id="create_order", retry_of="s0")

    results = await _executor(runner).execute(ctx, [step], CANDIDATES, [])

    assert results[0].status == "failed"
    assert results[0].error_code == "retry_cap_exceeded"
    assert runner.prepared == 0
    assert runner.executed == 0


async def test_task_step_calls_model_once() -> None:
    model = FakeModel("总结如下")
    step = SelectedStep(step_id="s1", action="task", task="总结上文")

    results = await _executor(FakeRunner(), model).execute(_ctx(), [step], CANDIDATES, [])

    assert results[0].status == "ok"
    assert results[0].output == "总结如下"
    assert model.calls == 1


def _tool_result(step_id: str, *, output: str, structured: dict[str, Any]) -> StepResult:
    return StepResult(
        step_id=step_id,
        action="call_tool",
        tool_id="ops_tool_catalog",
        status="ok",
        output=output,
        structured_output=structured,
    )


class _StreamModel(FakeModel):
    def __init__(self, pieces: tuple[str, ...] = ("第一段", "第二段")) -> None:
        super().__init__("".join(pieces))
        self.pieces = pieces

    async def astream(self, _messages):
        for piece in self.pieces:
            yield AIMessageChunk(content=piece)


def _task_step(step_id: str = "s1", **kwargs: Any) -> SelectedStep:
    return SelectedStep(step_id=step_id, action="task", task="汇总上文", **kwargs)




async def test_a2a_step_gets_projection_context() -> None:
    from app.mcp.models import ORIGIN_A2A_AGENT
    from app.mcp.runtime import current_a2a_projection

    observed: list[bool] = []

    class ProjectionRunner(FakeRunner):
        async def execute_step(self, _ctx, _spec, _intent, *, arguments=None, **_kwargs):
            observed.append(current_a2a_projection() is not None)
            return dict(self.data)

    candidates = [
        {
            "name": "a2a_abcd1234",
            "description": "远程助手",
            "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}},
            "annotations": {"origin": ORIGIN_A2A_AGENT, "crossScenario": True},
        }
    ]
    ctx = _ctx()
    sink_entries: list[dict[str, Any]] = []
    ctx.stage_span_sink = sink_entries.append
    runner = ProjectionRunner()
    results = await _executor(runner).execute(
        ctx,
        [_step(tool_id="a2a_abcd1234")],
        candidates,
        [],
    )
    assert results[0].status == "ok"
    assert observed == [True]
    assert current_a2a_projection() is None  # reset after the step

    # A regular (non-a2a) step does not get a projection context.
    observed.clear()
    results = await _executor(runner).execute(_ctx(), [_step()], CANDIDATES, [])
    assert results[0].status == "ok"
    assert observed == [False]
