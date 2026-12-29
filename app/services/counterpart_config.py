"""Scenario counterpart (conversation-facing entity) config normalization.

``scenario.extra["counterpart"]`` declares who the conversation is facing:
- ``type``: ``person`` (default, legacy behaviour), ``organization`` or ``any``.
- ``organization_source``: where the organization comes from —
  ``scenario_default`` (the scenario presets a default enterprise and new users
  are auto-bound), ``init_api`` (call the init API before chatting) and the
  reserved ``request`` / ``dialogue`` modes (normalized but not enforced yet).
  ``person`` scenarios have no organization and normalize the source to the
  ``person`` sentinel (also accepted on input so responses round-trip).
- ``default_enterprise_id``: only meaningful for ``scenario_default``; any
  other source clears it so a stale id can never silently auto-bind users.
"""

from __future__ import annotations

from typing import Any

from app.core.errors import ServiceError

COUNTERPART_TYPES: tuple[str, ...] = ("person", "organization", "any")
ORGANIZATION_SOURCES: tuple[str, ...] = (
    "scenario_default",
    "init_api",
    "request",
    "dialogue",
)
DEFAULT_COUNTERPART_TYPE = "person"
DEFAULT_ORGANIZATION_SOURCE = "init_api"


def _normalized_values(
    raw: Any, *, strict: bool
) -> tuple[str, str, str]:
    payload = raw if isinstance(raw, dict) else {}
    ctype = str(payload.get("type") or DEFAULT_COUNTERPART_TYPE).strip()
    if ctype not in COUNTERPART_TYPES:
        if strict:
            raise ServiceError(
                f"invalid counterpart.type: {ctype}; expected one of {COUNTERPART_TYPES}",
                400,
            )
        ctype = DEFAULT_COUNTERPART_TYPE

    source = str(payload.get("organization_source") or "").strip()
    if ctype == "person":
        source = DEFAULT_COUNTERPART_TYPE
    else:
        if not source:
            source = DEFAULT_ORGANIZATION_SOURCE
        if source not in ORGANIZATION_SOURCES:
            if strict:
                raise ServiceError(
                    f"invalid counterpart.organization_source: {source}; "
                    f"expected one of {ORGANIZATION_SOURCES}",
                    400,
                )
            source = DEFAULT_ORGANIZATION_SOURCE

    default_enterprise_id = str(payload.get("default_enterprise_id") or "").strip()
    if ctype == "person" or source != "scenario_default":
        default_enterprise_id = ""
    return ctype, source, default_enterprise_id


def normalize_counterpart_config(extra: Any, *, strict: bool) -> dict[str, Any]:
    payload = extra.get("counterpart") if isinstance(extra, dict) else None
    if payload is not None and not isinstance(payload, dict):
        if strict:
            raise ServiceError("invalid counterpart config: must be an object", 400)
        payload = None
    ctype, source, default_enterprise_id = _normalized_values(payload, strict=strict)
    if ctype != "person" and source == "scenario_default" and strict:
        if not default_enterprise_id:
            raise ServiceError(
                "counterpart.default_enterprise_id is required when "
                "organization_source=scenario_default",
                400,
            )
    return {
        "type": ctype,
        "organization_source": source,
        "default_enterprise_id": default_enterprise_id,
    }


def counterpart_config(extra: Any) -> dict[str, Any]:
    return normalize_counterpart_config(extra, strict=False)


def counterpart_type(extra: Any) -> str:
    return counterpart_config(extra)["type"]


def is_organization(counterpart: dict[str, Any] | None) -> bool:
    return bool(counterpart) and str(counterpart.get("type") or "") == "organization"
