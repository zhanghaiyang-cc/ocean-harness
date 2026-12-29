"""Pipeline plugins for the two swappable slots ① and ⑥.

② candidate_selector, ③ planner, ④ executor and ⑤ reviewer are fixed built-in stages.
Every scenario must bind one plugin each for ① and ⑥; these defaults are
auto-bound when a scenario is created.
"""

from __future__ import annotations

from typing import Any

from app.mcp.models import (
    OUTPUT_CHANNEL_ASYNC_TASK,
    OUTPUT_CHANNEL_SSE,
    OUTPUT_CHANNEL_UNIVERSAL,
    PLUGIN_TYPE_GATEKEEPER,
    PLUGIN_TYPE_REPLY_FINALIZER,
    McpToolDefinition,
)
from app.mcp.tools.pipeline_plugin_common import (
    PLUGIN_LOOSE_INPUT_SCHEMA,
    PLUGIN_OUTPUT_SCHEMA,
    create_model_for_stage,
    plugin_payload,
    runtime_refs,
)

PIPELINE_DEFAULT_GATEKEEPER_TOOL = "pipeline_default_gatekeeper"
PIPELINE_DEFAULT_REPLY_FINALIZER_TOOL = "pipeline_default_reply_finalizer"
PIPELINE_DEFAULT_REPLY_FINALIZER_SSE_TOOL = "pipeline_default_reply_finalizer_sse"


async def handle_default_gatekeeper(arguments: dict[str, Any] | None) -> dict[str, Any]:
    refs = runtime_refs(arguments)
    if refs is None:
        return plugin_payload(False, None, "default gatekeeper requires in-process pipeline runtime")
    from app.pipeline.context import GateDecision, gate_decision_to_dict

    return plugin_payload(True, gate_decision_to_dict(GateDecision(hit=False)))


async def _run_default_finalizer(arguments: dict[str, Any] | None, channel: str) -> dict[str, Any]:
    refs = runtime_refs(arguments)
    if refs is None:
        return plugin_payload(False, None, "default finalizer requires in-process pipeline runtime")
    ctx, runtime = refs
    from app.pipeline.context import intents_from_dicts, outcome_to_dict
    from app.pipeline.default_finalizer import AsyncTaskReplyFinalizer, SseReplyFinalizer

    args = arguments or {}
    finalizer_class = SseReplyFinalizer if channel == OUTPUT_CHANNEL_SSE else AsyncTaskReplyFinalizer
    finalizer = finalizer_class(create_model_for_stage(runtime, "reply_finalizer"))
    intents = intents_from_dicts(args.get("intents") if isinstance(args.get("intents"), list) else [])
    executed = intents_from_dicts(
        args.get("executed_intents") if isinstance(args.get("executed_intents"), list) else []
    )
    tool_results = [dict(item) for item in args.get("tool_results") or [] if isinstance(item, dict)]
    outcome = await finalizer.finalize(
        ctx,
        intents,
        tool_results,
        executed_intents=executed,
    )
    return plugin_payload(True, outcome_to_dict(outcome))


async def handle_default_reply_finalizer(arguments: dict[str, Any] | None) -> dict[str, Any]:
    return await _run_default_finalizer(arguments, OUTPUT_CHANNEL_ASYNC_TASK)


async def handle_default_reply_finalizer_sse(arguments: dict[str, Any] | None) -> dict[str, Any]:
    return await _run_default_finalizer(arguments, OUTPUT_CHANNEL_SSE)


PIPELINE_DEFAULT_GATEKEEPER = McpToolDefinition(
    id=PIPELINE_DEFAULT_GATEKEEPER_TOOL,
    title="管道守门员（默认）",
    description=(
        "① 守门员槽位的默认实现：直通。不做任何前置判定，消息原样进入内置的 ②筛选 → ③计划 → ④执行 → ⑤审查；"
        "①⑥ 两个可装配槽位缺一不可。"
    ),
    remark="默认插件：零 LLM、零 IO；输入输出契约见 pipeline/context.py；固定不向模型公开。",
    input_schema=PLUGIN_LOOSE_INPUT_SCHEMA,
    output_schema=PLUGIN_OUTPUT_SCHEMA,
    handler=handle_default_gatekeeper,
    capability_type="handler",
    plugin_type=PLUGIN_TYPE_GATEKEEPER,
    is_pipeline_default=True,
    hidden_from_search=True,
    output_channel=OUTPUT_CHANNEL_UNIVERSAL,
)

PIPELINE_DEFAULT_REPLY_FINALIZER = McpToolDefinition(
    id=PIPELINE_DEFAULT_REPLY_FINALIZER_TOOL,
    title="管道回复收口器（默认·异步任务）",
    description=(
        "⑥ 回复收口器槽位的默认实现之一：按通用规则把意图与工具结果收口为最终回复，"
        "并按段交付到异步任务通道。回复永不为空，插件不持有仓储。"
    ),
    remark="默认插件（异步任务通道）：执行体为 AsyncTaskReplyFinalizer；固定不向模型公开。",
    input_schema=PLUGIN_LOOSE_INPUT_SCHEMA,
    output_schema=PLUGIN_OUTPUT_SCHEMA,
    handler=handle_default_reply_finalizer,
    capability_type="handler",
    plugin_type=PLUGIN_TYPE_REPLY_FINALIZER,
    is_pipeline_default=False,
    hidden_from_search=True,
    output_channel=OUTPUT_CHANNEL_ASYNC_TASK,
)

PIPELINE_DEFAULT_REPLY_FINALIZER_SSE = McpToolDefinition(
    id=PIPELINE_DEFAULT_REPLY_FINALIZER_SSE_TOOL,
    title="管道回复收口器（默认·SSE）",
    description=(
        "⑥ 回复收口器槽位的默认实现之一（槽位默认）：收口规则与异步任务版一致，"
        "默认把全部工具结果汇总成一条回复；仅当计划器声明 reply_mode=separate（多意图）时"
        "按步骤逐段推送到 SSE 长连接，只由骨架同进程直调。"
    ),
    remark="默认插件（SSE 通道、槽位默认）：执行体为 SseReplyFinalizer；固定不向模型公开。",
    input_schema=PLUGIN_LOOSE_INPUT_SCHEMA,
    output_schema=PLUGIN_OUTPUT_SCHEMA,
    handler=handle_default_reply_finalizer_sse,
    capability_type="handler",
    plugin_type=PLUGIN_TYPE_REPLY_FINALIZER,
    is_pipeline_default=True,
    hidden_from_search=True,
    output_channel=OUTPUT_CHANNEL_SSE,
)
