"""Step-level execution state snapshots: data-only payload builder (no IO).

Runtime handles on ``PipelineContext`` (emit callbacks, span sink, background
memory task, trace buffer, monotonic clocks) never enter a snapshot; only the
whitelisted data fields plus the serializable ``ReActState`` do.
"""

from __future__ import annotations

import copy
from typing import Any

from app.pipeline.context import PipelineContext

CHECKPOINT_VERSION = 1

KIND_STEP_MERGED = "step_merged"
KIND_CHECKPOINT_DECIDED = "checkpoint_decided"
KIND_PHASE_SWITCHED = "phase_switched"
KIND_REPLANNED = "replanned"
KIND_TERMINAL = "terminal"

SNAPSHOT_CONTEXT_FIELDS: tuple[str, ...] = (
    "scenario_id",
    "session_id",
    "agent_id",
    "user_id",
    "user_message_id",
    "user_message",
    "user_basic_info",
    "user_profile",
    "enterprise",
    "enterprise_role",
    "enterprise_department",
    "enterprise_contact_info",
    "state_block",
    "history_messages",
    "vault_refs_block",
    "followup_reference",
    "followup_context",
    "previous_evidence",
    "image_urls",
    "attachments",
    "vision_enabled",
    "system_prompt",
    "time_context",
    "scene_name",
    "session_metadata",
    "trace_id",
    "reasoning_level",
    "execution_mode",
    "terminal_mode",
    "reply_format",
    "pipeline_slots",
    "app_rules",
    "max_replans",
)

EXCLUDED_RUNTIME_FIELDS: frozenset[str] = frozenset(
    {
        "emit_reply_segment",
        "emit_stream_segment",
        "emit_stream_delta",
        "stage_span_sink",
        "memory_task",
        "memory_started_ms",
        "memory_finished_ms",
        "display_enabled",
        "tool_display_used",
        "_epoch",
        "_stage_clock",
        "route_trace",
        "segment_nonce",
    }
)


def _context_value(ctx: PipelineContext, name: str) -> Any:
    value = getattr(ctx, name)
    if name == "time_context":
        return {"now": value.now.isoformat(), "tz": value.tz}
    return copy.deepcopy(value)


def build_checkpoint_state(ctx: PipelineContext) -> dict[str, Any]:
    """Build a JSON-ready snapshot: full ReActState + whitelisted context data."""
    return {
        "v": CHECKPOINT_VERSION,
        "react_state": ctx.react_state.model_dump(mode="json"),
        "context": {
            name: _context_value(ctx, name) for name in SNAPSHOT_CONTEXT_FIELDS
        },
    }
