from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.deps import CurrentUser, SessionDep, require_superuser
from app.core.errors import ServiceError
from app.core.timeutils import utc_iso
from app.services import account_default_key

router = APIRouter(
    prefix="/account-default-key",
    tags=["account-default-key"],
    dependencies=[Depends(require_superuser)],
)


class DefaultKeyUpdate(BaseModel):
    allowed_provider_keys: list[str] | None = None
    agent_daily_token_limit: int | None = None
    relay_daily_token_limit: int | None = None
    workstation_enabled: bool | None = None


async def _info(session) -> dict[str, Any]:
    try:
        key, source = await account_default_key.get_default_key(session)
    except ServiceError:
        return {"source": "none"}
    return {
        "source": source,
        "id": key.id,
        "name": key.name,
        "keyPrefix": key.key_prefix,
        "isActive": bool(key.is_active),
        "allowedProviderKeys": list(key.allowed_provider_keys or []),
        "agentDailyTokenLimit": int(key.agent_daily_token_limit or 0),
        "relayDailyTokenLimit": int(key.relay_daily_token_limit or 0),
        "workstationEnabled": bool(key.workstation_enabled),
        "isSystemDefault": bool(key.is_system_default),
        "updatedAt": utc_iso(key.updated_at) or "",
    }


@router.get("")
async def get_account_default_key(session: SessionDep) -> dict[str, Any]:
    return await _info(session)


@router.post("/ensure")
async def ensure_account_default_key(
    session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    key, plaintext, created = await account_default_key.ensure_default_key(
        session, created_by=user.id
    )
    await session.commit()
    data = await _info(session)
    if created and plaintext:
        data["key"] = plaintext
    data["created"] = created
    return data


@router.put("")
async def update_account_default_key(
    payload: DefaultKeyUpdate, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    await account_default_key.update_default_key(
        session,
        allowed_provider_keys=payload.allowed_provider_keys,
        agent_daily_token_limit=payload.agent_daily_token_limit,
        relay_daily_token_limit=payload.relay_daily_token_limit,
        workstation_enabled=payload.workstation_enabled,
        updated_by=user.id,
    )
    await session.commit()
    return await _info(session)


@router.post("/rotate")
async def rotate_account_default_key(
    session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    key, plaintext = await account_default_key.rotate_default_key(
        session, updated_by=user.id
    )
    await session.commit()
    data = await _info(session)
    data["key"] = plaintext
    return data
