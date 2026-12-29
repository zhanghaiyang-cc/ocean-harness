"""①⑥ 槽位适配层：活 PipelineContext → 窄 SDK ctx；Verdict → 既有管道 dict 契约。

⑥ 租户插件 = 收口后校验：宿主先跑内置收口器产出 outcome，再交租户 hook；
Reject 直接改写最终回复，不回炉、不触发重规划。
"""

from __future__ import annotations

import time
from typing import Any

from loguru import logger

from app.core.database import SessionLocal
from app.mcp.models import McpToolHandler
from app.mcp.tools.pipeline_plugin_common import (
    create_model_for_stage,
    plugin_payload,
    runtime_refs,
)
from app.pipeline.context import (
    GateDecision,
    PipelineContext,
    PipelineOutcome,
    ReplySegment,
    StreamDelta,
    build_segment_id,
    gate_decision_to_dict,
    intents_from_dicts,
    outcome_to_dict,
)
from app.pipeline.default_finalizer import AsyncTaskReplyFinalizer, SseReplyFinalizer
from app.services.tool_configs import McpToolConfigService
from app.tenant_plugins import executor
from app.tenant_plugins.loader import LoadedPlugin
from app.tenant_plugins.sdk import Pass, PluginContext, Reject, Warn


def _verdict_label(verdict: Any) -> tuple[str, str]:
    if isinstance(verdict, Reject):
        return "reject", verdict.code
    if isinstance(verdict, Warn):
        return "warn", verdict.code
    return "pass", ""


async def _read_secrets(tool_id: str) -> dict:
    try:
        async with SessionLocal() as session:
            return await McpToolConfigService(session).get_values(tool_id)
    except Exception as exc:  # noqa: BLE001 - 配置读取失败按空 dict 降级
        logger.warning("[tenant-plugins] secrets 读取失败 tool={}: {}", tool_id, exc)
        return {}


async def _build_plugin_ctx(
    loaded: LoadedPlugin,
    ctx: PipelineContext,
    *,
    draft_reply: str = "",
    intents: list | None = None,
    tool_results: list | None = None,
) -> PluginContext:
    def log(level: str, msg: str) -> None:
        ctx.trace("tenant_plugin_log", level=str(level), message=str(msg)[:500])

    return PluginContext(
        tenant=ctx.agent_id or loaded.agent_id,
        plugin_id=loaded.plugin_id,
        scenario_id=ctx.scenario_id,
        session_id=ctx.session_id,
        user_id=ctx.user_id,
        user_message=ctx.user_message,
        history_messages=list(ctx.history_messages or []),
        deadline=0.0,
        draft_reply=draft_reply,
        intents=list(intents or []),
        tool_results=list(tool_results or []),
        log=log,
        secrets=await _read_secrets(loaded.tool_id),
    )


def _intercept_segment(ctx: PipelineContext, index: int, code: str, message: str) -> ReplySegment:
    return ReplySegment(
        segment_id=build_segment_id(index, ctx.segment_nonce),
        intent_type="chat",
        action="reply",
        reply=message,
        suggested_reply="",
        tool_names=[],
        runtime_metadata={"source": "tenant_plugin", "code": code},
    )


def make_handler(loaded: LoadedPlugin) -> McpToolHandler:
    if loaded.hook == "gatekeeper":
        return _make_gate_handler(loaded)
    return _make_finalizer_handler(loaded)


def _make_gate_handler(loaded: LoadedPlugin) -> McpToolHandler:
    async def handler(arguments: dict | None) -> dict:
        try:
            refs = runtime_refs(arguments)
            if refs is None:
                return plugin_payload(False, None, "missing pipeline context")
            ctx, _runtime = refs
            ctx.trace_start("tenant_plugin")
            started = time.monotonic()
            plugin_ctx = await _build_plugin_ctx(loaded, ctx)
            verdict = await executor.run_hook(loaded, plugin_ctx)
            if isinstance(verdict, Reject):
                outcome = PipelineOutcome(
                    action="reply",
                    final_reply=verdict.message,
                    runtime_metadata={"rule": verdict.code, "source": "tenant_plugin"},
                )
                decision = GateDecision(hit=True, rule=verdict.code, outcome=outcome)
            else:
                if isinstance(verdict, Warn):
                    ctx.trace(
                        "tenant_plugin_warn", plugin=loaded.tool_id,
                        code=verdict.code, message=verdict.message,
                    )
                decision = GateDecision(hit=False)
            label, code = _verdict_label(verdict)
            ctx.trace(
                "tenant_plugin", plugin=loaded.tool_id, verdict=label,
                code=code, duration_ms=int((time.monotonic() - started) * 1000),
            )
            return plugin_payload(True, gate_decision_to_dict(decision))
        except Exception as exc:  # noqa: BLE001 - 适配层异常交骨架 default 兜底
            logger.warning("[tenant-plugins] gate adapter 异常 {}: {}", loaded.tool_id, exc)
            return plugin_payload(False, None, str(exc))

    return handler


def _make_finalizer_handler(loaded: LoadedPlugin) -> McpToolHandler:
    async def handler(arguments: dict | None) -> dict:
        try:
            refs = runtime_refs(arguments)
            if refs is None:
                return plugin_payload(False, None, "missing pipeline context")
            ctx, runtime = refs
            args = arguments or {}
            ctx.trace_start("tenant_plugin")
            started = time.monotonic()

            channel_sse = ctx.emit_stream_segment is not None
            finalizer_class = SseReplyFinalizer if channel_sse else AsyncTaskReplyFinalizer
            finalizer = finalizer_class(create_model_for_stage(runtime, "reply_finalizer"))
            raw_intents = args.get("intents")
            intents = intents_from_dicts(raw_intents if isinstance(raw_intents, list) else [])
            raw_executed = args.get("executed_intents")
            executed = intents_from_dicts(raw_executed if isinstance(raw_executed, list) else [])
            tool_results = [
                dict(item) for item in args.get("tool_results") or [] if isinstance(item, dict)
            ]

            # SSE 缓冲：三个 emit 回调全部接管，校验通过后才回放
            events: list[tuple[str, Any]] = []
            preview_ids: list[str] = []
            buffered_ids: list[str] = []
            orig_reply = ctx.emit_reply_segment
            orig_stream = ctx.emit_stream_segment
            orig_delta = ctx.emit_stream_delta

            async def buf_reply(segment: ReplySegment) -> None:
                events.append(("segment", segment))
                if segment.segment_id and segment.segment_id not in buffered_ids:
                    buffered_ids.append(segment.segment_id)

            async def buf_stream(segment: ReplySegment) -> None:
                events.append(("stream_segment", segment))
                if segment.segment_id and segment.segment_id not in buffered_ids:
                    buffered_ids.append(segment.segment_id)

            async def buf_delta(delta: StreamDelta) -> None:
                events.append(("delta", delta))
                if delta.segment_id and delta.segment_id not in preview_ids:
                    preview_ids.append(delta.segment_id)
                if delta.segment_id and delta.segment_id not in buffered_ids:
                    buffered_ids.append(delta.segment_id)

            try:
                ctx.emit_reply_segment = buf_reply
                ctx.emit_stream_segment = buf_stream
                ctx.emit_stream_delta = buf_delta
                outcome = await finalizer.finalize(
                    ctx, intents, tool_results, executed_intents=executed
                )
            finally:
                ctx.emit_reply_segment = orig_reply
                ctx.emit_stream_segment = orig_stream
                ctx.emit_stream_delta = orig_delta

            plugin_ctx = await _build_plugin_ctx(
                loaded, ctx,
                draft_reply=outcome.final_reply,
                intents=[item.model_dump() for item in intents],
                tool_results=tool_results,
            )
            verdict = await executor.run_hook(loaded, plugin_ctx)

            if isinstance(verdict, Reject):
                # 丢弃草稿：先关闭客户端预览，再推送单段拦截回复
                if channel_sse and orig_stream is not None:
                    for segment_id in preview_ids:
                        await orig_stream(
                            ReplySegment(
                                segment_id=segment_id,
                                intent_type="chat",
                                action="reply",
                                reply="",
                                runtime_metadata={"source": "tenant_plugin", "closed": True},
                            )
                        )
                intercept = _intercept_segment(
                    ctx, len(buffered_ids), verdict.code, verdict.message
                )
                outcome.final_reply = verdict.message
                outcome.segments = [intercept]
                outcome.runtime_metadata = {
                    **(outcome.runtime_metadata or {}),
                    "tenant_reject": verdict.code,
                }
                outcome.segments_emitted = False
                writer = orig_stream if channel_sse else orig_reply
                if writer is not None:
                    await writer(intercept)
                    outcome.segments_emitted = True
            else:
                if isinstance(verdict, Warn):
                    ctx.trace(
                        "tenant_plugin_warn", plugin=loaded.tool_id,
                        code=verdict.code, message=verdict.message,
                    )
                # 按录制顺序回放：delta 天然先于其所属 segment
                emitted = False
                for kind, item in events:
                    if kind == "delta":
                        if orig_delta is not None:
                            await orig_delta(item)
                    elif kind == "stream_segment":
                        if orig_stream is not None:
                            await orig_stream(item)
                            emitted = True
                    else:
                        if orig_reply is not None:
                            await orig_reply(item)
                            emitted = True
                if events:
                    outcome.segments_emitted = emitted

            label, code = _verdict_label(verdict)
            ctx.trace(
                "tenant_plugin", plugin=loaded.tool_id, verdict=label,
                code=code, duration_ms=int((time.monotonic() - started) * 1000),
            )
            return plugin_payload(True, outcome_to_dict(outcome))
        except Exception as exc:  # noqa: BLE001 - 适配层异常交骨架 default 兜底
            logger.warning("[tenant-plugins] finalizer adapter 异常 {}: {}", loaded.tool_id, exc)
            return plugin_payload(False, None, str(exc))

    return handler