from fastmcp import FastMCP

from mcp_hub.registry import register_definitions
from mcp_hub.travel.railway_tickets import RAILWAY_TOOLS

__all__ = ["register"]


def register(mcp: FastMCP) -> int:
    return register_definitions(mcp, RAILWAY_TOOLS)
