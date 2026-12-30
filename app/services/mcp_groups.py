from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.mcp.models import (
    ORIGIN_AGENT_SCENARIO,
    ORIGIN_BUILTIN_MCP,
    ORIGIN_CODE,
    ORIGIN_EXTERNAL_MCP,
    ORIGIN_KNOWLEDGE_BASE,
    McpToolDefinition,
)
from app.mcp.registry import MCP_TOOLS
from app.models.agent import AgentScenario
from app.models.api_key import ApiKey
from app.models.knowledge import KnowledgeBase
from app.models.mcp_server import McpGroup, McpServer, McpServerTool
from app.services.mcp_expose import STATUS_TOOL_ID, normalize_mcp_expose_config, scenario_tool_ids


async def _exposed_scenario_tool_ids(session: AsyncSession) -> set[str]:
    # 场景暴露工具与知识库一样以数据库为准：场景启用且开启 mcp_expose 才可发布。
    extras = await session.scalars(
        select(AgentScenario.extra).where(AgentScenario.is_active.is_(True))
    )
    ids: set[str] = set()
    for extra in extras:
        cfg = normalize_mcp_expose_config(extra, strict=False)
        if cfg["enabled"] and cfg["tool_slug"]:
            ids.update(scenario_tool_ids(cfg["tool_slug"]))
    if ids:
        ids.add(STATUS_TOOL_ID)
    return ids


async def available(session: AsyncSession) -> dict[str, McpToolDefinition]:
    # 注册表跨进程异步刷新，禁用必须以数据库为准。
    remote = set(
        await session.scalars(
            select(McpServerTool.tool_id)
            .join(McpServer)
            .where(
                McpServer.is_active.is_(True),
                McpServerTool.enabled.is_(True),
                McpServerTool.stale.is_(False),
            )
        )
    )
    knowledge = set(
        await session.scalars(
            select(KnowledgeBase.tool_id).where(
                KnowledgeBase.is_active.is_(True),
                KnowledgeBase.mcp_exposed.is_(True),
            )
        )
    )
    scenario_tools = await _exposed_scenario_tool_ids(session)
    # 所有 MCP 工具都可发布，跨场景标记只影响管道注入，不构成发布限制。
    return {
        tool.id: tool
        for tool in MCP_TOOLS.tools
        if tool.capability_type == "mcp_tool"
        and (
            tool.origin == ORIGIN_CODE
            or (tool.origin in {ORIGIN_BUILTIN_MCP, ORIGIN_EXTERNAL_MCP} and tool.id in remote)
            or (tool.origin == ORIGIN_KNOWLEDGE_BASE and tool.id in knowledge)
            or (tool.origin == ORIGIN_AGENT_SCENARIO and tool.id in scenario_tools)
        )
    }


async def validate_grants(session: AsyncSession, ids: list[str] | None, previous=()) -> None:
    added = {i.strip() for i in ids or []} - set(previous or [])
    if not added:
        return
    published = await session.scalars(select(McpGroup.tool_ids).where(McpGroup.enabled.is_(True)))
    if added - ({i for group in published for i in group} & (await available(session)).keys()):
        raise ServiceError("只能授权已发布且可用的 MCP 工具", 400)


async def authorized(session: AsyncSession, key: ApiKey, group_id: str | None = None):
    allowed = set(key.allowed_mcp_tool_ids or [])
    if not allowed:
        return []
    stmt = select(McpGroup).where(McpGroup.enabled.is_(True)).order_by(McpGroup.name)
    if group_id is not None:
        stmt = stmt.where(McpGroup.id == group_id)
    pool = await available(session)
    result = []
    for group in await session.scalars(stmt):
        tools = [pool[i] for i in group.tool_ids if i in allowed and i in pool]
        if tools:
            result.append((group, tools))
    return result


async def authorized_knowledge_tools(session: AsyncSession, key: ApiKey) -> list[McpToolDefinition]:
    """Knowledge-base MCP tools granted directly to a key (not through a publish group)."""
    ids = set(key.allowed_knowledge_base_ids or [])
    if not ids:
        return []
    tool_ids = set(
        await session.scalars(
            select(KnowledgeBase.tool_id).where(
                KnowledgeBase.id.in_(ids),
                KnowledgeBase.is_active.is_(True),
                KnowledgeBase.mcp_exposed.is_(True),
            )
        )
    )
    if not tool_ids:
        return []
    pool = await available(session)
    return [pool[tid] for tid in sorted(tool_ids) if tid in pool]


def summary(tool: McpToolDefinition, tags: list[str] | None = None):
    return {"id": tool.id, "name": tool.title, "description": tool.description, "tags": tags or []}
