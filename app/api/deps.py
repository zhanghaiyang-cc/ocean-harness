from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session
from app.core.errors import ServiceError
from app.core.scoping import ensure_agent_in_scope
from app.core.security import decode_access_token
from app.models.agent import AgentScenario
from app.models.session import ChatSession
from app.models.user import AdminUser
from app.services.audit import set_current_actor
from app.services.auth import AuthService
from app.services.permissions import PermissionService

bearer = HTTPBearer(auto_error=False)

SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def get_current_user(
    request: Request,
    session: SessionDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
) -> AdminUser:
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=401, detail="missing bearer token")
    try:
        subject = decode_access_token(credentials.credentials)
        user_id = int(subject)
    except (jwt.PyJWTError, ValueError):
        raise HTTPException(status_code=401, detail="invalid or expired token") from None
    try:
        user = await AuthService(session).get_user(user_id)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    actor = f"admin:{user.id}"
    set_current_actor(actor)
    request.state.audit_actor = actor
    return user


CurrentUser = Annotated[AdminUser, Depends(get_current_user)]


@dataclass(frozen=True)
class Principal:
    user: AdminUser
    permissions: frozenset[str]
    # None means unrestricted (superuser); an empty set means no data.
    agent_scope: frozenset[str] | None

    @property
    def is_superuser(self) -> bool:
        return self.user.is_superuser

    def can(self, key: str) -> bool:
        return self.is_superuser or key in self.permissions

    def can_any(self, *keys: str) -> bool:
        if self.is_superuser:
            return True
        return any(key in self.permissions for key in keys)


async def get_principal(session: SessionDep, user: CurrentUser) -> Principal:
    service = PermissionService(session)
    return Principal(
        user=user,
        permissions=await service.permissions_for(user),
        agent_scope=await service.agent_scope_for(user),
    )


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]


def require_permission(key: str):
    async def _dependency(principal: CurrentPrincipal) -> Principal:
        if not principal.can(key):
            raise ServiceError("无权限执行该操作", 403)
        return principal

    return _dependency


def require_any_permission(*keys: str):
    async def _dependency(principal: CurrentPrincipal) -> Principal:
        if not principal.can_any(*keys):
            raise ServiceError("无权限执行该操作", 403)
        return principal

    return _dependency


async def require_superuser(principal: CurrentPrincipal) -> Principal:
    if not principal.is_superuser:
        raise ServiceError("仅超级管理员可执行该操作", 403)
    return principal


async def ensure_scenario_in_scope(
    session: AsyncSession, principal: Principal, scenario_id: str
) -> AgentScenario:
    scenario = await session.get(AgentScenario, scenario_id)
    if scenario is None:
        raise ServiceError("场景不存在", 404)
    ensure_agent_in_scope(principal.agent_scope, scenario.agent_id)
    return scenario


async def ensure_session_in_scope(
    session: AsyncSession, principal: Principal, session_id: str
) -> ChatSession:
    chat_session = await session.get(ChatSession, session_id)
    if chat_session is None:
        raise ServiceError("无效会话", 404)
    ensure_agent_in_scope(principal.agent_scope, chat_session.agent_id)
    return chat_session