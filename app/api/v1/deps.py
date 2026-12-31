from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request

from app.api.deps import SessionDep
from app.core.errors import ServiceError
from app.models.api_key import ApiKey
from app.models.end_user import EndUser
from app.models.end_user_account import EndUserAccount
from app.services import device_auth
from app.services.api_keys import enforce_daily_token_limit, touch_last_used
from app.services.end_user_ids import WORKSTATION_REF_PREFIX, ensure_external_user


def _extract_token(request: Request) -> str:
    authorization = request.headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return (request.headers.get("x-api-key") or "").strip()


async def _resolve_auth(request: Request, session) -> device_auth.AuthResult:
    cached = getattr(request.state, "oh_auth", None)
    if cached is not None:
        return cached
    result = await device_auth.authenticate_api_request(
        session, request, allow_web=False
    )
    request.state.oh_auth = result
    return result


def current_auth(request: Request) -> device_auth.AuthResult | None:
    return getattr(request.state, "oh_auth", None)


async def resolve_workstation_scope(
    request: Request, session
) -> tuple[ApiKey, EndUser | None, EndUserAccount | None]:
    auth = await _resolve_auth(request, session)
    return auth.key, auth.user, auth.account


async def resolve_workstation_request(
    request: Request, session
) -> tuple[ApiKey, EndUser | None]:
    key, user, _account = await resolve_workstation_scope(request, session)
    return key, user


@dataclass(frozen=True)
class RelayAuth:
    key: ApiKey
    account: EndUserAccount | None
    auth: device_auth.AuthResult | None = None
    remaining_tokens: int | None = None


async def relay_auth(request: Request, session: SessionDep) -> RelayAuth:
    auth = await _resolve_auth(request, session)
    remaining = await enforce_daily_token_limit(session, auth.key.id, scope="relay")
    asyncio.create_task(touch_last_used(auth.key.id))
    return RelayAuth(key=auth.key, account=auth.account, auth=auth, remaining_tokens=remaining)


RelayScope = Annotated[RelayAuth, Depends(relay_auth)]


async def workstation_api_key(request: Request, session: SessionDep) -> ApiKey:
    """Authenticate a workstation key or signed device token on /v1."""
    auth = await _resolve_auth(request, session)
    if not auth.key.workstation_enabled:
        raise ServiceError("this api key is not enabled for workstation", 403)
    return auth.key


WorkstationKey = Annotated[ApiKey, Depends(workstation_api_key)]

# Memory entries owned by the desktop workstation; never shown to App callers.
WORKSTATION_SCOPE = "workstation"


async def workstation_end_user(
    request: Request, key: WorkstationKey, session: SessionDep
) -> EndUser:
    """Resolve (or create) the terminal user a workstation key maps onto."""
    auth = await _resolve_auth(request, session)
    if auth.user is not None:
        return auth.user
    ref = WORKSTATION_REF_PREFIX + key.key_hash[:40]
    user, created = await ensure_external_user(
        session, api_key_id=key.id, external_user_id=ref, source="workstation"
    )
    if created:
        await session.commit()
    return user


WorkstationUser = Annotated[EndUser, Depends(workstation_end_user)]
