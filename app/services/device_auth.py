from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from datetime import timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import request_context
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.request_context import EMPTY_BODY_SHA256
from app.models.api_key import ApiKey
from app.models.base import utcnow
from app.models.client_release import ClientRelease
from app.models.device import (
    Device,
    DeviceChallenge,
    DeviceEnrollSession,
    DeviceEvent,
    DeviceNonce,
)
from app.models.end_user import EndUser
from app.models.end_user_account import EndUserAccount, EndUserToken
from app.models.usage import LlmUsageEvent
from app.services import account_default_key
from app.services.api_keys import ApiKeyService, touch_last_used
from app.services.end_user_accounts import (
    TOKEN_PREFIX,
    _hash_token,
    ensure_account_active,
    verify_token,
)

SIGNATURE_HEADER = "x-oh-signature"
DEVICE_HEADER = "x-oh-device"
TIMESTAMP_HEADER = "x-oh-timestamp"
NONCE_HEADER = "x-oh-nonce"
WS_TICKET_HEADER = "x-oh-ws-ticket"
WS_TICKET_PREFIX = "ohwst_"
ENROLL_PREFIX = "ohe_"


# ---------------------------------------------------------------- crypto / canonical


def pubkey_fp(pubkey_b64: str) -> str:
    return hashlib.sha256(base64.b64decode(pubkey_b64)).hexdigest()


def canonical_query(raw_query: str) -> str:
    # The signature covers the exact query string transmitted on the wire.
    return raw_query or ""


def canonical_request(
    *,
    method: str,
    raw_path: str,
    raw_query: str,
    device_id: str,
    timestamp: str,
    nonce: str,
    body_sha256: str,
) -> str:
    return "\n".join(
        [
            "OH-REQ-V1",
            (method or "").upper(),
            raw_path,
            canonical_query(raw_query),
            device_id,
            timestamp,
            nonce,
            body_sha256 or EMPTY_BODY_SHA256,
        ]
    )


def canonical_enroll(
    *, nonce: str, pubkey_fingerprint: str, client: str, device_id: str = ""
) -> str:
    return "\n".join(
        ["OH-ENROLL-V1", nonce, pubkey_fingerprint, client, device_id or ""]
    )


def verify_ecdsa_signature(
    pubkey_b64: str, message: str, signature_b64: str
) -> bool:
    try:
        public_key = serialization.load_der_public_key(base64.b64decode(pubkey_b64))
        if not isinstance(public_key, ec.EllipticCurvePublicKey):
            return False
        signature = base64.b64decode(signature_b64)
        public_key.verify(
            signature, message.encode("utf-8"), ec.ECDSA(hashes.SHA256())
        )
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False
    except Exception:  # noqa: BLE001
        return False


async def _body_sha256(request) -> str:
    state = request.scope.setdefault("state", {})
    if state.get("body_hashed"):
        return str(state.get("body_sha256") or EMPTY_BODY_SHA256)
    # Routes without a body parameter never read the request body, so the
    # middleware has not hashed it yet; read it here (cached by Starlette) so
    # the digest always covers the bytes actually sent on the wire.
    body = await request.body()
    digest = hashlib.sha256(body).hexdigest() if body else EMPTY_BODY_SHA256
    state["body_sha256"] = digest
    state["body_hashed"] = True
    return digest


def _raw_path(request) -> str:
    raw = request.scope.get("raw_path")
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("latin-1")
    return request.scope.get("path") or ""


def _raw_query(request) -> str:
    raw = request.scope.get("query_string")
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("latin-1")
    return ""


def _signature_value(value: str) -> str:
    text = (value or "").strip()
    if text.lower().startswith("v1="):
        return text[3:]
    return text


async def verify_signed_request(
    session: AsyncSession, request, *, device: Device
) -> None:
    """Verify X-OH-* signature headers against the device's registered key."""
    encoding = (request.headers.get("content-encoding") or "").strip().lower()
    if encoding and encoding != "identity":
        request_context.set_auth_error("unsupported_content_encoding")
        raise ServiceError("unsupported_content_encoding", 415)
    device_header = (request.headers.get(DEVICE_HEADER) or "").strip()
    timestamp = (request.headers.get(TIMESTAMP_HEADER) or "").strip()
    nonce = (request.headers.get(NONCE_HEADER) or "").strip()
    signature = (request.headers.get(SIGNATURE_HEADER) or "").strip()
    if not (device_header and timestamp and nonce and signature):
        request_context.set_auth_error("signature_required")
        raise ServiceError("signature_required: 缺少设备签名", 401)
    if device_header != device.id:
        request_context.set_auth_error("device_mismatch")
        raise ServiceError("device_mismatch: 设备与令牌不匹配", 401)
    try:
        ts_value = int(timestamp)
    except ValueError:
        request_context.set_auth_error("timestamp_invalid")
        raise ServiceError("timestamp_invalid", 401) from None
    window = max(30, int(settings.device_signature_window_seconds))
    if abs(int(time.time()) - ts_value) > window:
        request_context.set_auth_error("timestamp_skew")
        raise ServiceError("timestamp_skew: 请求时间戳超出允许范围", 401)
    if not (8 <= len(nonce) <= 64):
        request_context.set_auth_error("nonce_invalid")
        raise ServiceError("nonce_invalid", 401)
    canonical = canonical_request(
        method=request.method,
        raw_path=_raw_path(request),
        raw_query=_raw_query(request),
        device_id=device.id,
        timestamp=timestamp,
        nonce=nonce,
        body_sha256=await _body_sha256(request),
    )
    if not verify_ecdsa_signature(
        device.pubkey_b64, canonical, _signature_value(signature)
    ):
        request_context.set_auth_error("signature_invalid")
        raise ServiceError("signature_invalid: 请求签名校验失败", 401)
    now = utcnow()
    try:
        async with session.begin_nested():
            session.add(DeviceNonce(device_id=device.id, nonce=nonce, created_at=now))
            await session.flush()
    except IntegrityError:
        request_context.set_auth_error("nonce_replayed")
        raise ServiceError("nonce_replayed: 请求被重复提交", 401) from None
    device.last_seen_at = now
    device.last_ip = str((request.scope.get("client") or ("", 0))[0] or "")[:64]
    request_context.set_auth(signed=True)


# ---------------------------------------------------------------- enroll session / challenges


async def create_enroll_session(
    session: AsyncSession, *, user_id: str, client: str, verified: bool = False, ip: str = ""
) -> tuple[str, DeviceEnrollSession]:
    from app.models.base import new_id

    raw = ENROLL_PREFIX + secrets.token_urlsafe(24)
    now = utcnow()
    row = DeviceEnrollSession(
        id=new_id(),
        session_hash=_hash_token(raw),
        user_id=user_id,
        client=client,
        verified=verified,
        expires_at=now
        + timedelta(seconds=int(settings.device_login_session_ttl_seconds)),
        ip=ip[:64],
        created_at=now,
    )
    session.add(row)
    await session.flush()
    return raw, row


async def require_enroll_session(
    session: AsyncSession, raw: str
) -> DeviceEnrollSession:
    value = (raw or "").strip()
    if not value:
        raise ServiceError("入网会话无效，请重新登录", 400)
    row = (
        await session.execute(
            select(DeviceEnrollSession).where(
                DeviceEnrollSession.session_hash == _hash_token(value)
            )
        )
    ).scalar_one_or_none()
    now = utcnow()
    if row is None or row.consumed_at is not None or row.expires_at <= now:
        raise ServiceError("入网会话已过期，请重新登录", 400)
    return row


async def create_challenge(
    session: AsyncSession,
    *,
    purpose: str,
    user_id: str,
    client: str,
    device_id: str = "",
    ttl_seconds: int | None = None,
    nonce: str | None = None,
    ticket_hash: str = "",
) -> DeviceChallenge:
    from app.models.base import new_id

    now = utcnow()
    if ttl_seconds is None:
        ttl_seconds = int(settings.device_challenge_ttl_seconds)
    row = DeviceChallenge(
        id=new_id(),
        purpose=purpose,
        user_id=user_id,
        client=client,
        device_id=device_id or "",
        nonce=nonce if nonce is not None else secrets.token_urlsafe(24),
        ticket_hash=ticket_hash,
        expires_at=now + timedelta(seconds=max(10, int(ttl_seconds))),
        created_at=now,
    )
    session.add(row)
    await session.flush()
    return row


async def require_challenge(
    session: AsyncSession, challenge_id: str, *, purpose: str | tuple[str, ...]
) -> DeviceChallenge:
    row = await session.get(DeviceChallenge, (challenge_id or "").strip())
    purposes = (purpose,) if isinstance(purpose, str) else tuple(purpose)
    now = utcnow()
    if (
        row is None
        or row.purpose not in purposes
        or row.consumed_at is not None
        or row.expires_at <= now
    ):
        raise ServiceError("挑战已失效，请重试", 400)
    return row


async def consume_challenge(session: AsyncSession, row: DeviceChallenge) -> None:
    result = await session.execute(
        update(DeviceChallenge)
        .where(
            DeviceChallenge.id == row.id,
            DeviceChallenge.consumed_at.is_(None),
        )
        .values(consumed_at=utcnow())
    )
    if int(result.rowcount or 0) != 1:
        raise ServiceError("挑战已失效，请重试", 400)
    await session.flush()


def server_time() -> int:
    return int(time.time())


# ---------------------------------------------------------------- ws ticket


async def issue_ws_ticket(
    session: AsyncSession, *, user_id: str, client: str, device_id: str = ""
) -> tuple[str, DeviceChallenge]:
    plain = WS_TICKET_PREFIX + secrets.token_urlsafe(32)
    row = await create_challenge(
        session,
        purpose="ws_ticket",
        user_id=user_id,
        client=client,
        device_id=device_id,
        ttl_seconds=int(settings.device_ws_ticket_ttl_seconds),
        nonce="",
        ticket_hash=_hash_token(plain),
    )
    return plain, row


@dataclass
class WsIdentity:
    key: ApiKey
    user: EndUser | None
    account: EndUserAccount | None
    device: Device | None
    client: str
    terminal: str
    auth_method: str
    is_api_key: bool = False


async def consume_ws_ticket(
    session: AsyncSession, ticket: str, *, expected_client: str | None = None
) -> WsIdentity:
    value = (ticket or "").strip()
    if not value.startswith(WS_TICKET_PREFIX):
        raise ServiceError("无效的 ws ticket", 401)
    row = (
        await session.execute(
            select(DeviceChallenge).where(
                DeviceChallenge.ticket_hash == _hash_token(value),
                DeviceChallenge.purpose == "ws_ticket",
            )
        )
    ).scalar_one_or_none()
    now = utcnow()
    if row is None or row.consumed_at is not None or row.expires_at <= now:
        raise ServiceError("ws ticket 已失效", 401)
    result = await session.execute(
        update(DeviceChallenge)
        .where(
            DeviceChallenge.id == row.id,
            DeviceChallenge.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    if int(result.rowcount or 0) != 1:
        raise ServiceError("ws ticket 已失效", 401)
    if expected_client and row.client != expected_client:
        raise ServiceError("登录端不匹配", 401)
    identity = await resolve_ws_account(
        session, user_id=row.user_id, device_id=row.device_id, client=row.client
    )
    await session.commit()
    return identity


async def resolve_ws_account(
    session: AsyncSession, *, user_id: str, device_id: str, client: str
) -> WsIdentity:
    """Refresh web or device account grants without consuming a second ticket."""
    key, _source = await account_default_key.get_default_key(session)
    device = None
    if client != "web":
        device = await session.get(Device, device_id)
        if (
            device is None
            or device.status != "active"
            or device.user_id != user_id
            or device.client != client
        ):
            raise ServiceError("设备已失效，请重新登录", 401)
    if client == "workstation" and not key.workstation_enabled:
        raise ServiceError("this api key is not enabled for workstation", 403)
    user = await session.get(EndUser, user_id)
    account = ensure_account_active(await session.get(EndUserAccount, user_id))
    if user is None:
        raise ServiceError("账号不可用", 403)
    return WsIdentity(
        key=key,
        user=user,
        account=account,
        device=device,
        client=client,
        terminal=client,
        auth_method="web_session" if client == "web" else "device_token",
    )


# ---------------------------------------------------------------- request authentication


@dataclass
class AuthResult:
    key: ApiKey
    token: EndUserToken | None = None
    user: EndUser | None = None
    account: EndUserAccount | None = None
    device: Device | None = None
    auth_method: str = "api_key"
    terminal: str = "open-api"
    is_api_key: bool = False


def _bearer_from_request(request) -> str:
    authorization = request.headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def _touch(key_id: str) -> None:
    try:
        asyncio.create_task(touch_last_used(key_id))
    except RuntimeError:
        pass


async def _enforce_device_limits(session: AsyncSession, device: Device) -> None:
    limit = 0
    now = utcnow()
    if device.attestation_status != "verified" and int(settings.device_unverified_daily_tokens) > 0:
        limit = int(settings.device_unverified_daily_tokens)
    new_hours = int(settings.device_new_device_hours)
    if (
        new_hours > 0
        and device.created_at is not None
        and device.created_at > now - timedelta(hours=new_hours)
        and int(settings.device_new_device_daily_tokens) > 0
    ):
        candidate = int(settings.device_new_device_daily_tokens)
        limit = min(limit, candidate) if limit > 0 else candidate
    if limit <= 0:
        return
    start = now - timedelta(days=1)
    used = int(
        (
            await session.execute(
                select(func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0)).where(
                    LlmUsageEvent.device_id == device.id,
                    LlmUsageEvent.occurred_at >= start,
                )
            )
        ).scalar_one()
        or 0
    )
    if used >= limit:
        raise ServiceError("当前设备今日用量已达上限，请稍后再试", 429)


async def authenticate_api_request(
    session: AsyncSession,
    request,
    *,
    raw_key: str | None = None,
    allow_web: bool = False,
) -> AuthResult:
    """Resolve raw API key, device token (signed) or web session (unsigned)."""
    bearer = _bearer_from_request(request)
    token_plain = bearer if bearer.startswith(TOKEN_PREFIX) else ""
    if token_plain:
        row, user, account = await verify_token(
            session,
            token_plain,
            client=("app", "workstation", "web"),
            token_type="access",
        )
        if row.client == "web":
            if not allow_web:
                request_context.set_auth_error("web_not_allowed")
                raise ServiceError("该接口不支持网页端登录", 403)
            key, _source = await account_default_key.get_default_key(session)
            request_context.set_auth(
                auth_method="web_session",
                terminal="web",
                account_user_id=user.id,
                api_key_id=key.id,
                api_key_prefix=key.key_prefix,
            )
            _touch(key.id)
            return AuthResult(
                key=key,
                token=row,
                user=user,
                account=account,
                auth_method="web_session",
                terminal="web",
            )
        if row.token_type == "legacy":
            # Old single-token clients only exist while the upgrade switch is off.
            key, _source = await account_default_key.get_default_key(session)
            if row.client == "workstation" and not key.workstation_enabled:
                raise ServiceError("this api key is not enabled for workstation", 403)
            request_context.set_auth(
                auth_method="legacy_account",
                terminal=row.client or "app",
                account_user_id=user.id,
                api_key_id=key.id,
                api_key_prefix=key.key_prefix,
            )
            _touch(key.id)
            return AuthResult(
                key=key,
                token=row,
                user=user,
                account=account,
                auth_method="legacy_account",
                terminal=row.client or "app",
            )
        device = await session.get(Device, row.device_id) if row.device_id else None
        if (
            device is None
            or device.status != "active"
            or device.user_id != row.user_id
            or device.client != row.client
        ):
            request_context.set_auth_error("device_invalid")
            raise ServiceError("设备已失效，请重新登录", 401)
        if settings.device_signature_required and settings.device_auth_enabled:
            await verify_signed_request(session, request, device=device)
        key, _source = await account_default_key.get_default_key(session)
        if row.client == "workstation" and not key.workstation_enabled:
            raise ServiceError("this api key is not enabled for workstation", 403)
        await _enforce_device_limits(session, device)
        terminal = "workstation" if row.client == "workstation" else "app"
        request_context.set_auth(
            auth_method="device_token",
            terminal=terminal,
            device_id=device.id,
            account_user_id=user.id,
            api_key_id=key.id,
            api_key_prefix=key.key_prefix,
            signed=bool(settings.device_signature_required and settings.device_auth_enabled),
        )
        _touch(key.id)
        return AuthResult(
            key=key,
            token=row,
            user=user,
            account=account,
            device=device,
            auth_method="device_token",
            terminal=terminal,
        )
    header_key = (request.headers.get("x-api-key") or "").strip()
    raw = (raw_key or bearer or header_key or "").strip()
    if raw.startswith(TOKEN_PREFIX):
        request_context.set_auth_error("invalid_token_type")
        raise ServiceError("登录已失效，请重新登录", 401)
    key = await ApiKeyService(session).authenticate(raw)
    request_context.set_auth(
        auth_method="api_key",
        terminal="open-api",
        api_key_id=key.id,
        api_key_prefix=key.key_prefix,
        is_api_key=True,
    )
    _touch(key.id)
    return AuthResult(key=key, auth_method="api_key", terminal="open-api", is_api_key=True)


# ---------------------------------------------------------------- device helpers


def device_public(device: Device) -> dict:
    return {
        "id": device.id,
        "client": device.client,
        "platform": device.platform,
        "deviceName": device.device_name,
        "model": device.model,
        "osVersion": device.os_version,
        "appVersion": device.app_version,
        "appVersionCode": device.app_version_code,
        "packageName": device.package_name,
        "certSha256": device.cert_sha256,
        "installSha256": device.install_sha256,
        "installHashMatch": bool(device.install_hash_match),
        "attestationLevel": device.attestation_level,
        "attestationStatus": device.attestation_status,
        "riskLevel": device.risk_level,
        "riskFlags": list(device.risk_flags or []),
        "status": device.status,
        "lastSeenAt": device.last_seen_at.isoformat() if device.last_seen_at else None,
        "lastIp": device.last_ip,
        "createdAt": device.created_at.isoformat() if device.created_at else None,
    }


def _append_flag(device: Device, flag: str, level: str = "warning") -> None:
    flags = list(device.risk_flags or [])
    if flag not in flags:
        flags.append(flag)
    device.risk_flags = flags
    order = {"normal": 0, "warning": 1, "high": 2}
    if order.get(level, 0) > order.get(device.risk_level, 0):
        device.risk_level = level


async def latest_release_sha256(session: AsyncSession, sha256: str) -> bool:
    value = (sha256 or "").strip().lower()
    if not value:
        return False
    row = (
        await session.execute(
            select(ClientRelease.id).where(ClientRelease.sha256 == value).limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def create_device(
    session: AsyncSession,
    *,
    user_id: str,
    client: str,
    payload: dict,
    pubkey_b64: str,
    attestation,
) -> Device:
    from app.models.base import new_id

    device = Device(
        id=new_id(),
        user_id=user_id,
        api_key_id="",
        client=client,
        platform=str(payload.get("platform") or "")[:16],
        device_name=str(payload.get("deviceName") or payload.get("name") or "")[:128],
        model=str(payload.get("model") or "")[:128],
        os_version=str(payload.get("osVersion") or "")[:64],
        app_version=str(payload.get("appVersion") or "")[:64],
        app_version_code=int(payload.get("appVersionCode") or 0),
        package_name=str(payload.get("packageName") or "")[:128],
        cert_sha256=str(payload.get("certSha256") or "").lower()[:64],
        install_sha256=str(payload.get("installSha256") or "").lower()[:64],
        pubkey_fp=pubkey_fp(pubkey_b64),
        pubkey_b64=pubkey_b64,
        key_alg=str(payload.get("keyAlg") or "ES256")[:16],
        attestation_level=attestation.level,
        attestation_status=attestation.status,
        attestation_detail=attestation.detail or None,
        attestation_verified_at=utcnow() if attestation.status == "verified" else None,
        risk_level="normal",
        risk_flags=None,
        status="active",
    )
    if attestation.risk_flag:
        _append_flag(device, attestation.risk_flag, "warning")
    if device.platform and device.install_sha256:
        matched = await latest_release_sha256(session, device.install_sha256)
        device.install_hash_match = matched
        if not matched:
            _append_flag(device, "install_hash_mismatch", "warning")
    session.add(device)
    await session.flush()
    return device


async def revoke_device(
    session: AsyncSession, device: Device, *, reason: str = "admin"
) -> None:
    now = utcnow()
    device.status = "revoked"
    device.revoked_at = now
    device.revoked_reason = reason[:64]
    await session.execute(
        update(EndUserToken)
        .where(
            EndUserToken.device_id == device.id,
            EndUserToken.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoked_reason=reason)
    )
    session.add(
        DeviceEvent(
            user_id=device.user_id,
            device_id=device.id,
            kind="device_revoked",
            title="设备已被下线",
            body="该设备上的登录会话已被移除，需重新验证后登录。",
        )
    )
    await session.flush()


async def touch_device_seen(
    session: AsyncSession, device: Device, ip: str = "", user_agent: str = ""
) -> None:
    now = utcnow()
    if (
        device.last_seen_at is None
        or (now - device.last_seen_at).total_seconds() > 60
    ):
        device.last_seen_at = now
        device.last_ip = ip[:64] or device.last_ip
        await session.flush()
