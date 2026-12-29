from __future__ import annotations

import json

import pytest
from open_api_helpers import (
    StubChatService,
)

from app.api.open.events import public_event
from app.core.errors import ServiceError
from app.mcp.registry import MCP_TOOLS
from app.pipeline.display import (
    ReasoningCollector,
    project_step,
)
from app.services.display_config import normalize_display_config


def _assert_camel(value) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            assert "_" not in key, key
            _assert_camel(item)
    elif isinstance(value, list):
        for item in value:
            _assert_camel(item)


def test_display_config_defaults_and_validation() -> None:
    assert normalize_display_config(None, strict=False) == {"enabled": False}
    assert normalize_display_config({}, strict=False) == {"enabled": False}
    assert normalize_display_config({"display": {"enabled": True}}, strict=False) == {
        "enabled": True
    }
    with pytest.raises(ServiceError):
        normalize_display_config({"display": {"enabled": "yes"}}, strict=True)


def test_project_step_drops_sensitive_payload() -> None:
    tool_id = MCP_TOOLS.tools[0].id
    projected = project_step(
        {
            "stage": "react_executor",
            "tool_id": tool_id,
            "status": "ok",
            "duration_ms": 12,
            "elapsed_ms": 30,
            "arguments": {"api_key": "sk-SENTINELKEY123456"},
            "structured_output": {
                "items": [{"content": "RAG_SENTINEL_CONTENT"}]
            },
            "output": "RAG_SENTINEL_CONTENT",
            "task": "RAG_SENTINEL_CONTENT",
            "error": "sk-SENTINELKEY123456",
        }
    )
    assert projected is not None
    blob = json.dumps(projected, ensure_ascii=False)
    assert "SENTINEL" not in blob
    assert projected["tool"] == MCP_TOOLS.get_definition(tool_id).title
    assert projected["result_count"] == 1
    assert projected["display"] is True


def test_reasoning_collector_flushes_and_redacts() -> None:
    events: list[dict] = []
    collector = ReasoningCollector(events.append, enabled=True)
    collector.add("planner", "先规划步骤")
    collector.add("memory_profile_extractor", "后台记忆不应出现")
    collector.add("reply_finalizer", "使用 sk-ABCDEFGHIJKLMNOP 作答")
    collector.flush()
    collector.flush()
    assert len(events) == 2
    assert events[0]["text"] == "先规划步骤"
    assert "sk-ABCDEFGHIJKLMNOP" not in events[1]["text"]
    assert all(item["suppressed"] is False for item in events)


def test_public_event_maps_display_events() -> None:
    step = public_event(
        "step",
        {
            "display": True,
            "stage": "executor",
            "title": "④ 执行器",
            "status": "ok",
            "duration_ms": 12,
            "result_count": 3,
            "arguments": {"api_key": "SENTINEL"},
        },
    )
    assert step is not None
    assert step["display"] is True
    assert step["durationMs"] == 12
    assert "arguments" not in step
    _assert_camel(step)

    thinking = public_event(
        "thinking",
        {"text": "思考", "call_point": "planner", "index": 1, "suppressed": False},
    )
    assert thinking is not None
    _assert_camel(thinking)


class DisplayStubChatService(StubChatService):
    async def execute(self, prepared):
        await self.emit(
            "step",
            {
                "display": True,
                "stage": "planner",
                "title": "③ 计划器",
                "status": "ok",
                "duration_ms": 3,
                "summary": "生成计划：1 步",
                "arguments": {"api_key": "SENTINEL_KEY"},
            },
        )
        await self.emit(
            "thinking",
            {
                "text": "先理解问题",
                "call_point": "planner",
                "stage": "planner",
                "index": 1,
                "suppressed": False,
            },
        )
        await self.emit(
            "step",
            {"stage": "legacy_raw", "arguments": {"api_key": "SENTINEL_RAW"}},
        )
        return await super().execute(prepared)


class RunningDisplayStubChatService(StubChatService):
    async def execute(self, prepared):
        await self.emit(
            "step",
            {
                "display": True,
                "stage": "react_executor",
                "step_key": "react_executor:s1",
                "title": "④ 步骤执行",
                "status": "running",
                "summary": "正在调用「联网搜索」…",
            },
        )
        await self.emit(
            "step",
            {
                "display": True,
                "stage": "react_executor",
                "step_key": "react_executor:s1",
                "title": "④ 步骤执行",
                "status": "ok",
                "duration_ms": 8,
                "summary": "调用「联网搜索」成功，返回 3 条",
            },
        )
        return await super().execute(prepared)




# ---------------------------------------------------------------- T5: a2a projection
from app.mcp.runtime import (  # noqa: E402
    current_a2a_projection,
    use_a2a_projection,
)
from app.pipeline.display import project_step_running  # noqa: E402


def test_a2a_stage_titles_projected() -> None:
    running = project_step_running(
        {"stage": "a2a", "running": True, "step_id": "a2a:run-1",
         "tool": "远程助手", "summary": "正在检索订单"}
    )
    assert running is not None
    assert running["title"] == "④ 远程 Agent"
    assert running["status"] == "running"
    assert running["summary"] == "正在检索订单"

    done = project_step(
        {"stage": "a2a", "status": "ok", "step_id": "a2a:run-1",
         "tool": "远程助手", "duration_ms": 120, "summary": "远程 Agent 执行完成"}
    )
    assert done is not None
    assert done["title"] == "④ 远程 Agent"
    assert done["status"] == "ok"
    assert done["summary"] == "远程 Agent 执行完成"
    assert done["duration_ms"] == 120
    assert done["display"] is True

    thinking = project_step_running(
        {"stage": "a2a_thinking", "running": True, "step_id": "a2a_think:7",
         "summary": "先查订单表"}
    )
    assert thinking is not None
    assert thinking["title"] == "④ 远程思考"
    assert thinking["summary"] == "先查订单表"


def test_a2a_summary_passthrough() -> None:
    # Both terminal and running a2a entries must pass through entry.summary.
    terminal = project_step(
        {"stage": "a2a", "status": "failed", "step_id": "a2a:run-2",
         "summary": "远程 Agent 执行失败"}
    )
    assert terminal is not None
    assert terminal["summary"] == "远程 Agent 执行失败"

    running = project_step_running(
        {"stage": "a2a", "running": True, "step_id": "a2a:run-2", "summary": ""}
    )
    assert running is not None
    assert running["summary"] == "正在执行…"

    # a2a stages are neither hidden nor tool stages.
    from app.pipeline import display

    assert "a2a" not in display._HIDDEN_STAGES
    assert "a2a" not in display._TOOL_STAGES
    assert "a2a_thinking" not in display._HIDDEN_STAGES
    assert "a2a_thinking" not in display._TOOL_STAGES


def test_a2a_projection_contextvar_isolated() -> None:
    assert current_a2a_projection() is None
    captured: list[dict] = []
    with use_a2a_projection(captured.append):
        fn = current_a2a_projection()
        assert fn is not None
        fn({"stage": "a2a", "running": True})
    assert current_a2a_projection() is None
    assert captured == [{"stage": "a2a", "running": True}]

    with use_a2a_projection(None):
        assert current_a2a_projection() is None
    assert current_a2a_projection() is None
