"""Admin CRUD for MCP servers and the tools they advertise.

``scope=external`` lists third-party services only; ``scope=builtin`` holds the
platform-owned hub registered with the configured ``OH_HUB_MCP_URL``.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Request

from app.api.deps import CurrentUser, SessionDep, require_permission
from app.core.config import get_settings
from app.core.secret_codec import mask_url_secrets
from app.mcp import ext_tools
from app.models.mcp_server import McpServer, McpServerTool
from app.schemas import (
    McpServerCreate,
    McpServerList,
    McpServerOut,
    McpServerToolOut,
    McpServerToolToggle,
    McpServerUpdate,
)
from app.services.mcp_servers import McpServerService

router = APIRouter(
    prefix="/mcp-servers",
    tags=["mcp-servers"],
    dependencies=[Depends(require_permission("mcp:view"))],
)


def tool_out(row: McpServerTool) -> McpServerToolOut:
    return McpServerToolOut(
        id=row.id,
        server_id=row.server_id,
        remote_name=row.remote_name,
        tool_id=row.tool_id,
        title=row.title,
        description=row.description,
        input_schema=dict(row.input_schema or {}),
        enabled=row.enabled,
        parallel_safe=row.parallel_safe,
        stale=row.stale,
    )


def callback_redirect_uri(request: Request) -> str:
    """Public URI the authorization server redirects back to must match DCR."""
    base = (get_settings().mcp_oauth_callback_base_url or "").strip().rstrip("/")
    if not base:
        base = str(request.base_url).rstrip("/")
    return f"{base}{get_settings().api_prefix}/mcp-oauth/callback"


async def build_out(service: McpServerService, server: McpServer) -> McpServerOut:
    tools = await service.list_tools(server.id)
    return McpServerOut(
        id=server.id,
        name=server.name,
        display_name=server.display_name,
        tool_slug=server.tool_slug,
        description=server.description,
        base_url=server.base_url,
        base_url_masked=mask_url_secrets(server.base_url),
        transport=server.transport or "streamable_http",
        headers_hint=server.headers_hint,
        auth_type=server.auth_type or "",
        auth_status=service.auth_status(server),
        oauth_scope=str(service.oauth_token_info(server).get("scope") or ""),
        oauth_expires_at=service.oauth_expires_at(server),
        authorize_url=getattr(server, "authorize_url", ""),
        tool_count=server.tool_count,
        enabled_count=sum(1 for row in tools if row.enabled),
        last_sync_at=server.last_sync_at,
        last_error=server.last_error,
        is_active=server.is_active,
        is_builtin=McpServerService.is_builtin(server),
        is_zipkit=McpServerService.is_zipkit(server),
        created_at=server.created_at,
        updated_at=server.updated_at,
        tools=[tool_out(row) for row in tools],
    )


@router.get("", response_model=McpServerList)
async def list_servers(
    session: SessionDep,
    _user: CurrentUser,
    scope: Literal["external", "builtin", "zipkit"] | None = None,
) -> McpServerList:
    service = McpServerService(session)
    servers = await service.list_servers(scope)
    items = [await build_out(service, server) for server in servers]
    return McpServerList(items=items, total=len(items))


@router.post(
    "", response_model=McpServerOut, dependencies=[Depends(require_permission("mcp:manage"))]
)
async def create_server(
    payload: McpServerCreate, request: Request, session: SessionDep, _user: CurrentUser
) -> McpServerOut:
    service = McpServerService(session)
    server = await service.create(
        name=payload.name,
        display_name=payload.display_name,
        base_url=payload.base_url,
        transport=payload.transport,
        description=payload.description,
        headers=payload.headers,
        redirect_uri=callback_redirect_uri(request),
    )
    await session.commit()
    await ext_tools.refresh()
    return await build_out(service, server)


@router.put(
    "/{server_id}",
    response_model=McpServerOut,
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def update_server(
    server_id: str,
    payload: McpServerUpdate,
    request: Request,
    session: SessionDep,
    _user: CurrentUser,
) -> McpServerOut:
    service = McpServerService(session)
    server = await service.update(
        server_id,
        payload.model_dump(exclude_unset=True),
        redirect_uri=callback_redirect_uri(request),
    )
    await session.commit()
    await ext_tools.refresh()
    return await build_out(service, server)


@router.delete(
    "/{server_id}", dependencies=[Depends(require_permission("mcp:manage"))]
)
async def delete_server(
    server_id: str, session: SessionDep, _user: CurrentUser
) -> dict[str, bool]:
    await McpServerService(session).delete(server_id)
    await session.commit()
    await ext_tools.refresh()
    return {"ok": True}


@router.post(
    "/{server_id}/sync",
    response_model=McpServerOut,
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def sync_server(
    server_id: str, session: SessionDep, _user: CurrentUser
) -> McpServerOut:
    service = McpServerService(session)
    server = await service.sync(server_id)
    await session.commit()
    await ext_tools.refresh()
    return await build_out(service, server)


@router.post(
    "/{server_id}/authorize",
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def authorize_server(
    server_id: str, request: Request, session: SessionDep, _user: CurrentUser
) -> dict[str, str]:
    service = McpServerService(session)
    url = await service.begin_authorization(server_id, callback_redirect_uri(request))
    await session.commit()
    return {"authorize_url": url}


@router.patch(
    "/{server_id}/tools/{tool_row_id}",
    response_model=McpServerToolOut,
    dependencies=[Depends(require_permission("mcp:manage"))],
)
async def toggle_server_tool(
    server_id: str,
    tool_row_id: int,
    payload: McpServerToolToggle,
    session: SessionDep,
    _user: CurrentUser,
) -> McpServerToolOut:
    service = McpServerService(session)
    row = await service.set_tool_flags(
        server_id,
        tool_row_id,
        enabled=payload.enabled,
        parallel_safe=payload.parallel_safe,
    )
    await session.commit()
    await ext_tools.refresh()
    return tool_out(row)
