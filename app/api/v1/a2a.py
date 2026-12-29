from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from google.protobuf.json_format import MessageToDict

from app.api.deps import SessionDep
from app.api.v1.deps import resolve_workstation_request, workstation_end_user
from app.core.config import settings
from app.core.errors import ServiceError
from app.services import a2a_bridge

router = APIRouter(prefix="/a2a", tags=["a2a"])


async def _resolve(agent_slug: str, request: Request, session):
    key, user = await resolve_workstation_request(request, session)
    end_user = user or await workstation_end_user(request, key, session)
    row = await a2a_bridge.load_exposed_row_by_slug(agent_slug)
    if row is None:
        raise ServiceError("agent not found", 404)
    if row.id not in (key.allowed_a2a_scenario_ids or []):
        raise ServiceError("该 Key 未授权此 Agent", 403)
    return key, end_user, row


@router.get("/{agent_slug}/.well-known/agent-card.json")
async def agent_card(agent_slug: str, request: Request, session: SessionDep):
    row = await a2a_bridge.load_exposed_row_by_slug(agent_slug)
    if row is None:
        raise ServiceError("agent not found", 404)
    base = settings.open_api_base_url or str(request.base_url)
    return JSONResponse(MessageToDict(a2a_bridge.build_agent_card(row, base)))


@router.post("/{agent_slug}")
async def a2a_rpc(agent_slug: str, request: Request, session: SessionDep):
    from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher

    key, end_user, row = await _resolve(agent_slug, request, session)
    base = settings.open_api_base_url or str(request.base_url)
    handler = await a2a_bridge.get_handler(row, key, end_user, base)
    dispatcher = JsonRpcDispatcher(request_handler=handler, enable_v0_3_compat=True)
    return await dispatcher.handle_requests(request)
