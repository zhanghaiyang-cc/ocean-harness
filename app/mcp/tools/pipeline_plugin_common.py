"""Helpers shared by pipeline plugin handlers."""

from __future__ import annotations

from typing import Any

from app.pipeline.context import (
    PLUGIN_ARG_KEY_CTX,
    PLUGIN_ARG_KEY_RUNTIME,
    PipelineContext,
    context_from_arguments,
)

PLUGIN_LOOSE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "管道插件接收骨架下发的上下文与运行时参数，入参结构故意保持宽松。",
    "additionalProperties": True,
}
PLUGIN_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "result": {"type": "object"},
        "error": {"type": "string"},
    },
}


def plugin_payload(ok: bool, result: Any = None, error: str = "") -> dict[str, Any]:
    if ok:
        return {"structuredContent": {"ok": True, "result": result, "error": ""}, "isError": False}
    return {"structuredContent": {"ok": False, "result": None, "error": error}, "isError": False}


def runtime_refs(arguments: dict[str, Any] | None) -> tuple[PipelineContext, Any] | None:
    args = arguments or {}
    raw_ctx = args.get(PLUGIN_ARG_KEY_CTX)
    runtime = args.get(PLUGIN_ARG_KEY_RUNTIME)
    if isinstance(raw_ctx, PipelineContext):
        ctx = raw_ctx
    elif args.get("user_message") is not None:
        ctx = context_from_arguments(args)
    else:
        return None
    if not isinstance(runtime, dict):
        return None
    pipeline = runtime.get("runtime")
    if pipeline is None:
        return None
    return ctx, pipeline


def create_model_for_stage(runtime: Any, stage: str) -> Any:
    model_for = getattr(runtime, "model_for", None)
    if callable(model_for):
        return model_for(stage)
    return getattr(runtime, "model_factory", None)
