import time
import uuid

from fastapi import APIRouter, Depends

from app.api.deps import (
    CurrentPrincipal,
    SessionDep,
    require_any_permission,
    require_permission,
)
from app.core.scoping import ensure_agent_in_scope
from app.core.usage import begin_request_scope, end_request_scope, flush_scope_safely
from app.schemas import (
    AgentCreate,
    AgentList,
    AgentOut,
    AgentUpdate,
    PromptOptimizeOut,
    PromptOptimizeRequest,
)
from app.services.agents import AgentService
from app.services.permissions import PermissionService
from app.services.prompt_optimizer import optimize_agent_prompt

router = APIRouter(prefix="/agents", tags=["agents"])


async def _out(agent, counts: dict[str, int]) -> AgentOut:
    return AgentOut.model_validate(agent).model_copy(
        update={"scenario_count": counts.get(agent.id, 0)}
    )


@router.get(
    "",
    response_model=AgentList,
    dependencies=[Depends(require_any_permission("agent:view", "chat:debug"))],
)
async def list_agents(
    session: SessionDep,
    principal: CurrentPrincipal,
    keyword: str = "",
    active_only: bool = False,
) -> AgentList:
    service = AgentService(session)
    agents = await service.list(
        keyword=keyword,
        active_only=active_only,
        agent_ids=principal.agent_scope,
    )
    counts = await service.scenario_counts()
    items = [await _out(agent, counts) for agent in agents]
    return AgentList(items=items, total=len(items))


@router.post("", response_model=AgentOut, dependencies=[Depends(require_permission("agent:manage"))])
async def create_agent(
    payload: AgentCreate, session: SessionDep, principal: CurrentPrincipal
) -> AgentOut:
    agent = await AgentService(session).create(payload.model_dump())
    if not principal.is_superuser:
        await PermissionService(session).add_agent(principal.user.id, agent.id)
    await session.commit()
    return AgentOut.model_validate(agent)


@router.post(
    "/optimize-prompt",
    response_model=PromptOptimizeOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def optimize_prompt(
    payload: PromptOptimizeRequest, session: SessionDep
) -> PromptOptimizeOut:
    started = time.monotonic()
    scope, scope_token = begin_request_scope(
        request_id=uuid.uuid4().hex,
        pipeline="prompt_optimizer",
        action="agent",
    )
    try:
        prompt = await optimize_agent_prompt(
            name=payload.name,
            description=payload.description,
            system_prompt=payload.system_prompt,
        )
    except Exception as exc:
        if scope is not None:
            scope.status = "error"
            scope.error = str(exc)[:500]
        raise
    finally:
        await flush_scope_safely(
            session, scope, duration_ms=int((time.monotonic() - started) * 1000)
        )
        end_request_scope(scope_token)
    return PromptOptimizeOut(system_prompt=prompt)


@router.get(
    "/{agent_id}",
    response_model=AgentOut,
    dependencies=[Depends(require_permission("agent:view"))],
)
async def get_agent(
    agent_id: str, session: SessionDep, principal: CurrentPrincipal
) -> AgentOut:
    ensure_agent_in_scope(principal.agent_scope, agent_id)
    service = AgentService(session)
    agent = await service.get(agent_id)
    counts = await service.scenario_counts()
    return await _out(agent, counts)


@router.put(
    "/{agent_id}",
    response_model=AgentOut,
    dependencies=[Depends(require_permission("agent:manage"))],
)
async def update_agent(
    agent_id: str,
    payload: AgentUpdate,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> AgentOut:
    ensure_agent_in_scope(principal.agent_scope, agent_id)
    service = AgentService(session)
    agent = await service.update(agent_id, payload.model_dump(exclude_unset=True))
    await session.commit()
    counts = await service.scenario_counts()
    return await _out(agent, counts)


@router.delete(
    "/{agent_id}", dependencies=[Depends(require_permission("agent:manage"))]
)
async def delete_agent(
    agent_id: str, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, bool]:
    ensure_agent_in_scope(principal.agent_scope, agent_id)
    await AgentService(session).delete(agent_id)
    await session.commit()
    return {"ok": True}