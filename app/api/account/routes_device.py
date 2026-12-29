from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Request
from sqlalchemy import func, select, update

from app.api.account.deps import AccountDep, extract_bearer, is_account_token
from app.api.account.schemas import (
    AccountUserOut,
    DeviceChallengeIn,
    DeviceCodeIn,
    DeviceLoginIn,
    DeviceRegisterIn,
    DeviceTokenIn,
)
from app.api.deps import SessionDep
from app.core import request_context
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.timeutils import utc_iso
from app.models.base import utcnow
from app.models.device import Device, DeviceEvent
from app.models.end_user_account import EndUserAccount
from app.services import account_default_key, device_attestation, device_auth
from app.services import end_user_accounts as accounts

router = APIRouter(tags=["Account Device"])


def _client_ip(request: Request) -> str:
    client = request.scope.get("client") or ("", 0)
    return str(client[0] or "")[:64]


def _user_public(account: EndUserAccount) -> dict:
    return AccountUserOut(**accounts.account_public(account)).model_dump(by_alias=True)


def _token_pair(
    access_plain: str,
    access_row,
    refresh_plain: str,
    refresh_row,
    account: EndUserAccount,
) -> dict:
    return {
        "token": access_plain,
        "expiresAt": utc_iso(access_row.expires_at) or "",
        "accessToken": access_plain,
        "accessExpiresAt": utc_iso(access_row.expires_at) or "",
        "refreshToken": refresh_plain,
        "refreshExpiresAt": utc_iso(refresh_row.expires_at) or "",
        "user": _user_public(account),
    }


def _mask_email(email: str) -> str:
    value = (email or "").strip()
    if "@" not in value:
        return value[:2] + "***" if value else ""
    name, domain = value.split("@", 1)
    return (name[:1] or "*") + "***@" + domain


@router.post("/device/login", operation_id="deviceLogin", summary="客户端账号密码登录（设备入网前置）")
async def device_login(
    payload: DeviceLoginIn, session: SessionDep, request: Request
) -> dict:
    client = accounts.validate_device_client(payload.client)
    request_context.set_terminal(client)
    account = await accounts.authenticate_password(
        session, account_raw=payload.account, password=payload.password
    )
    device_id = (payload.device_id or "").strip()
    if device_id:
        device = await session.get(Device, device_id)
        if (
            device is not None
            and device.status == "active"
            and device.user_id == account.user_id
            and device.client == client
        ):
            challenge = await device_auth.create_challenge(
                session,
                purpose="login",
                user_id=account.user_id,
                client=client,
                device_id=device.id,
            )
            await session.commit()
            return {
                "knownDevice": True,
                "challengeId": challenge.id,
                "nonce": challenge.nonce,
                "expiresAt": utc_iso(challenge.expires_at) or "",
                "serverTime": device_auth.server_time(),
                "deviceId": device.id,
                "user": _user_public(account),
            }
    raw_enroll, enroll = await device_auth.create_enroll_session(
        session,
        user_id=account.user_id,
        client=client,
        verified=False,
        ip=_client_ip(request),
    )
    await session.commit()
    return {
        "knownDevice": False,
        "enrollId": raw_enroll,
        "expiresAt": utc_iso(enroll.expires_at) or "",
        "serverTime": device_auth.server_time(),
        "emailHint": _mask_email(account.email or ""),
        "user": _user_public(account),
    }


@router.post("/device/code", operation_id="deviceSendCode", summary="发送新设备登录验证码")
async def device_code(payload: DeviceCodeIn, session: SessionDep) -> dict:
    enroll = await device_auth.require_enroll_session(session, payload.enroll_id)
    account = accounts.ensure_account_active(
        await session.get(EndUserAccount, enroll.user_id)
    )
    if not account.email:
        raise ServiceError("账号未绑定邮箱", 400)
    result = await accounts.send_code(
        session, email_raw=account.email, scene="device_enroll"
    )
    await session.commit()
    return result


@router.post("/device/challenge", operation_id="deviceChallenge", summary="换取设备注册挑战")
async def device_challenge(
    payload: DeviceChallengeIn, session: SessionDep
) -> dict:
    enroll = await device_auth.require_enroll_session(session, payload.enroll_id)
    account = accounts.ensure_account_active(
        await session.get(EndUserAccount, enroll.user_id)
    )
    if not enroll.verified:
        if not (payload.code or "").strip():
            raise ServiceError("请输入邮箱验证码", 400)
        await accounts._consume_code(
            session, email=account.email or "", scene="device_enroll", code=payload.code
        )
        enroll.verified = True
    challenge = await device_auth.create_challenge(
        session,
        purpose="enroll",
        user_id=account.user_id,
        client=enroll.client,
    )
    enroll.consumed_at = utcnow()
    await session.commit()
    return {
        "challengeId": challenge.id,
        "nonce": challenge.nonce,
        "expiresAt": utc_iso(challenge.expires_at) or "",
        "serverTime": device_auth.server_time(),
        "client": enroll.client,
    }


@router.post("/device/register", operation_id="deviceRegister", summary="注册新设备并签发令牌")
async def device_register(
    payload: DeviceRegisterIn, session: SessionDep, request: Request
) -> dict:
    challenge = await device_auth.require_challenge(
        session, payload.challenge_id, purpose="enroll"
    )
    client = challenge.client
    account = accounts.ensure_account_active(
        await session.get(EndUserAccount, challenge.user_id)
    )
    request_context.set_terminal(client)
    fingerprint = device_auth.pubkey_fp(payload.pubkey)
    canonical = device_auth.canonical_enroll(
        nonce=challenge.nonce,
        pubkey_fingerprint=fingerprint,
        client=client,
        device_id="",
    )
    if not device_auth.verify_ecdsa_signature(
        payload.pubkey, canonical, payload.signature
    ):
        raise ServiceError("signature_invalid: 设备签名校验失败", 400)
    active_count = int(
        (
            await session.execute(
                select(func.count(Device.id)).where(
                    Device.user_id == account.user_id,
                    Device.status == "active",
                )
            )
        ).scalar_one()
        or 0
    )
    if active_count >= int(settings.device_max_per_account):
        raise ServiceError("设备数量已达上限，请先在设备管理中下线旧设备", 400)

    info = payload.device
    info_payload = {
        "platform": info.platform,
        "deviceName": info.device_name,
        "model": info.model,
        "osVersion": info.os_version,
        "appVersion": info.app_version,
        "appVersionCode": info.app_version_code,
        "packageName": info.package_name,
        "certSha256": info.cert_sha256,
        "installSha256": info.install_sha256,
        "keyAlg": payload.key_alg,
    }
    if client == "app":
        attestation = device_attestation.verify_android_attestation(
            list(payload.attestation_chain or []),
            nonce=challenge.nonce,
            expected_pubkey_b64=payload.pubkey,
        )
        if attestation.status == "verified":
            cert = str(attestation.detail.get("cert_sha256") or "")
            if cert:
                info_payload["certSha256"] = cert
            info_payload["packageName"] = settings.device_attestation_package_name
    else:
        attestation = device_attestation.AttestationResult(
            detail={"reason": "workstation_no_hardware_attestation"}
        )
    device = await device_auth.create_device(
        session,
        user_id=account.user_id,
        client=client,
        payload=info_payload,
        pubkey_b64=payload.pubkey,
        attestation=attestation,
    )
    try:
        default_key, _source = await account_default_key.get_default_key(session)
        device.api_key_id = default_key.id
    except ServiceError:
        device.api_key_id = ""
    await device_auth.consume_challenge(session, challenge)
    access_plain, access_row, refresh_plain, refresh_row = (
        await accounts.issue_token_pair(
            session, user_id=account.user_id, client=client, device_id=device.id
        )
    )
    device.last_seen_at = utcnow()
    device.last_ip = _client_ip(request)
    session.add(
        DeviceEvent(
            user_id=account.user_id,
            device_id=device.id,
            kind="new_device_enrolled",
            title="新设备登录提醒",
            body=(
                f"你的账号在新设备上登录：{device.device_name or device.model or device.platform}"
                f"（{client}，IP {device.last_ip or '-'}）。如非本人操作，请立即下线该设备。"
            ),
        )
    )
    await session.commit()
    result = _token_pair(access_plain, access_row, refresh_plain, refresh_row, account)
    result["device"] = device_auth.device_public(device)
    result["serverTime"] = device_auth.server_time()
    return result


@router.post("/device/token", operation_id="deviceToken", summary="已注册设备换取令牌")
async def device_token(
    payload: DeviceTokenIn, session: SessionDep, request: Request
) -> dict:
    challenge = await device_auth.require_challenge(
        session, payload.challenge_id, purpose="login"
    )
    if challenge.device_id != payload.device_id:
        raise ServiceError("设备与挑战不匹配", 400)
    device = await session.get(Device, payload.device_id)
    if (
        device is None
        or device.status != "active"
        or device.user_id != challenge.user_id
        or device.client != challenge.client
    ):
        raise ServiceError("设备已失效，请重新登录", 401)
    canonical = device_auth.canonical_enroll(
        nonce=challenge.nonce,
        pubkey_fingerprint=device.pubkey_fp,
        client=device.client,
        device_id=device.id,
    )
    if not device_auth.verify_ecdsa_signature(
        device.pubkey_b64, canonical, payload.signature
    ):
        raise ServiceError("signature_invalid: 设备签名校验失败", 400)
    account = accounts.ensure_account_active(
        await session.get(EndUserAccount, device.user_id)
    )
    request_context.set_terminal(device.client)
    await device_auth.consume_challenge(session, challenge)
    access_plain, access_row, refresh_plain, refresh_row = (
        await accounts.issue_token_pair(
            session,
            user_id=device.user_id,
            client=device.client,
            device_id=device.id,
        )
    )
    device.last_seen_at = utcnow()
    device.last_ip = _client_ip(request)
    await session.commit()
    result = _token_pair(access_plain, access_row, refresh_plain, refresh_row, account)
    result["device"] = device_auth.device_public(device)
    result["serverTime"] = device_auth.server_time()
    return result


@router.get("/devices", operation_id="deviceList", summary="当前账号的设备列表")
async def list_devices(session: SessionDep, ctx: AccountDep) -> dict:
    rows = (
        await session.execute(
            select(Device)
            .where(Device.user_id == ctx.user.id)
            .order_by(Device.created_at.desc())
        )
    ).scalars().all()
    current_id = ctx.token.device_id or ""
    items = []
    for device in rows:
        item = device_auth.device_public(device)
        item["current"] = bool(current_id and device.id == current_id)
        items.append(item)
    return {"items": items, "total": len(items)}


@router.delete("/devices/{device_id}", operation_id="deviceRevoke", summary="下线指定设备")
async def revoke_device(device_id: str, session: SessionDep, ctx: AccountDep) -> dict:
    device = await session.get(Device, device_id)
    if device is None or device.user_id != ctx.user.id:
        raise ServiceError("设备不存在", 404)
    if device.status != "revoked":
        await device_auth.revoke_device(session, device, reason="user")
        await session.commit()
    return {"ok": True, "deviceId": device.id}


@router.get("/devices/events", operation_id="deviceEvents", summary="设备安全事件 / 通知")
async def list_device_events(
    session: SessionDep, ctx: AccountDep, limit: int = 50
) -> dict:
    rows = (
        await session.execute(
            select(DeviceEvent)
            .where(DeviceEvent.user_id == ctx.user.id)
            .order_by(DeviceEvent.created_at.desc())
            .limit(max(1, min(limit, 100)))
        )
    ).scalars().all()
    return {
        "items": [
            {
                "id": row.id,
                "deviceId": row.device_id,
                "kind": row.kind,
                "title": row.title,
                "body": row.body,
                "read": row.read_at is not None,
                "createdAt": utc_iso(row.created_at) or "",
            }
            for row in rows
        ]
    }


@router.post("/devices/read", operation_id="deviceEventsRead", summary="标记设备事件已读")
async def read_device_events(session: SessionDep, ctx: AccountDep) -> dict:
    await session.execute(
        update(DeviceEvent)
        .where(DeviceEvent.user_id == ctx.user.id, DeviceEvent.read_at.is_(None))
        .values(read_at=utcnow())
    )
    await session.commit()
    return {"ok": True}


@router.post("/ws-ticket", operation_id="wsTicket", summary="换取 WebSocket 一次性 ticket")
async def ws_ticket(session: SessionDep, request: Request) -> dict:
    raw = extract_bearer(request)
    if not is_account_token(raw):
        raise ServiceError("登录已失效，请重新登录", 401)
    token_row, user, account = await accounts.verify_token(
        session, raw, client=("app", "workstation", "web"), token_type="access"
    )
    if token_row.client == "web":
        ticket, row = await device_auth.issue_ws_ticket(
            session, user_id=user.id, client="web", device_id=""
        )
        await session.commit()
        return {"ticket": ticket, "expiresAt": utc_iso(row.expires_at) or ""}
    device = await session.get(Device, token_row.device_id) if token_row.device_id else None
    if (
        device is None
        or device.status != "active"
        or device.user_id != user.id
        or device.client != token_row.client
    ):
        raise ServiceError("设备已失效，请重新登录", 401)
    if settings.device_signature_required and settings.device_auth_enabled:
        await device_auth.verify_signed_request(session, request, device=device)
    ticket, row = await device_auth.issue_ws_ticket(
        session, user_id=user.id, client=token_row.client, device_id=device.id
    )
    await session.commit()
    return {"ticket": ticket, "expiresAt": utc_iso(row.expires_at) or ""}
