from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.account.deps import AccountDep, extract_bearer, is_account_token
from app.api.account.schemas import (
    AccountUserOut,
    AuthTokenOut,
    CancelAccountIn,
    ChangePasswordIn,
    LoginIn,
    MeOut,
    OkOut,
    RefreshIn,
    RefreshOut,
    RegisterIn,
    ResetPasswordIn,
    SendCodeIn,
    SendCodeOut,
)
from app.api.deps import SessionDep
from app.core import request_context
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.timeutils import utc_iso
from app.models.device import Device
from app.services import account_cancellation, device_auth
from app.services import end_user_accounts as accounts

router = APIRouter(prefix="/auth", tags=["Account Auth"])


def _token_out(plain: str, row, account) -> AuthTokenOut:
    return AuthTokenOut(
        token=plain,
        expires_at=utc_iso(row.expires_at) or "",
        user=AccountUserOut(**accounts.account_public(account)),
    )


def _pair_out(
    access_plain: str,
    access_row,
    refresh_plain: str,
    refresh_row,
    account,
) -> dict:
    return {
        "token": access_plain,
        "expiresAt": utc_iso(access_row.expires_at) or "",
        "accessToken": access_plain,
        "accessExpiresAt": utc_iso(access_row.expires_at) or "",
        "refreshToken": refresh_plain,
        "refreshExpiresAt": utc_iso(refresh_row.expires_at) or "",
        "user": AccountUserOut(**accounts.account_public(account)).model_dump(
            by_alias=True
        ),
    }


@router.post("/code", response_model=SendCodeOut, operation_id="accountSendCode", summary="发送邮箱验证码")
async def send_code(payload: SendCodeIn, session: SessionDep) -> SendCodeOut:
    result = await accounts.send_code(session, email_raw=payload.email, scene=payload.scene)
    await session.commit()
    return SendCodeOut(**result)


@router.post("/register", operation_id="accountRegister", summary="邮箱注册")
async def register(payload: RegisterIn, session: SessionDep, request: Request):
    client = accounts.validate_client(payload.client)
    request_context.set_terminal(client)
    if client == "web":
        access_plain, access_row, refresh_plain, refresh_row, account = (
            await accounts.register_web(
                session,
                email_raw=payload.email,
                code=payload.code,
                password=payload.password,
                nickname=payload.nickname,
            )
        )
        await session.commit()
        return _pair_out(access_plain, access_row, refresh_plain, refresh_row, account)
    if settings.account_legacy_clients_upgrade_required:
        account = await accounts.register_account(
            session,
            email_raw=payload.email,
            code=payload.code,
            password=payload.password,
            nickname=payload.nickname,
        )
        ip = str((request.scope.get("client") or ("", 0))[0] or "")
        raw_enroll, enroll = await device_auth.create_enroll_session(
            session,
            user_id=account.user_id,
            client=client,
            verified=True,
            ip=ip,
        )
        await session.commit()
        return {
            "enrollRequired": True,
            "enrollId": raw_enroll,
            "expiresAt": utc_iso(enroll.expires_at) or "",
            "serverTime": device_auth.server_time(),
            "user": AccountUserOut(**accounts.account_public(account)).model_dump(
                by_alias=True
            ),
        }
    plain, token, account = await accounts.register(
        session,
        email_raw=payload.email,
        code=payload.code,
        password=payload.password,
        nickname=payload.nickname,
        client=client,
    )
    await session.commit()
    return _token_out(plain, token, account).model_dump(by_alias=True)


@router.post("/login", operation_id="accountLogin", summary="账号密码登录")
async def login(payload: LoginIn, session: SessionDep):
    client = accounts.validate_client(payload.client)
    request_context.set_terminal(client)
    if client == "web":
        access_plain, access_row, refresh_plain, refresh_row, account = (
            await accounts.login_web(
                session, account_raw=payload.account, password=payload.password
            )
        )
        await session.commit()
        return _pair_out(access_plain, access_row, refresh_plain, refresh_row, account)
    if settings.account_legacy_clients_upgrade_required:
        raise ServiceError("客户端版本过低，请升级到最新版本", 426)
    plain, token, account = await accounts.login(
        session, account_raw=payload.account, password=payload.password, client=client
    )
    await session.commit()
    return _token_out(plain, token, account).model_dump(by_alias=True)


@router.post("/refresh", response_model=RefreshOut, operation_id="accountRefresh", summary="刷新临时 token")
async def refresh(
    payload: RefreshIn,
    session: SessionDep,
    request: Request,
) -> RefreshOut:
    raw = extract_bearer(request)
    if not is_account_token(raw):
        raise ServiceError("登录已失效，请重新登录", 401)
    row = await accounts.find_token(session, raw)
    if row is None:
        raise ServiceError("登录已失效，请重新登录", 401)
    if row.client:
        request_context.set_terminal(row.client)
    if row.token_type == "refresh":
        if (
            row.client in ("app", "workstation")
            and settings.device_auth_enabled
            and settings.device_signature_required
        ):
            device = await session.get(Device, row.device_id) if row.device_id else None
            if (
                device is None
                or device.status != "active"
                or device.user_id != row.user_id
                or device.client != row.client
            ):
                raise ServiceError("设备已失效，请重新登录", 401)
            await device_auth.verify_signed_request(session, request, device=device)
        access_plain, access_row, refresh_plain, refresh_row, _account = (
            await accounts.refresh_token_pair(
                session, raw, client=payload.client or None
            )
        )
        await session.commit()
        return RefreshOut(
            token=access_plain,
            expires_at=utc_iso(access_row.expires_at) or "",
            access_token=access_plain,
            access_expires_at=utc_iso(access_row.expires_at) or "",
            refresh_token=refresh_plain,
            refresh_expires_at=utc_iso(refresh_row.expires_at) or "",
        )
    if settings.account_legacy_clients_upgrade_required:
        raise ServiceError("登录已失效，请重新登录", 401)
    plain, new_row, _account = await accounts.refresh_token(
        session, raw, client=payload.client or None
    )
    await session.commit()
    return RefreshOut(token=plain, expires_at=utc_iso(new_row.expires_at) or "")


@router.post("/logout", response_model=OkOut, operation_id="accountLogout", summary="登出")
async def logout(session: SessionDep, ctx: AccountDep, all_devices: bool = False) -> OkOut:
    if all_devices:
        await accounts.revoke_all_tokens(session, ctx.user.id)
    else:
        await accounts.revoke_family_tokens(session, family_id=ctx.token.family_id)
    await session.commit()
    return OkOut()


@router.get("/me", response_model=MeOut, operation_id="accountMe", summary="当前账号信息")
async def me(ctx: AccountDep) -> MeOut:
    account = ctx.account
    return MeOut(
        user_id=account.user_id,
        nickname=account.nickname,
        email=account.email or "",
        phone=account.phone or "",
        email_verified=account.email_verified_at is not None,
        client=ctx.token.client,
        expires_at=utc_iso(ctx.token.expires_at) or "",
        device_id=ctx.token.device_id or "",
        token_type=ctx.token.token_type,
    )


@router.post("/password/reset", response_model=OkOut, operation_id="accountResetPassword", summary="邮箱验证码重置密码")
async def reset_password(payload: ResetPasswordIn, session: SessionDep) -> OkOut:
    await accounts.reset_password(
        session, email_raw=payload.email, code=payload.code, new_password=payload.new_password
    )
    await session.commit()
    return OkOut()


@router.post("/password", response_model=OkOut, operation_id="accountChangePassword", summary="修改密码")
async def change_password(
    payload: ChangePasswordIn, session: SessionDep, ctx: AccountDep
) -> OkOut:
    await accounts.change_password(
        session,
        user_id=ctx.user.id,
        old_password=payload.old_password,
        new_password=payload.new_password,
    )
    await session.commit()
    return OkOut()


@router.post(
    "/cancel/code",
    response_model=SendCodeOut,
    operation_id="accountCancelCode",
    summary="发送注销账号验证码",
)
async def send_cancel_code(session: SessionDep, ctx: AccountDep) -> SendCodeOut:
    result = await accounts.send_cancel_code(session, user_id=ctx.account.user_id)
    await session.commit()
    return SendCodeOut(**result)


@router.post(
    "/cancel",
    response_model=OkOut,
    operation_id="accountCancel",
    summary="注销当前账号",
)
async def cancel_account(
    payload: CancelAccountIn, session: SessionDep, ctx: AccountDep
) -> OkOut:
    await account_cancellation.cancel_account(
        session, user_id=ctx.account.user_id, code=payload.code
    )
    await session.commit()
    return OkOut()


@router.post("/phone/bind", response_model=OkOut, operation_id="accountBindPhone", summary="绑定手机号（敬请期待）")
async def bind_phone() -> OkOut:
    raise ServiceError("敬请期待", 501)
