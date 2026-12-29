"""Scenario-level switch for explicit terminal outcomes (refuse / handoff)."""

from __future__ import annotations

from typing import Any

from app.core.errors import ServiceError

TERMINAL_MODE_OFF = "off"
TERMINAL_MODE_REFUSE = "refuse"
TERMINAL_MODE_HANDOFF = "handoff"
TERMINAL_MODES = (TERMINAL_MODE_OFF, TERMINAL_MODE_REFUSE, TERMINAL_MODE_HANDOFF)
DEFAULT_TERMINAL_MODE = TERMINAL_MODE_OFF


def normalize_terminal_config(extra: Any, *, strict: bool) -> dict[str, str]:
    payload = extra.get("terminal") if isinstance(extra, dict) else None
    if payload is not None and not isinstance(payload, dict):
        if strict:
            raise ServiceError("invalid terminal config: must be an object", 400)
        payload = None
    mode = (payload or {}).get("mode", DEFAULT_TERMINAL_MODE)
    text = str(mode or DEFAULT_TERMINAL_MODE).strip().lower()
    if text not in TERMINAL_MODES:
        if strict:
            raise ServiceError(
                f"invalid terminal.mode: must be one of {', '.join(TERMINAL_MODES)}", 400
            )
        text = DEFAULT_TERMINAL_MODE
    return {"mode": text}


def terminal_mode(extra: Any) -> str:
    return normalize_terminal_config(extra, strict=False)["mode"]
