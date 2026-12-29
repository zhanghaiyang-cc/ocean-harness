"""Scenario-level MCP exposure config (``extra.mcp_expose``) and tool definitions."""

from __future__ import annotations

import secrets
from typing import Any

from app.core.errors import ServiceError
from app.mcp.models import ORIGIN_AGENT_SCENARIO, McpToolDefinition, McpToolHandler

TOOL_ID_PREFIX = "ag_"
STATUS_TOOL_ID = "ag_task_status"
TITLE_MAX_CHARS = 60
DESCRIPTION_MAX_CHARS = 800

_MODE_SUFFIX = {"run": "（同步）", "submit": "（异步任务）"}
_MODE_HINT = {
    "run": "同步执行并直接返回结果；超过等待上限会报错并给回 run_id，可改用异步工具或状态工具取回。",
    "submit": "创建异步任务后立即返回 task_id；稍后用 ag_task_status 按 task_id 查询结果。",
}


def normalize_mcp_expose_config(extra: Any, *, strict: bool) -> dict[str, Any]:
    payload = extra.get("mcp_expose") if isinstance(extra, dict) else None
    if payload is not None and not isinstance(payload, dict):
        if strict:
            raise ServiceError("invalid mcp_expose config: must be an object", 400)
        payload = None
    src = payload or {}
    enabled = src.get("enabled", False)
    if not isinstance(enabled, bool):
        if strict:
            raise ServiceError("invalid mcp_expose.enabled: must be a boolean", 400)
        enabled = bool(enabled)
    return {
        "enabled": enabled,
        "title": str(src.get("title") or "").strip(),
        "description": str(src.get("description") or "").strip(),
        "tool_slug": str(src.get("tool_slug") or "").strip(),
        "generated_at": str(src.get("generated_at") or "").strip(),
    }


def mcp_expose_enabled(extra: Any) -> bool:
    return normalize_mcp_expose_config(extra, strict=False)["enabled"]


def generate_tool_slug() -> str:
    return secrets.token_hex(4)


def scenario_tool_ids(slug: str) -> list[str]:
    slug = (slug or "").strip()
    if not slug:
        return []
    return [f"ag_{slug}_run", f"ag_{slug}_submit"]


def _input_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "message": {"type": "string", "description": "要发送给该场景的用户消息"},
            "session_id": {
                "type": "string",
                "description": "可选。传则在该会话续聊，不传或为空则新建会话",
            },
        },
        "required": ["message"],
    }


def _output_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "status": {"type": "string"},
            "reply": {"type": "string"},
            "session_id": {"type": "string"},
        },
    }


def build_scenario_tool_definition(
    *,
    slug: str,
    mode: str,
    title: str,
    description: str,
    origin_name: str,
    handler: McpToolHandler,
) -> McpToolDefinition:
    if mode not in _MODE_SUFFIX:
        raise ValueError(f"unsupported scenario tool mode: {mode}")
    return McpToolDefinition(
        id=f"ag_{slug}_{mode}",
        title=f"{title}{_MODE_SUFFIX[mode]}",
        description=f"{description}{_MODE_HINT[mode]}",
        remark=f"由场景「{origin_name}」自动生成的 MCP 工具",
        input_schema=_input_schema(),
        output_schema=_output_schema(),
        handler=handler,
        result_mode="passthrough",
        read_only=False,
        hidden_from_search=False,
        parallel_safe=False,
        origin=ORIGIN_AGENT_SCENARIO,
        origin_name=origin_name,
    )


def build_status_tool_definition(handler: McpToolHandler) -> McpToolDefinition:
    return McpToolDefinition(
        id=STATUS_TOOL_ID,
        title="场景任务状态查询",
        description=(
            "按 task_id 查询异步场景工具的执行结果。"
            "任务完成后结果只能取回一次，超过 24 小时过期。"
        ),
        remark="由场景暴露工具自动注册的全局任务状态查询工具",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_id": {"type": "string", "description": "异步工具返回的 task_id"}
            },
            "required": ["task_id"],
        },
        output_schema=_output_schema(),
        handler=handler,
        result_mode="passthrough",
        read_only=False,
        hidden_from_search=False,
        parallel_safe=False,
        origin=ORIGIN_AGENT_SCENARIO,
        origin_name="场景任务状态",
    )