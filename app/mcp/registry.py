"""Single explicit aggregation point for all MCP tools."""

from __future__ import annotations

from typing import Any

from loguru import logger

from app.mcp import ext_tools, kb_tools
from app.mcp.admin_ops import ADMIN_OPS_TOOLS
from app.mcp.admin_usage import (
    USAGE_ALERT_LIST,
    USAGE_ALERT_TEST_EMAIL,
    USAGE_BREAKDOWN,
    USAGE_BUDGET_LIST,
    USAGE_BUDGET_UPSERT,
    USAGE_SUMMARY,
)
from app.mcp.models import McpToolCollection, McpToolDefinition
from app.mcp.tools.host_monitor import HOST_MONITOR_TOOLS
from app.mcp.tools.oss_files import OSS_GET_FILE, OSS_PUT_FILE, OSS_READ_FILE
from app.mcp.tools.pipeline_default import (
    PIPELINE_DEFAULT_GATEKEEPER,
    PIPELINE_DEFAULT_REPLY_FINALIZER,
    PIPELINE_DEFAULT_REPLY_FINALIZER_SSE,
)
from app.mcp.tools.scheduled_tasks import SCHEDULED_TASK_TOOLS
from app.mcp.tools.webfetch import WEB_FETCH

ALL_MCP_TOOLS = (
    # basic business tools
    WEB_FETCH,
    # file storage (per-user OSS namespace)
    OSS_PUT_FILE,
    OSS_GET_FILE,
    OSS_READ_FILE,
    # host monitoring (read-only, pre-packaged commands only)
    *HOST_MONITOR_TOOLS,
    # server-side scheduled tasks (draft + explicit confirmation)
    *SCHEDULED_TASK_TOOLS,
    # token usage / budget alert tools (also served standalone at /api/usage-mcp)
    USAGE_SUMMARY,
    USAGE_BREAKDOWN,
    USAGE_BUDGET_LIST,
    USAGE_BUDGET_UPSERT,
    USAGE_ALERT_LIST,
    USAGE_ALERT_TEST_EMAIL,
    # admin operations tools (tagged OH运营, bound per scenario by an operator)
    *ADMIN_OPS_TOOLS,
    # pipeline plugins: only ① gatekeeper and ⑥ reply_finalizer are swappable
    PIPELINE_DEFAULT_GATEKEEPER,
    PIPELINE_DEFAULT_REPLY_FINALIZER,
    PIPELINE_DEFAULT_REPLY_FINALIZER_SSE,
)

MCP_TOOLS = McpToolCollection(ALL_MCP_TOOLS)


def _dynamic_definitions() -> tuple[McpToolDefinition, ...]:
    base = (*kb_tools.definitions(), *ext_tools.definitions())
    try:
        from app.mcp import agent_scenario_tools

        base = (*base, *agent_scenario_tools.definitions())
    except Exception as exc:  # noqa: BLE001 - 场景工具故障不得连坐 kb/ext
        logger.warning("[agent-scenario-tools] definitions failed: {}", exc)
    try:
        from app.mcp import a2a_tools

        base = (*base, *a2a_tools.definitions())
    except Exception as exc:  # noqa: BLE001 - A2A 工具故障不得连坐 kb/ext
        logger.warning("[a2a-tools] definitions failed: {}", exc)
    try:
        from app.tenant_plugins import loader as tenant_loader

        return (*base, *tenant_loader.definitions())
    except Exception as exc:  # noqa: BLE001 - 租户插件故障不得连坐 kb/ext
        logger.warning("[tenant-plugins] definitions failed: {}", exc)
        return base


MCP_TOOLS.set_dynamic_provider(_dynamic_definitions)


def list_mcp_tool_specs(*, include_hidden: bool = False) -> list[dict[str, Any]]:
    return MCP_TOOLS.list_specs(include_hidden=include_hidden)


async def call_mcp_tool(tool_id: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    return await MCP_TOOLS.execute(tool_id, arguments)


def capability_catalog() -> list[dict[str, Any]]:
    return MCP_TOOLS.capability_catalog()
