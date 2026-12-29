from fastmcp import FastMCP

from mcp_hub.registry import register_definitions
from mcp_hub.shopping.pdd_selection import (
    PDD_EXPLORE_DEALS,
    PDD_GENERATE_PROMOTION_URL,
    PDD_GET_GOODS_DETAIL,
    PDD_SEARCH_GOODS,
)

__all__ = ["register", "register_pdd"]

PDD_TOOLS = (
    PDD_SEARCH_GOODS,
    PDD_GET_GOODS_DETAIL,
    PDD_EXPLORE_DEALS,
    PDD_GENERATE_PROMOTION_URL,
)


def register_pdd(mcp: FastMCP) -> int:
    return register_definitions(mcp, PDD_TOOLS)


def register(mcp: FastMCP) -> int:
    return register_pdd(mcp)