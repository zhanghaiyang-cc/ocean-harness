from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.mcp.registry import MCP_TOOLS
from app.mcp.result_modes import VALID_RESULT_MODES
from app.models.tool_result_mode import McpToolResultMode


class ToolResultModeService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def set_result_mode(self, tool_id: str, result_mode: str) -> str:
        tool_id = tool_id.strip()
        if MCP_TOOLS.get_definition(tool_id) is None:
            raise ServiceError("mcp tool not found", 404)
        mode = result_mode.strip()
        if mode not in VALID_RESULT_MODES:
            raise ServiceError("结果模式只能是 reference 或 passthrough", 400)
        row = await self.session.get(McpToolResultMode, tool_id)
        definition = MCP_TOOLS.get_definition(tool_id)
        if definition is not None and mode == definition.result_mode:
            if row is not None:
                await self.session.delete(row)
        elif row is None:
            self.session.add(McpToolResultMode(tool_id=tool_id, result_mode=mode))
        elif row.result_mode != mode:
            row.result_mode = mode
        await self.session.flush()
        return mode
