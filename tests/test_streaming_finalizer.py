from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk

from app.pipeline.context import (
    IntentItem,
    PipelineContext,
    ReplySegment,
    StreamDelta,
)
from app.pipeline.default_finalizer import (
    AsyncTaskReplyFinalizer,
    SseReplyFinalizer,
)


def _ctx() -> PipelineContext:
    return PipelineContext(
        scenario_id="scn-1",
        session_id="conv-1",
        user_message="你好",
        system_prompt="你是测试助手",
    )


class StreamingModel:
    async def astream(self, _messages: Any):
        for piece in ["你", "好"]:
            yield AIMessageChunk(content=piece)

    async def ainvoke(self, _messages: Any) -> AIMessage:
        raise AssertionError("SSE finalizer must stream instead of ainvoke")


class InvokeModel:
    def __init__(self, reply: str = "整段回复") -> None:
        self.reply = reply
        self.calls = 0

    async def ainvoke(self, _messages: Any) -> AIMessage:
        self.calls += 1
        return AIMessage(content=self.reply)


class CaptureModel:
    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply
        self.messages: list[list[Any]] = []

    async def ainvoke(self, messages: Any) -> AIMessage:
        self.messages.append(list(messages))
        return AIMessage(content=self.reply)


async def test_sse_finalizer_streams_deltas() -> None:
    ctx = _ctx()
    deltas: list[StreamDelta] = []
    segments: list[ReplySegment] = []

    async def on_delta(delta: StreamDelta) -> None:
        deltas.append(delta)

    async def on_segment(segment: ReplySegment) -> None:
        segments.append(segment)

    ctx.emit_stream_delta = on_delta
    ctx.emit_stream_segment = on_segment

    finalizer = SseReplyFinalizer(lambda **_kwargs: StreamingModel())
    outcome = await finalizer.finalize(ctx, [], [])

    assert [delta.text for delta in deltas] == ["你", "好"]
    assert all(delta.index == 0 for delta in deltas)
    assert outcome.final_reply == "你好"
    assert [segment.reply for segment in segments] == ["你好"]
    # Delta 与 message 必须共用同一个分段 id，否则按 id 合并的客户端会渲染两遍。
    assert {delta.segment_id for delta in deltas} == {segments[0].segment_id}


async def test_multi_segment_reply_does_not_interleave_deltas() -> None:
    ctx = _ctx()
    deltas: list[StreamDelta] = []

    async def on_delta(delta: StreamDelta) -> None:
        deltas.append(delta)

    ctx.emit_stream_delta = on_delta
    ctx.emit_stream_segment = None
    intents = [
        IntentItem(
            intent_type="web_fetch",
            tool_id="web_fetch",
            route_action="call_tool",
            separate_reply=True,
        ),
        IntentItem(
            intent_type="qa",
            tool_id="qa_search",
            route_action="call_tool",
            separate_reply=True,
        ),
    ]
    results = [
        {"status": "success", "usable": True, "content": "结果一", "result_mode": "reference"},
        {"status": "success", "usable": True, "content": "结果二", "result_mode": "reference"},
    ]
    finalizer = SseReplyFinalizer(lambda **_kwargs: InvokeModel("汇总回复"))
    outcome = await finalizer.finalize(
        ctx, intents, results, executed_intents=intents
    )

    assert deltas == []
    assert [segment.reply for segment in outcome.segments] == ["汇总回复", "汇总回复"]


async def test_finalizer_prompt_includes_user_context() -> None:
    ctx = _ctx()
    ctx.user_id = "u-1"
    ctx.user_basic_info = {"name": "张三", "city": "杭州"}
    ctx.user_profile = "偏好简洁回答"
    model = CaptureModel()

    outcome = await AsyncTaskReplyFinalizer(lambda **_kwargs: model).finalize(ctx, [], [])

    assert outcome.final_reply == "ok"
    system_message, user_message = model.messages[0]
    assert "用户基本信息" in system_message.content
    assert "用户画像" in user_message.content
    assert "张三" in user_message.content
    assert "偏好简洁回答" in user_message.content


async def test_passthrough_result_is_summarized_when_other_results_exist() -> None:
    """辅助 passthrough 结果不应单独成为一条回复。"""
    ctx = _ctx()
    intents = [
        IntentItem(intent_type="s1", tool_id="web_fetch", route_action="call_tool"),
        IntentItem(intent_type="s2", tool_id="fetch", route_action="call_tool"),
    ]
    results = [
        {
            "step_id": "s1",
            "status": "success",
            "usable": True,
            "content": "现在是 2026年11月4日 09:22（Asia/Shanghai，星期三）",
            "result_mode": "passthrough",
            "round": 0,
            "action": "call_tool",
        },
        {
            "step_id": "s2",
            "status": "success",
            "usable": True,
            "content": "热搜榜内容",
            "result_mode": "reference",
            "round": 0,
            "action": "call_tool",
        },
    ]

    outcome = await AsyncTaskReplyFinalizer(lambda **_kwargs: InvokeModel("汇总回复")).finalize(
        ctx, intents, results, executed_intents=intents
    )

    assert [segment.reply for segment in outcome.segments] == ["汇总回复"]
    assert outcome.runtime_metadata["segment_count"] == 1


async def test_sole_passthrough_result_is_used_verbatim() -> None:
    ctx = _ctx()
    intents = [
        IntentItem(intent_type="s1", tool_id="web_fetch", route_action="call_tool"),
    ]
    results = [
        {
            "step_id": "s1",
            "status": "success",
            "usable": True,
            "content": "现在是 2026年11月4日 09:22",
            "result_mode": "passthrough",
            "round": 0,
            "action": "call_tool",
        },
    ]

    outcome = await AsyncTaskReplyFinalizer(lambda **_kwargs: InvokeModel("不应调用")).finalize(
        ctx, intents, results, executed_intents=intents
    )

    assert [segment.reply for segment in outcome.segments] == ["现在是 2026年11月4日 09:22"]


async def test_failed_step_is_limitation_note_not_segment() -> None:
    ctx = _ctx()
    intents = [
        IntentItem(intent_type="s1", tool_id="web_fetch", route_action="call_tool"),
        IntentItem(intent_type="s2", tool_id="fetch", route_action="call_tool"),
    ]
    results = [
        {
            "step_id": "s1",
            "status": "success",
            "usable": True,
            "content": "结果一",
            "round": 0,
            "action": "call_tool",
        },
        {
            "step_id": "s2",
            "status": "error",
            "usable": False,
            "content": "",
            "reason": "tool_failed",
            "round": 0,
            "action": "call_tool",
        },
    ]
    model = CaptureModel("汇总回复")

    outcome = await AsyncTaskReplyFinalizer(lambda **_kwargs: model).finalize(
        ctx, intents, results, executed_intents=intents
    )

    assert [segment.reply for segment in outcome.segments] == ["汇总回复"]
    human_prompt = model.messages[0][1].content
    assert "以下步骤未获得可用结果" in human_prompt
    assert "s2" in human_prompt


async def test_task_result_is_context_not_segment() -> None:
    ctx = _ctx()
    intents = [
        IntentItem(intent_type="s1", tool_id="web_fetch", route_action="call_tool"),
        IntentItem(intent_type="s2", route_action="call_tool"),
    ]
    results = [
        {
            "step_id": "s1",
            "status": "success",
            "usable": True,
            "content": "抓取结果",
            "round": 0,
            "action": "call_tool",
        },
        {
            "step_id": "s2",
            "status": "success",
            "usable": True,
            "content": "整理后的中间结果",
            "round": 0,
            "action": "task",
        },
    ]
    model = CaptureModel("汇总回复")

    outcome = await AsyncTaskReplyFinalizer(lambda **_kwargs: model).finalize(
        ctx, intents, results, executed_intents=intents
    )

    assert [segment.reply for segment in outcome.segments] == ["汇总回复"]
    human_prompt = model.messages[0][1].content
    assert "抓取结果" in human_prompt
    assert "整理后的中间结果" in human_prompt


