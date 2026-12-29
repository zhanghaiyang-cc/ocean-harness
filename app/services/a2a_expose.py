"""Scenario-level A2A exposure config (``extra.a2a_expose``) and tool definitions."""

from __future__ import annotations

import secrets
from typing import Any

from app.core.errors import ServiceError
from app.mcp.models import ORIGIN_A2A_AGENT, McpToolDefinition

TOOL_ID_PREFIX = "a2a_"
TITLE_MAX_CHARS = 60
DESCRIPTION_MAX_CHARS = 800
REASONING_LEVELS = ("off", "low", "medium", "high")


def normalize_a2a_expose_config(extra: Any, *, strict: bool) -> dict[str, Any]:
    payload = extra.get("a2a_expose") if isinstance(extra, dict) else None
    if payload is not None and not isinstance(payload, dict):
        if strict:
            raise ServiceError("invalid a2a_expose config: must be an object", 400)
        payload = None
    src = payload or {}
    enabled = src.get("enabled", False)
    if not isinstance(enabled, bool):
        if strict:
            raise ServiceError("invalid a2a_expose.enabled: must be a boolean", 400)
        enabled = bool(enabled)
    return {
        "enabled": enabled,
        "title": str(src.get("title") or "").strip(),
        "description": str(src.get("description") or "").strip(),
        "agent_slug": str(src.get("agent_slug") or "").strip(),
        "generated_at": str(src.get("generated_at") or "").strip(),
    }


def a2a_expose_enabled(extra: Any) -> bool:
    return normalize_a2a_expose_config(extra, strict=False)["enabled"]


def new_agent_slug() -> str:
    return secrets.token_hex(4)


def a2a_tool_id(slug: str) -> str:
    slug = (slug or "").strip()
    return f"{TOOL_ID_PREFIX}{slug}" if slug else ""


def _input_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "message": {"type": "string", "description": "交给远程 Agent 的任务描述"},
            "session_id": {"type": "string", "description": "可选，续接远程会话"},
            "reasoning_level": {
                "type": "string",
                "enum": list(REASONING_LEVELS),
                "description": "可选，本次思考强度",
            },
        },
        "required": ["message"],
        "additionalProperties": False,
    }


def build_a2a_definition(row: Any) -> McpToolDefinition:
    from app.mcp.a2a_tools import _handler

    return McpToolDefinition(
        id=a2a_tool_id(row.agent_slug),
        title=row.title,
        description=row.description,
        remark=f"A2A 远程 Agent：{row.agent_name}/{row.scenario_name}",
        input_schema=_input_schema(),
        output_schema={},
        handler=_handler(row),
        origin=ORIGIN_A2A_AGENT,
        capability_type="mcp_tool",
        read_only=False,
        parallel_safe=False,
        output_channel="universal",
        result_mode="reference",
        cross_scenario=True,
    )
