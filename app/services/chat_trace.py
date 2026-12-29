"""Build the Langfuse trace record for one chat turn and upload it."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, NamedTuple

from loguru import logger

from app.core import langfuse
from app.core.langfuse import TraceObservation, TraceRecord
from app.core.usage import RequestScope

CALL_POINT_STAGES: dict[str, tuple[str, ...]] = {
    "gatekeeper": ("gatekeeper_plugin",),
    "planner": ("planner", "planner_phase", "planner_replan"),
    "planner_replan": ("planner_replan", "planner"),
    "planner_checkpoint": ("planner_checkpoint",),
    "reviewer": ("reviewer",),
    "argument_builder": ("react_executor",),
    "react_task": ("react_task",),
    "reply_finalizer": ("reply_finalizer_plugin", "reply_finalizer_llm"),
    "intent_router": ("intent_router_plugin", "candidate_selector"),
    "plain_agent": ("plain_agent",),
}

TOOL_RUNNER_PARENT_WINDOW_MS = 2000
ARGUMENT_LOOKAHEAD_SECONDS = 5.0

META_KEYS = {"stage", "duration_ms", "elapsed_ms"}


class _StageSpan(NamedTuple):
    observation: TraceObservation
    entry: dict[str, Any]


def build_trace_record(
    *,
    trace_id: str,
    started_at: datetime,
    duration_ms: int,
    request_id: str,
    user_input: str,
    reply: str,
    action: str,
    pipeline: str,
    agent_id: str,
    scenario_id: str,
    session_id: str,
    user_id: str,
    route_trace: list[dict[str, Any]],
    scope: RequestScope | None,
) -> TraceRecord:
    entries = [entry for entry in route_trace or [] if isinstance(entry, dict)]
    pipeline_start = _pipeline_start(started_at, duration_ms, entries)
    finished_at = started_at + timedelta(milliseconds=max(0, duration_ms))

    observations: list[TraceObservation] = []
    stage_spans: list[_StageSpan] = []

    for entry in entries:
        stage = str(entry.get("stage") or "stage")
        elapsed = _int(entry.get("elapsed_ms"))
        if "elapsed_ms" not in entry:
            stage_start, stage_end = started_at, finished_at
        else:
            stage_end = pipeline_start + timedelta(milliseconds=elapsed)
            stage_start = stage_end - timedelta(milliseconds=_int(entry.get("duration_ms")))
        failed = stage == "pipeline_failed" or str(entry.get("status") or "") == "error"
        observation = TraceObservation(
            id="",
            name=stage,
            type="span",
            start_time=stage_start,
            end_time=stage_end,
            input=_stage_input(stage, entry),
            output=_stage_output(stage, entry),
            metadata={
                key: value for key, value in entry.items() if key not in META_KEYS
            },
            level="ERROR" if failed else "DEFAULT",
            status_message=str(entry.get("error") or ""),
        )
        observations.append(observation)
        stage_spans.append(_StageSpan(observation, entry))
        if stage == "tool_runner":
            observations.extend(_tool_spans(entry, observation.id, stage_start, stage_end))

    _attach_stage_parents(stage_spans)
    plugin_stages = _plugin_stages(stage_spans)

    for meta, delta, occurred_at in scope.events if scope is not None else []:
        latency = _int(delta.latency_ms)
        call_point = str(meta.call_point or "llm")
        observations.append(
            TraceObservation(
                id="",
                name=call_point,
                type="generation",
                parent_id=_generation_parent(
                    call_point,
                    meta.plugin_id,
                    occurred_at,
                    latency,
                    stage_spans,
                    plugin_stages,
                ),
                start_time=occurred_at,
                end_time=occurred_at + timedelta(milliseconds=max(0, latency)),
                input=delta.input_text or None,
                output=delta.output_text or None,
                metadata={
                    "call_point": call_point,
                    "plugin_id": meta.plugin_id,
                    "provider_key": meta.provider_key,
                    "model": meta.model_name,
                    "stream": delta.stream,
                    "usage_missing": delta.usage_missing,
                    "via_fallback": meta.via_fallback,
                },
                model=meta.model_name or "",
                usage={
                    "input": delta.input_tokens,
                    "output": delta.output_tokens,
                    "total": delta.total_tokens,
                    "cache_read": delta.cache_read_tokens,
                    "reasoning": delta.reasoning_tokens,
                },
                level="ERROR" if delta.status == "error" else "DEFAULT",
                status_message=delta.error,
            )
        )

    return TraceRecord(
        trace_id=trace_id,
        name="chat_request",
        session_id=session_id,
        user_id=user_id,
        input=user_input,
        output=reply,
        metadata={
            "request_id": request_id,
            "agent_id": agent_id,
            "scenario_id": scenario_id,
            "pipeline": pipeline,
            "action": action,
            "duration_ms": duration_ms,
            "stage_count": len(entries),
        },
        start_time=started_at,
        end_time=finished_at,
        observations=observations,
    )


async def report_chat_trace(**kwargs: Any) -> None:
    client = langfuse.get_client()
    if client is None:
        return
    trace_id = str(kwargs.get("trace_id") or "")
    try:
        record = build_trace_record(**kwargs)
        await client.write(record)
    except Exception as exc:  # noqa: BLE001 - tracing must never break chat
        logger.warning(
            "[langfuse] upload failed trace_id={} err={}", trace_id, str(exc)[:200]
        )


def _pipeline_start(
    started_at: datetime, duration_ms: int, entries: list[dict[str, Any]]
) -> datetime:
    elapsed = [_int(entry.get("elapsed_ms")) for entry in entries if "elapsed_ms" in entry]
    pipeline_total = max(elapsed) if elapsed else duration_ms
    offset = max(0, duration_ms - pipeline_total)
    return started_at + timedelta(milliseconds=offset)


def _attach_stage_parents(stage_spans: list[_StageSpan]) -> None:
    executors = [
        span.observation
        for span in stage_spans
        if span.observation.name == "react_executor"
    ]
    waves = [
        span for span in stage_spans if span.observation.name == "react_executor_wave"
    ]
    for span in stage_spans:
        name = span.observation.name
        if name.startswith("tool_runner"):
            parent = _nearest_stage(
                span.observation, executors, max_distance_ms=TOOL_RUNNER_PARENT_WINDOW_MS
            )
            if parent is not None:
                span.observation.parent_id = parent.id
        elif name in {"react_executor", "react_task"}:
            parent = _wave_parent(span, waves)
            if parent is not None:
                span.observation.parent_id = parent.id


def _nearest_stage(
    target: TraceObservation,
    candidates: list[TraceObservation],
    *,
    max_distance_ms: float,
) -> TraceObservation | None:
    pool = [item for item in candidates if item.id != target.id]
    if not pool:
        return None
    point = _midpoint(target)
    picked = _best_by_time(point, pool)
    if picked is None or _distance_ms(point, picked) > max_distance_ms:
        return None
    return picked


def _wave_parent(span: _StageSpan, waves: list[_StageSpan]) -> TraceObservation | None:
    stage = span.observation
    step_id = str(span.entry.get("step_id") or "")
    phase = str(span.entry.get("phase") or "")
    point = _midpoint(stage)
    eligible: list[TraceObservation] = []
    contained: list[TraceObservation] = []
    for wave_span in waves:
        wave = wave_span.observation
        if wave.id == stage.id:
            continue
        wave_phase = str(wave.metadata.get("phase") or "")
        if phase and wave_phase and wave_phase != phase:
            continue
        step_ids = {str(item) for item in (wave.metadata.get("step_ids") or [])}
        if step_id and step_ids and step_id not in step_ids:
            continue
        eligible.append(wave)
        if _start(wave) <= point <= _end(wave):
            contained.append(wave)
    if contained:
        return min(contained, key=lambda item: (_span_ms(item), -_start(item)))
    return eligible[0] if len(eligible) == 1 else None


def _plugin_stages(stage_spans: list[_StageSpan]) -> dict[str, list[TraceObservation]]:
    index: dict[str, list[TraceObservation]] = {}
    for span in stage_spans:
        plugin = str(span.entry.get("plugin") or "")
        if plugin:
            index.setdefault(plugin, []).append(span.observation)
    return index


def _generation_parent(
    call_point: str,
    plugin_id: str,
    occurred_at: datetime,
    latency_ms: int,
    stage_spans: list[_StageSpan],
    plugin_stages: dict[str, list[TraceObservation]],
) -> str:
    # ``occurred_at`` is stamped before the call is issued, so it is the span start.
    gen_start = occurred_at
    gen_end = occurred_at + timedelta(milliseconds=max(0, latency_ms))
    point = _midpoint_at(gen_start, gen_end)
    if plugin_id and plugin_id in plugin_stages:
        picked = _best_by_time(point, plugin_stages[plugin_id])
        if picked is not None:
            return picked.id
    names = CALL_POINT_STAGES.get(call_point, ())
    candidates = [
        span.observation for span in stage_spans if span.observation.name in names
    ]
    if not candidates and call_point == "argument_builder":
        # Traces produced before the six-stage rollout only carry tool_runner.
        candidates = [
            span.observation for span in stage_spans if span.observation.name == "tool_runner"
        ]
    if not candidates:
        return ""
    if call_point == "argument_builder":
        picked = _argument_builder_stage(gen_start, gen_end, candidates)
    else:
        picked = _best_by_time(point, candidates)
    return picked.id if picked is not None else ""


def _argument_builder_stage(
    gen_start: datetime,
    gen_end: datetime,
    candidates: list[TraceObservation],
) -> TraceObservation | None:
    point = _midpoint_at(gen_start, gen_end)
    containing = [item for item in candidates if _start(item) <= point <= _end(item)]
    if containing:
        return min(containing, key=lambda item: (_span_ms(item), -_start(item)))
    end = gen_end.timestamp()
    upcoming = [item for item in candidates if _start(item) >= end - 0.005]
    if upcoming:
        timed = [item for item in upcoming if _span_ms(item) > 0]
        pool = timed or upcoming
        nearest = min(pool, key=_start)
        if _start(nearest) - end <= ARGUMENT_LOOKAHEAD_SECONDS:
            return nearest
    return min(candidates, key=lambda item: (_distance_ms(point, item), -_start(item)))


def _best_by_time(
    point: float, candidates: list[TraceObservation]
) -> TraceObservation | None:
    if not candidates:
        return None
    containing = [item for item in candidates if _start(item) <= point <= _end(item)]
    if containing:
        return min(containing, key=lambda item: (_span_ms(item), -_start(item)))
    return min(candidates, key=lambda item: (_distance_ms(point, item), -_start(item)))


def _start(item: TraceObservation) -> float:
    return item.start_time.timestamp() if item.start_time else 0.0


def _end(item: TraceObservation) -> float:
    return item.end_time.timestamp() if item.end_time else _start(item)


def _span_ms(item: TraceObservation) -> float:
    return max(0.0, (_end(item) - _start(item)) * 1000)


def _midpoint(item: TraceObservation) -> float:
    return _start(item) + (_end(item) - _start(item)) / 2


def _midpoint_at(start: datetime, end: datetime) -> float:
    first = start.timestamp()
    return first + (end.timestamp() - first) / 2


def _distance_ms(point: float, item: TraceObservation) -> float:
    start, end = _start(item), _end(item)
    if point < start:
        return (start - point) * 1000
    if point > end:
        return (point - end) * 1000
    return 0.0


def _stage_input(stage: str, entry: dict[str, Any]) -> Any:
    if stage == "pipeline_start":
        return entry.get("user_message")
    if stage in {"planner", "planner_replan", "planner_phase"}:
        return entry.get("user_message") or entry.get("issues") or entry.get("phase")
    if stage == "planner_checkpoint":
        return {"phase": entry.get("phase"), "summary": entry.get("summary")}
    if stage == "react_executor_wave":
        return entry.get("step_ids")
    if stage == "react_executor":
        return entry.get("arguments")
    if stage == "tool_runner":
        return entry.get("arguments")
    return None


def _stage_output(stage: str, entry: dict[str, Any]) -> Any:
    if stage in {"planner", "planner_replan", "planner_phase"}:
        return entry.get("plan")
    if stage == "planner_checkpoint":
        return {"next": entry.get("next"), "next_focus": entry.get("next_focus")}
    if stage == "tool_selector":
        return entry.get("steps")
    if stage == "reviewer":
        return {
            "passed": entry.get("passed"),
            "sufficiency": entry.get("sufficiency"),
            "caveats": entry.get("caveats"),
            "replan_worthwhile": entry.get("replan_worthwhile"),
            "issues": entry.get("issues"),
        }
    if stage == "react_executor":
        return entry.get("output") or entry.get("structured_output")
    if stage == "tool_runner":
        return entry.get("output") or entry.get("structured_output")
    if stage in {"intent_router", "intent_router_plugin", "intent_router_default"}:
        return entry.get("intents")
    if stage == "candidate_selector":
        return {
            "tool_ids": entry.get("tool_ids"),
            "exhaustive": entry.get("exhaustive"),
            "dropped_tools": entry.get("dropped_tools"),
            "reason": entry.get("reason"),
        }
    return None


def _tool_spans(
    entry: dict[str, Any], parent_id: str, stage_start: datetime, stage_end: datetime
) -> list[TraceObservation]:
    executed = entry.get("executed")
    names: list[str] = []
    if isinstance(executed, str) and executed:
        names = [executed]
    elif isinstance(executed, list):
        names = [str(item) for item in executed if item]
    if not names:
        return []
    batch = bool(entry.get("batch_mode"))
    spans: list[TraceObservation] = []
    for name in names:
        spans.append(
            TraceObservation(
                id="",
                name=f"tool:{name}",
                type="span",
                parent_id=parent_id,
                start_time=stage_start,
                end_time=stage_end,
                input=entry.get("arguments"),
                output=entry.get("output") or entry.get("structured_output"),
                metadata={
                    "tool": name,
                    "intent_type": entry.get("intent_type"),
                    "intent_types": entry.get("intent_types"),
                    "status": entry.get("status"),
                    "reason": entry.get("reason"),
                    "batch_mode": batch,
                },
            )
        )
    return spans


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _executed_has(entry: dict[str, Any], tool_name: str) -> bool:
    executed = entry.get("executed")
    if isinstance(executed, str):
        return executed == tool_name
    if isinstance(executed, list):
        return tool_name in [str(item) for item in executed]
    return False


def overlay_route_trace(
    observations: list[dict[str, Any]], route_trace: list[dict[str, Any]]
) -> None:
    """Fill observation input/output/metadata from the full local route_trace.

    Langfuse cloud's v2 observation list omits payloads, so the trace view would
    otherwise show only timings. The local route_trace carries the full results.
    """
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in route_trace or []:
        if isinstance(entry, dict):
            by_name.setdefault(str(entry.get("stage") or ""), []).append(entry)
    tool_entries = by_name.get("tool_runner", [])
    counters: dict[str, int] = {}

    def _sort_key(obs: dict[str, Any]) -> float:
        start = obs.get("start_time")
        return start.timestamp() if isinstance(start, datetime) else 0.0

    for obs in sorted(observations, key=_sort_key):
        name = str(obs.get("name") or "")
        if name.startswith("tool:"):
            entry = next((e for e in tool_entries if _executed_has(e, name[5:])), None)
            if entry is not None:
                obs["input"] = entry.get("arguments")
                obs["output"] = entry.get("output") or entry.get("structured_output")
            continue
        entries = by_name.get(name)
        if not entries:
            continue
        idx = counters.get(name, 0)
        if idx >= len(entries):
            continue
        counters[name] = idx + 1
        entry = entries[idx]
        obs["input"] = _stage_input(name, entry)
        obs["output"] = _stage_output(name, entry)
        obs["metadata"] = {k: v for k, v in entry.items() if k not in META_KEYS}