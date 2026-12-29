from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Request, Security, WebSocket
from fastapi.security import APIKeyHeader

from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.services import device_auth
from app.services.account_scope import (
    effective_agent_ids,
    effective_scenario_ids,
    is_account_token,
)
from app.services.api_keys import ApiKeyService, touch_last_used

api_key_header = APIKeyHeader(
    name="X-API-Key", scheme_name="ApiKeyAuth", auto_error=False
)


@dataclass(frozen=True)
class ApiKeyContext:
    api_key_id: str
    api_key_name: str
    operation_id: str
    allowed_operations: frozenset[str]
    allowed_agent_ids: frozenset[str]
    allowed_scenario_ids: frozenset[str]
    can_control_reasoning: bool = False
    account_user_id: str = ""
    auth_method: str = ""
    device_id: str = ""
    terminal: str = ""

    def require_agent(self, agent_id: str) -> None:
        if agent_id not in self.allowed_agent_ids:
            raise ServiceError("agent not allowed for this api key", 403)

    def require_role(self, agent_id: str, role_id: str) -> None:
        if role_id not in self.allowed_scenario_ids:
            raise ServiceError("role not allowed for this api key", 403)

    def require_reasoning_control(self) -> None:
        if not self.can_control_reasoning:
            raise ServiceError("思考模式不可变", 403)


def _context(
    auth: device_auth.AuthResult | device_auth.WsIdentity,
    operation_id: str,
) -> ApiKeyContext:
    key = auth.key
    return ApiKeyContext(
        api_key_id=key.id,
        api_key_name=key.name,
        operation_id=operation_id,
        allowed_operations=frozenset(key.allowed_operations or []),
        allowed_agent_ids=effective_agent_ids(key, auth.account),
        allowed_scenario_ids=effective_scenario_ids(key, auth.account),
        can_control_reasoning=bool(key.can_control_reasoning),
        account_user_id=auth.user.id if auth.user is not None else "",
        auth_method=auth.auth_method,
        device_id=auth.device.id if auth.device is not None else "",
        terminal=auth.terminal,
    )


def _require_operation(ctx: ApiKeyContext) -> None:
    if ctx.operation_id not in ctx.allowed_operations:
        raise ServiceError("operation not allowed for this api key", 403)


async def _authenticate_context(
    request: Request,
    raw_key: str | None,
    *,
    require_operation: bool,
) -> ApiKeyContext:
    # Deliberately no SessionDep here: SSE/WS must not hold a request-scoped
    # session open for the whole connection.
    async with SessionLocal() as session:
        operation_id = getattr(request.scope.get("route"), "operation_id", "") or ""
        if not operation_id:
            raise ServiceError("operation id is not configured", 500)
        auth = await device_auth.authenticate_api_request(
            session,
            request,
            raw_key=raw_key,
            allow_web=True,
        )
        ctx = _context(auth, operation_id)
        if require_operation or ctx.account_user_id:
            _require_operation(ctx)
    await touch_last_used(ctx.api_key_id)
    return ctx


async def get_api_key_context(
    request: Request,
    raw_key: Annotated[str | None, Security(api_key_header)] = None,
) -> ApiKeyContext:
    return await _authenticate_context(request, raw_key, require_operation=True)


async def get_api_key_context_auth_only(
    request: Request,
    raw_key: Annotated[str | None, Security(api_key_header)] = None,
) -> ApiKeyContext:
    """兼容仅需验证明文 Key 的旧接口，所有登录账号仍须授权。"""
    return await _authenticate_context(request, raw_key, require_operation=False)


def websocket_api_key(websocket: WebSocket) -> str:
    header = (websocket.headers.get("x-api-key") or "").strip()
    query = (websocket.query_params.get("apiKey") or "").strip()
    if header and query and header != query:
        raise ServiceError("api key mismatch between header and query", 401)
    return header or query


def websocket_ticket(websocket: WebSocket) -> str:
    return (
        (websocket.headers.get("x-oh-ws-ticket") or "").strip()
        or (websocket.query_params.get("ticket") or "").strip()
    )


async def authenticate_websocket(websocket: WebSocket, operation_id: str) -> ApiKeyContext:
    cached = getattr(websocket.state, "oh_ws_auth", None)
    if cached is not None and not cached.account_user_id:
        return cached
    async with SessionLocal() as session:
        auth: device_auth.AuthResult | device_auth.WsIdentity
        if cached is not None:
            auth = await device_auth.resolve_ws_account(
                session,
                user_id=cached.account_user_id,
                device_id=cached.device_id,
                client=cached.terminal,
            )
        elif ticket := websocket_ticket(websocket):
            auth = await device_auth.consume_ws_ticket(session, ticket)
        else:
            raw_key = websocket_api_key(websocket)
            if is_account_token(raw_key):
                raise ServiceError("账号登录请先换取 ws-ticket", 401)
            key = await ApiKeyService(session).authenticate(raw_key)
            auth = device_auth.AuthResult(key=key, is_api_key=True)
        ctx = _context(auth, operation_id)
        _require_operation(ctx)
    try:
        websocket.state.oh_ws_auth = ctx
    except Exception:  # noqa: BLE001 - state is best effort
        pass
    await touch_last_used(ctx.api_key_id)
    return ctx
