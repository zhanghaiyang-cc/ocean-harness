from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request

from app.api.deps import SessionDep
from app.core import request_context
from app.core.config import settings
from app.core.errors import ServiceError
from app.models.device import Device
from app.models.end_user import EndUser
from app.models.end_user_account import EndUserAccount, EndUserToken
from app.services import device_auth
from app.services.end_user_accounts import TOKEN_PREFIX, verify_token


def extract_bearer(request: Request) -> str:
    authorization = request.headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def is_account_token(raw: str) -> bool:
    return (raw or "").strip().startswith(TOKEN_PREFIX)


@dataclass(frozen=True)
class AccountContext:
    token: EndUserToken
    user: EndUser
    account: EndUserAccount
    device: Device | None = None


async def _account_context(request: Request, session: SessionDep) -> AccountContext:
    raw = extract_bearer(request)
    if not is_account_token(raw):
        raise ServiceError("登录已失效，请重新登录", 401)
    token, user, account = await verify_token(
        session, raw, client=("app", "workstation", "web"), token_type="access"
    )
    device: Device | None = None
    if token.token_type == "legacy":
        request_context.set_auth(
            auth_method="legacy_account",
            terminal=token.client or "app",
            account_user_id=user.id,
        )
        return AccountContext(token=token, user=user, account=account, device=None)
    if token.client in ("app", "workstation"):
        device = await session.get(Device, token.device_id) if token.device_id else None
        if (
            device is None
            or device.status != "active"
            or device.user_id != user.id
            or device.client != token.client
        ):
            raise ServiceError("设备已失效，请重新登录", 401)
        if settings.device_auth_enabled and settings.device_signature_required:
            await device_auth.verify_signed_request(session, request, device=device)
        request_context.set_auth(
            auth_method="device_token",
            terminal=token.client,
            device_id=device.id,
            account_user_id=user.id,
            signed=True,
        )
    else:
        request_context.set_auth(
            auth_method="web_session",
            terminal="web",
            account_user_id=user.id,
        )
    return AccountContext(token=token, user=user, account=account, device=device)


AccountDep = Annotated[AccountContext, Depends(_account_context)]
