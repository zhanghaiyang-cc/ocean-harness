"""Scenario-level switch for exposing execution trace and model thinking."""

from __future__ import annotations

from typing import Any

from app.core.errors import ServiceError

DEFAULT_DISPLAY_ENABLED = False


def normalize_display_config(extra: Any, *, strict: bool) -> dict[str, bool]:
    payload = extra.get("display") if isinstance(extra, dict) else None
    if payload is not None and not isinstance(payload, dict):
        if strict:
            raise ServiceError("invalid display config: must be an object", 400)
        payload = None
    enabled = (payload or {}).get("enabled", DEFAULT_DISPLAY_ENABLED)
    if not isinstance(enabled, bool):
        if strict:
            raise ServiceError("invalid display.enabled: must be a boolean", 400)
        enabled = bool(enabled)
    return {"enabled": enabled}


def display_enabled(extra: Any) -> bool:
    return normalize_display_config(extra, strict=False)["enabled"]