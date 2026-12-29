import asyncio
from typing import Any

from app.core.config import settings
from app.core.errors import is_network_error
from app.pipeline.context import IntentItem, PipelineContext
from app.pipeline.tool_runner import ToolRunner

SPEC = {
    "name": "fetch",
    "description": "抓取网页",
    "inputSchema": {
        "type": "object",
        "required": ["url"],
        "properties": {"url": {"type": "string"}},
    },
}


class FailingExecutor:
    def __init__(self, error_reason: str) -> None:
        self.error_reason = error_reason
        self.calls = 0

    async def prepare_arguments(self, spec, **_kwargs):
        return {"url": "https://x"}

    async def execute_with_arguments(self, spec, arguments, *, selected_tool, scenario_id=""):
        self.calls += 1
        return {
            "tool_name": spec["name"],
            "status": "failed",
            "usable": False,
            "result_mode": "reference",
            "arguments": dict(arguments),
            "content": "",
            "structured_content": {},
            "error_reason": self.error_reason,
            "reason": "",
        }


def _ctx() -> PipelineContext:
    return PipelineContext(scenario_id="scn", session_id="conv", user_message="热搜")


def _intent() -> IntentItem:
    return IntentItem(intent_type="s1", tool_id="fetch", route_action="call_tool")


class RecordingExecutor:
    def __init__(self) -> None:
        self.arguments: dict[str, Any] = {}

    async def execute_with_arguments(self, spec, arguments, *, selected_tool, scenario_id=""):
        self.arguments = dict(arguments)
        return {
            "tool_name": spec["name"],
            "status": "success",
            "usable": True,
            "result_mode": "passthrough",
            "arguments": dict(arguments),
            "content": "ok",
            "structured_content": {},
            "error_reason": "",
            "reason": "",
        }


async def test_cross_scenario_tool_is_not_bound_to_current_session() -> None:
    executor = RecordingExecutor()
    runner = ToolRunner(executor, catalog=Any)
    spec = {
        "name": "ops_run_list",
        "description": "运行列表",
        "inputSchema": {
            "type": "object",
            "properties": {
                "period": {"type": "string"},
                "session_id": {"type": "string"},
            },
        },
        "annotations": {"crossScenario": True},
    }

    await runner.execute_step(
        _ctx(),
        spec,
        IntentItem(intent_type="s1", tool_id="ops_run_list", route_action="call_tool"),
        arguments={"period": "all"},
    )

    assert executor.arguments == {"period": "all"}


async def test_normal_tool_still_receives_current_session() -> None:
    executor = RecordingExecutor()
    runner = ToolRunner(executor, catalog=Any)
    spec = {
        "name": "business_tool",
        "description": "业务工具",
        "inputSchema": {
            "type": "object",
            "properties": {
                "period": {"type": "string"},
                "session_id": {"type": "string"},
            },
        },
    }

    await runner.execute_step(
        _ctx(),
        spec,
        IntentItem(intent_type="s1", tool_id="business_tool", route_action="call_tool"),
        arguments={"period": "all"},
    )

    assert executor.arguments == {"period": "all", "session_id": "conv"}


class PrepareRecordingExecutor(RecordingExecutor):
    async def prepare_arguments(self, spec, **_kwargs):
        return {"query": "伤口发痒"}


def test_network_error_vocabulary_covers_chinese_and_truncation() -> None:
    assert is_network_error("连接失败：超时")
    assert is_network_error(
        "peer closed connection without sending complete message body (received 181 bytes)"
    )
    assert not is_network_error("task_empty")


async def test_transport_failure_retries_same_arguments_and_respects_config(monkeypatch) -> None:
    monkeypatch.setattr(settings, "react_tool_execution_retry", 1)
    monkeypatch.setattr(settings, "react_tool_retry_backoff_seconds", 0)
    executor = FailingExecutor("外部 MCP 服务「Fetch」调用失败：连接失败：")
    runner = ToolRunner(executor, catalog=Any)
    ctx = _ctx()

    result = await runner.execute_step(ctx, SPEC, _intent(), arguments={"url": "https://x"})

    assert result["status"] == "failed"
    assert executor.calls == 2
    retries = [entry for entry in ctx.route_trace if entry["stage"] == "tool_runner_retry"]
    assert len(retries) == 1
    assert retries[0]["strategy"] == "same_arguments"


class StructuredFailingExecutor(FailingExecutor):
    def __init__(self, code: str, error_reason: str) -> None:
        super().__init__(error_reason)
        self.code = code

    async def execute_with_arguments(self, spec, arguments, *, selected_tool, scenario_id=""):
        result = await super().execute_with_arguments(
            spec, arguments, selected_tool=selected_tool, scenario_id=scenario_id
        )
        result["structured_content"] = {"ok": False, "code": self.code}
        return result


async def test_non_retryable_error_fails_fast(monkeypatch) -> None:
    monkeypatch.setattr(settings, "react_tool_execution_retry", 3)
    monkeypatch.setattr(settings, "react_tool_retry_backoff_seconds", 0)
    executor = StructuredFailingExecutor(
        "CONFIG_MISSING", "联网搜索尚未配置 API Key：请在管理端「MCP 工具」中配置"
    )
    runner = ToolRunner(executor, catalog=Any)
    ctx = _ctx()

    result = await runner.execute_step(ctx, SPEC, _intent(), arguments={"url": "https://x"})

    assert result["status"] == "failed"
    assert result["retry_count"] == 0
    assert executor.calls == 1
    stages = [entry["stage"] for entry in ctx.route_trace]
    assert "tool_runner_retry" not in stages
    fast_fail = [
        entry for entry in ctx.route_trace if entry["stage"] == "tool_runner_fast_fail"
    ]
    assert len(fast_fail) == 1
    assert fast_fail[0]["error_code"] == "CONFIG_MISSING"
    assert fast_fail[0]["attempts"] == 1


class ProtocolFailingExecutor(FailingExecutor):
    def __init__(self, error_reason: str) -> None:
        super().__init__(error_reason)
        self.prepare_calls = 0

    async def prepare_arguments(self, spec, **_kwargs):
        self.prepare_calls += 1
        return {"url": "https://x"}


async def test_retry_backoff_grows_exponentially_and_caps(monkeypatch) -> None:
    monkeypatch.setattr(settings, "react_tool_execution_retry", 3)
    monkeypatch.setattr(settings, "react_tool_retry_backoff_seconds", 0.5)
    monkeypatch.setattr(settings, "react_tool_retry_backoff_max_seconds", 1.5)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    executor = FailingExecutor("连接失败：")
    runner = ToolRunner(executor, catalog=Any)
    ctx = _ctx()

    result = await runner.execute_step(ctx, SPEC, _intent(), arguments={"url": "https://x"})

    assert result["status"] == "failed"
    assert executor.calls == 4
    assert sleeps == [0.5, 1.0, 1.5]
    retries = [entry for entry in ctx.route_trace if entry["stage"] == "tool_runner_retry"]
    assert [entry["backoff_seconds"] for entry in retries] == [0.5, 1.0, 1.5]


class CapturingPrepareExecutor:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    async def prepare_arguments(self, spec, **kwargs):
        self.kwargs = dict(kwargs)
        return {"url": "https://x"}

    async def execute_with_arguments(self, spec, arguments, *, selected_tool, scenario_id=""):
        return {"status": "success", "content": "", "structured_content": {}, "usable": True}




async def test_a2a_retry_suppressed(monkeypatch) -> None:
    from app.mcp.models import ORIGIN_A2A_AGENT

    executor = FailingExecutor("boom failed")
    runner = ToolRunner(executor, catalog=Any)
    a2a_spec = {
        "name": "a2a_abc",
        "description": "A2A 远程 Agent",
        "inputSchema": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        },
        "annotations": {"origin": ORIGIN_A2A_AGENT, "crossScenario": True},
    }

    result = await runner.execute_step(
        _ctx(),
        a2a_spec,
        IntentItem(intent_type="s1", tool_id="a2a_abc", route_action="call_tool"),
        arguments={"message": "hi"},
    )

    # Retry is suppressed: a single attempt, no re-execution.
    assert executor.calls == 1
    assert result["retry_count"] == 0
    assert result["status"] == "failed"
