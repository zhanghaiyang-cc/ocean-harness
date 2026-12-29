"""Minimal MCP JSON-RPC endpoints over in-process tool collections.

Supports ``initialize``, ``ping``, ``tools/list`` and ``tools/call``.
``/mcp`` serves the pipeline registry shared with the admin UI; ``/usage-mcp``
serves the admin-only token usage / budget alert collection.
"""

from __future__ import annotations

import secrets
import time
import uuid
from typing import Any

import jwt
from fastapi import APIRouter, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.security import decode_access_token
from app.core.usage import begin_request_scope, end_request_scope, flush_scope_safely
from app.mcp.admin_usage import ADMIN_USAGE_TOOLS
from app.mcp.models import McpToolCollection
from app.mcp.registry import MCP_TOOLS
from app.mcp.runtime import use_session
from app.services.audit import set_current_actor
from app.services.auth import AuthService

router = APIRouter(tags=["mcp"])

PROTOCOL_VERSION = "2024-11-05"


async def _authorize(request: Request, session: AsyncSession) -> None:
    expected = settings.mcp_api_key
    provided = request.headers.get("x-mcp-key", "")
    if expected and provided and secrets.compare_digest(provided, expected):
        set_current_actor("mcp:shared-key")
        request.state.audit_actor = "mcp:shared-key"
        return
    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        try:
            user_id = int(decode_access_token(authorization.removeprefix("Bearer ").strip()))
            user = await AuthService(session).get_user(user_id)
            if user.is_superuser:
                actor = f"admin:{user.id}"
                set_current_actor(actor)
                request.state.audit_actor = actor
                return
        except (jwt.PyJWTError, ValueError, ServiceError):
            pass
    raise ServiceError(
        "MCP endpoint requires X-MCP-Key or a superuser bearer token", 401
    )


def _rpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


async def _dispatch(
    body: Any,
    session: AsyncSession,
    tools: McpToolCollection,
    *,
    server_name: str,
) -> dict[str, Any]:
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        raise ServiceError("expected JSON-RPC 2.0", 400)

    request_id = body.get("id")
    method = str(body.get("method") or "")
    params = body.get("params") if isinstance(body.get("params"), dict) else {}

    if method == "initialize":
        return _rpc_result(
            request_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": server_name, "version": "0.1.0"},
            },
        )
    if method == "ping":
        return _rpc_result(request_id, {})
    if method == "tools/list":
        include_hidden = bool(params.get("include_hidden", False))
        return _rpc_result(
            request_id,
            {"tools": tools.list_specs(include_hidden=include_hidden)},
        )
    if method == "tools/call":
        name = str(params.get("name") or "").strip()
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if not name:
            return _rpc_error(request_id, -32602, "tools/call requires params.name")
        if tools.get_definition(name) is None:
            return _rpc_error(request_id, -32602, f"unknown tool: {name}")
        started = time.monotonic()
        scope, scope_token = begin_request_scope(
            request_id=uuid.uuid4().hex,
            pipeline="mcp",
            action=name,
        )
        try:
            with use_session(session):
                envelope = await tools.execute(name, arguments)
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
        return _rpc_result(request_id, envelope if isinstance(envelope, dict) else {})

    return _rpc_error(request_id, -32601, f"method not found: {method}")


async def _handle_request(
    request: Request, session: AsyncSession, tools: McpToolCollection, server_name: str
) -> dict[str, Any]:
    await _authorize(request, session)
    try:
        body = await request.json()
    except ValueError as exc:
        raise ServiceError("invalid JSON-RPC body", 400) from exc
    return await _dispatch(body, session, tools, server_name=server_name)


@router.post("/mcp")
async def mcp_endpoint(request: Request, session: SessionDep) -> dict[str, Any]:
    return await _handle_request(request, session, MCP_TOOLS, settings.app_name)


@router.post("/usage-mcp")
async def usage_mcp_endpoint(request: Request, session: SessionDep) -> dict[str, Any]:
    """Admin-only token usage / budget alert tools for ops agents."""
    return await _handle_request(
        request, session, ADMIN_USAGE_TOOLS, f"{settings.app_name} Usage"
    )
