import json
from dataclasses import fields

from app.pipeline.checkpoint import (
    CHECKPOINT_VERSION,
    EXCLUDED_RUNTIME_FIELDS,
    SNAPSHOT_CONTEXT_FIELDS,
    build_checkpoint_state,
)
from app.pipeline.context import (
    ACTION_REPLY,
    IntentItem,
    PipelineContext,
    PipelineOutcome,
    ReplySegment,
    intents_from_dicts,
    outcome_from_dict,
    outcome_to_dict,
    persist_pipeline_pending_state,
    review_output_preview,
    tool_output_preview,
)
from app.pipeline.react_types import ReActState


def _ctx() -> PipelineContext:
    return PipelineContext(
        scenario_id="scn-1",
        agent_id="agent-1",
        session_id="conv-1",
        user_message="hello",
        system_prompt="be nice",
    )


def test_intent_roundtrip() -> None:
    intents = [IntentItem(intent_type="qa", tool_id="knowledge_search", route_action="call_tool")]
    assert intents_from_dicts([item.model_dump() for item in intents]) == intents


def test_outcome_roundtrip_keeps_segments() -> None:
    outcome = PipelineOutcome(
        action=ACTION_REPLY,
        final_reply="普通回复",
        segments=[
            ReplySegment(
                segment_id="seg-0-x",
                intent_type="chat",
                action=ACTION_REPLY,
                reply="普通回复",
            )
        ],
    )
    restored = outcome_from_dict(outcome_to_dict(outcome))
    assert restored.action == ACTION_REPLY
    assert restored.segments[0].segment_id == "seg-0-x"


async def test_pending_state_is_written_once() -> None:
    class FakeRepo:
        def __init__(self) -> None:
            self.calls = []

        async def patch_session_metadata(self, session_id, updates):
            self.calls.append((session_id, updates))

    repo = FakeRepo()
    ctx = _ctx()
    await persist_pipeline_pending_state(
        repo, ctx, PipelineOutcome(pending_input={"tool_id": "x"})
    )
    await persist_pipeline_pending_state(repo, ctx, PipelineOutcome(clear_pending_input=True))
    assert repo.calls == [
        ("conv-1", {"pending_input": {"tool_id": "x"}}),
        ("conv-1", {"pending_input": {}}),
    ]
    assert any(entry["stage"] == "pending_state_persisted" for entry in ctx.route_trace)

def test_tool_output_preview_keeps_short_text() -> None:
    assert tool_output_preview("12:00", 300) == "12:00"


def test_checkpoint_context_fields_partition_dataclass() -> None:
    all_fields = {item.name for item in fields(PipelineContext)}
    # react_state is serialized at the top level of the payload, not under context.
    assert all_fields - {"react_state"} == set(SNAPSHOT_CONTEXT_FIELDS) | set(
        EXCLUDED_RUNTIME_FIELDS
    )
    assert not (set(SNAPSHOT_CONTEXT_FIELDS) & set(EXCLUDED_RUNTIME_FIELDS))


def test_checkpoint_payload_is_json_safe_and_strips_runtime_fields() -> None:
    ctx = _ctx()
    ctx.emit_stream_segment = lambda *_a, **_k: None
    ctx.stage_span_sink = lambda _entry: None
    ctx.memory_task = object()
    ctx.route_trace.append({"stage": "planner"})
    ctx.react_state = ReActState(
        plan=None,
        phase=2,
        replan_count=1,
        status="running",
    )

    state = build_checkpoint_state(ctx)
    text = json.dumps(state, ensure_ascii=False)

    assert state["v"] == CHECKPOINT_VERSION
    assert state["context"]["scenario_id"] == "scn-1"
    assert state["context"]["user_message"] == "hello"
    assert state["react_state"]["phase"] == 2
    assert state["react_state"]["replan_count"] == 1
    for runtime_field in (
        "emit_stream_segment",
        "stage_span_sink",
        "memory_task",
        "route_trace",
        "memory_started_ms",
        "display_enabled",
    ):
        assert runtime_field not in state["context"]
        assert runtime_field not in text
    assert "time_context" in state["context"]
    assert isinstance(state["context"]["time_context"]["tz"], str)


def test_checkpoint_react_state_roundtrips() -> None:
    ctx = _ctx()
    ctx.react_state = ReActState(
        selected_steps=[],
        phase=1,
    )
    ctx.react_state.replan_count = 3
    state = build_checkpoint_state(ctx)

    restored = ReActState.model_validate(state["react_state"])
    assert restored == ctx.react_state


def test_tool_output_preview_marks_window_clip_as_not_missing_data() -> None:
    payload = json.dumps(
        {"data": {"items": [{"name": f"item-{index}"} for index in range(50)]}},
        ensure_ascii=False,
    )
    text = "Contents of https://example.test:\n" + payload
    preview = tool_output_preview(text, 400)
    assert len(preview) < len(text)
    assert "最大列表共 50 条" in preview
    assert "系统窗口" in preview
    assert "不代表工具没有返回数据" in preview


def test_review_output_preview_extracts_page_items_from_json() -> None:
    html = (
        "<html><head><title>百度热搜</title><style>body{color:#333}</style></head><body>"
        + "".join(
            f"<a href='#'>热搜标题第{index}条</a><span>{100 - index}万</span>"
            for index in range(50)
        )
        + "</body></html>"
    )
    payload = json.dumps(
        [{"uuid": "u1", "url": "https://top.baidu.com/board", "content": html}],
        ensure_ascii=False,
    )

    preview = review_output_preview(payload, 500)

    assert "<style" not in preview
    assert "候选条目 50 条" in preview
    assert "热搜标题第0条" in preview
    assert "https://top.baidu.com/board" in preview
    assert "系统窗口" in preview or "证据说明" in preview


def _hot_board_markdown(count: int) -> str:
    parts = ["[HTTP 200 | 正文 90,000 字符]\n来源：https://top.baidu.com/board\n\n# 百度热搜\n"]
    for index in range(1, count + 1):
        title = "咱家潜艇一出场 压迫感就来了" if index == 25 else f"热搜标题第{index}条"
        parts.append(
            f"[{index}](https://www.baidu.com/s?wd=title{index}&sa=fyb_news)\n\n"
            f"{9000000 - index}\n\n热搜指数\n\n{title}\n\n摘要{index} 查看更多>\n"
        )
    return "\n".join(parts)


