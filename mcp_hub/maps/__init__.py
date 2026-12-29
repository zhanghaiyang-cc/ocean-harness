from fastmcp import FastMCP

from mcp_hub.maps.amap_maps import AMAP_TOOLS
from mcp_hub.registry import register_definitions

__all__ = ["register"]


def register(mcp: FastMCP) -> int:
    return register_definitions(mcp, AMAP_TOOLS)