from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.api.deps import SessionDep
from app.api.open.deps import ApiKeyContext, get_api_key_context
from app.api.open.schemas import (
    OpenAgentItem,
    OpenAgentList,
    OpenRoleItem,
    OpenRoleList,
)
from app.core.errors import ServiceError
from app.models.agent import Agent, AgentScenario

router = APIRouter(tags=["Catalog"])

_CATALOG_OPENAPI = {"x-requires-agent": False, "x-requires-role": False}
ERROR_RESPONSES = {
    401: {"description": "API Key 缺失、无效或已吊销"},
    403: {"description": "接口或 Agent 未授权"},
    404: {"description": "Agent 不存在"},
}


@router.get(
    "/agents",
    response_model=OpenAgentList,
    operation_id="openListAgents",
    summary="查询当前 API Key 可用的 Agent 列表",
    description=(
        "返回该 API Key 已授权的 Agent。停用的 Agent 也会返回，可按 isActive 过滤。"
    ),
    openapi_extra=_CATALOG_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def list_agents(
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenAgentList:
    if not ctx.allowed_agent_ids:
        return OpenAgentList()
    rows = (
        (
            await session.execute(
                select(Agent)
                .where(Agent.id.in_(ctx.allowed_agent_ids))
                .order_by(Agent.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    items = [
        OpenAgentItem(
            agent_id=row.id,
            name=row.name,
            description=row.description,
            is_active=row.is_active,
        )
        for row in rows
    ]
    return OpenAgentList(items=items, total=len(items))


@router.get(
    "/agents/{agentId}/roles",
    response_model=OpenRoleList,
    operation_id="openListAgentRoles",
    summary="查询 Agent 下当前 API Key 可用的场景列表",
    description=(
        "返回指定 Agent 下该 API Key 已授权的场景（roleId）。"
        "agentId 未授权时返回 403；停用的场景也会返回，可按 isActive 过滤。"
    ),
    openapi_extra=_CATALOG_OPENAPI,
    responses=ERROR_RESPONSES,
)
async def list_agent_roles(
    agentId: str,
    session: SessionDep,
    ctx: Annotated[ApiKeyContext, Depends(get_api_key_context)],
) -> OpenRoleList:
    ctx.require_agent(agentId)
    if await session.get(Agent, agentId) is None:
        raise ServiceError("agent not found", 404)
    if not ctx.allowed_scenario_ids:
        return OpenRoleList()
    rows = (
        (
            await session.execute(
                select(AgentScenario)
                .where(
                    AgentScenario.agent_id == agentId,
                    AgentScenario.id.in_(ctx.allowed_scenario_ids),
                )
                .order_by(AgentScenario.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    items = [
        OpenRoleItem(
            role_id=row.id,
            agent_id=row.agent_id,
            name=row.name,
            description=row.description,
            welcome_message=row.welcome_message,
            is_active=row.is_active,
        )
        for row in rows
    ]
    return OpenRoleList(items=items, total=len(items))