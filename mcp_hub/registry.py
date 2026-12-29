from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from fastmcp.tools.base import Tool
from pydantic import Field

from app.mcp.models import McpToolDefinition
from mcp_hub.envelope import to_tool_result


class DefinitionTool(Tool):
    """把既有 McpToolDefinition 直接挂到 FastMCP，schema 完全由定义决定。"""

    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] = Field(exclude=True)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            envelope = await self.handler(arguments)
        except Exception as exc:  # noqa: BLE001 - 单工具异常兜底为信封，避免连接层错误
            return ToolResult(content=f"工具执行异常：{exc}", structured_content={"usable": False}, is_error=True)
        return to_tool_result(envelope)


def _meta_of(definition: McpToolDefinition) -> dict:
    oh: dict = {"resultMode": definition.result_mode, "crossScenario": definition.cross_scenario}
    if definition.config_key:
        oh["configKey"] = definition.config_key
    if definition.config_schema:
        oh["configSchema"] = definition.config_schema
    return {"oh": oh}


def register_definitions(mcp: FastMCP, definitions: Iterable[McpToolDefinition]) -> int:
    count = 0
    for definition in definitions:
        mcp.add_tool(
            DefinitionTool(
                name=definition.id,
                title=definition.title,
                description=definition.description,
                parameters=definition.input_schema,
                annotations={"readOnlyHint": definition.read_only},
                meta=_meta_of(definition),
                handler=definition.handler,
            )
        )
        count += 1
    return count