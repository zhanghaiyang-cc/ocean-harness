from fastmcp import FastMCP

from mcp_hub.registry import register_definitions
from mcp_hub.search.multimodal_search import MULTIMODAL_SEARCH
from mcp_hub.search.web_search import WEB_SEARCH

__all__ = ["register", "register_iqs"]

IQS_TOOLS = (WEB_SEARCH, MULTIMODAL_SEARCH)


def register_iqs(mcp: FastMCP) -> int:
    return register_definitions(mcp, IQS_TOOLS)


def register(mcp: FastMCP) -> int:
    return register_iqs(mcp)
