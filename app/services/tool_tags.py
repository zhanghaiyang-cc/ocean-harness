from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.mcp.registry import MCP_TOOLS
from app.models.tool_tag import McpToolTag

MAX_TAGS_PER_TOOL = 20
MAX_TAG_LENGTH = 20


def _normalize_tags(tags: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        tag = raw.strip()
        if not tag:
            continue
        if len(tag) > MAX_TAG_LENGTH:
            raise ServiceError(f"标签最多 {MAX_TAG_LENGTH} 个字符：{tag}", 400)
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(tag)
    if len(normalized) > MAX_TAGS_PER_TOOL:
        raise ServiceError(f"每个工具最多 {MAX_TAGS_PER_TOOL} 个标签", 400)
    return normalized


class ToolTagService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_map(self) -> dict[str, list[str]]:
        rows = (
            await self.session.execute(
                select(McpToolTag.tool_id, McpToolTag.tag).order_by(McpToolTag.tag.asc())
            )
        ).all()
        mapping: dict[str, list[str]] = {}
        for tool_id, tag in rows:
            mapping.setdefault(tool_id, []).append(tag)
        return mapping

    async def set_tags(self, tool_id: str, tags: list[str]) -> list[str]:
        tool_id = tool_id.strip()
        if MCP_TOOLS.get_definition(tool_id) is None:
            raise ServiceError("mcp tool not found", 404)
        normalized = _normalize_tags(tags)
        rows = (
            await self.session.execute(
                select(McpToolTag).where(McpToolTag.tool_id == tool_id)
            )
        ).scalars().all()
        existing = {row.tag for row in rows}
        for row in rows:
            if row.tag not in normalized:
                await self.session.delete(row)
        for tag in normalized:
            if tag not in existing:
                self.session.add(McpToolTag(tool_id=tool_id, tag=tag))
        await self.session.flush()
        return normalized

    async def rename_tag(self, old_tag: str, new_tag: str) -> list[str]:
        old = old_tag.strip()
        new = new_tag.strip()
        if not old or not new:
            raise ServiceError("标签不能为空", 400)
        if len(new) > MAX_TAG_LENGTH:
            raise ServiceError(f"标签最多 {MAX_TAG_LENGTH} 个字符：{new}", 400)
        rows = (
            await self.session.execute(select(McpToolTag).where(McpToolTag.tag == old))
        ).scalars().all()
        if not rows:
            raise ServiceError("标签不存在", 404)
        affected: set[str] = set()
        for row in rows:
            affected.add(row.tool_id)
            if new == old:
                continue
            clash = (
                await self.session.execute(
                    select(McpToolTag).where(
                        McpToolTag.tool_id == row.tool_id,
                        McpToolTag.tag == new,
                        McpToolTag.id != row.id,
                    )
                )
            ).scalar_one_or_none()
            if clash is None:
                row.tag = new
            else:
                await self.session.delete(row)
        await self.session.flush()
        return sorted(affected)