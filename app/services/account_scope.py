from __future__ import annotations

from collections.abc import Collection
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.models.api_key import ApiKey
from app.models.end_user import EndUser
from app.models.end_user_account import EndUserAccount, EndUserToken
from app.services import account_default_key
from app.services.end_user_accounts import TOKEN_PREFIX, verify_token
from app.services.end_user_ids import ensure_external_user, find_external_user


class RequestScope(Protocol):
    api_key_id: str
    account_user_id: str


def is_account_token(raw: str) -> bool:
    return (raw or "").strip().startswith(TOKEN_PREFIX)


def _pick(account: EndUserAccount | None, key: ApiKey, field: str) -> list[str]:
    override = getattr(account, field) if account is not None else None
    if override is not None:
        return list(override)
    return list(getattr(key, field) or [])


def effective_agent_ids(
    key: ApiKey, account: EndUserAccount | None
) -> frozenset[str]:
    return frozenset(_pick(account, key, "allowed_agent_ids"))


def effective_scenario_ids(
    key: ApiKey, account: EndUserAccount | None
) -> frozenset[str]:
    return frozenset(_pick(account, key, "allowed_scenario_ids"))


def effective_provider_keys(
    key: ApiKey, account: EndUserAccount | None
) -> list[str]:
    return _pick(account, key, "allowed_provider_keys")


async def resolve_account_scope(
    session: AsyncSession, raw_token: str, *, client: str | Collection[str]
) -> tuple[EndUserToken, EndUser, EndUserAccount, ApiKey]:
    """Verify an access token and resolve the server-side default API key."""
    account_token, user, account = await verify_token(session, raw_token, client=client)
    key, _source = await account_default_key.get_default_key(session)
    if account_token.client == "workstation" and not key.workstation_enabled:
        raise ServiceError("this api key is not enabled for workstation", 403)
    return account_token, user, account, key


async def _load_account_user(session: AsyncSession, ctx: RequestScope, external_id: str) -> EndUser:
    ref = (external_id or "").strip()
    if ref and ref != ctx.account_user_id:
        raise ServiceError("userId does not match current account", 403)
    user = await session.get(EndUser, ctx.account_user_id)
    if user is None:
        raise ServiceError("user not found", 404)
    return user


async def find_request_user(
    session: AsyncSession, ctx: RequestScope, external_id: str
) -> EndUser | None:
    if ctx.account_user_id:
        return await _load_account_user(session, ctx, external_id)
    return await find_external_user(
        session, api_key_id=ctx.api_key_id, external_user_id=external_id
    )


async def ensure_request_user(
    session: AsyncSession, ctx: RequestScope, external_id: str
) -> EndUser:
    if ctx.account_user_id:
        return await _load_account_user(session, ctx, external_id)
    user, _ = await ensure_external_user(
        session,
        api_key_id=ctx.api_key_id,
        external_user_id=external_id,
        source="open_api",
    )
    await session.commit()
    return user
