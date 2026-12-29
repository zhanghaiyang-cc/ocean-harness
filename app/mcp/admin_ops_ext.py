"""Aggregation of the extended OH运营 MCP tools."""

from __future__ import annotations

from app.mcp.models import McpToolDefinition
from app.mcp.ops_ext_apps import NEW_OPS_TOOLS as APP_TOOLS
from app.mcp.ops_ext_apps import TOOL_IDS as APP_TOOL_IDS
from app.mcp.ops_ext_kb import NEW_OPS_TOOLS as KB_TOOLS
from app.mcp.ops_ext_kb import TOOL_IDS as KB_TOOL_IDS
from app.mcp.ops_ext_mcp import NEW_OPS_TOOLS as MCP_SERVER_TOOLS
from app.mcp.ops_ext_mcp import TOOL_IDS as MCP_TOOL_IDS
from app.mcp.ops_ext_models import NEW_OPS_TOOLS as MODEL_TOOLS
from app.mcp.ops_ext_models import TOOL_IDS as MODEL_TOOL_IDS
from app.mcp.ops_ext_releases import NEW_OPS_TOOLS as RELEASE_TOOLS
from app.mcp.ops_ext_releases import TOOL_IDS as RELEASE_TOOL_IDS
from app.mcp.ops_ext_users import NEW_OPS_TOOLS as USER_TOOLS
from app.mcp.ops_ext_users import TOOL_IDS as USER_TOOL_IDS

EXTENDED_OPS_TOOL_IDS: tuple[str, ...] = (
    *APP_TOOL_IDS,
    *RELEASE_TOOL_IDS,
    *MCP_TOOL_IDS,
    *MODEL_TOOL_IDS,
    *USER_TOOL_IDS,
    *KB_TOOL_IDS,
)


def new_ops_tool_definitions() -> tuple[McpToolDefinition, ...]:
    return (
        *APP_TOOLS,
        *RELEASE_TOOLS,
        *MCP_SERVER_TOOLS,
        *MODEL_TOOLS,
        *USER_TOOLS,
        *KB_TOOLS,
    )
