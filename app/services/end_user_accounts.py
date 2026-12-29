from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from collections.abc import Collection
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.security import hash_password, verify_password
from app.models.base import utcnow
from app.models.end_user import EndUser
from app.models.end_user_account import (
    EmailVerificationCode,
    EndUserAccount,
    EndUserToken,
)
from app.models.end_user_cancellation import EndUserCancellation
from app.services.end_user_ids import new_internal_id

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
CLIENTS = {"app", "workstation", "web"}
SCENES = {"register", "reset_password", "device_enroll", "cancel_account"}
CODE_MAX_ATTEMPTS = 5
ACCOUNT_ACTIVE = "active"
ACCOUNT_DISABLED = "disabled"
ACCOUNT_CANCELLED = "cancelled"
ACCOUNT_BANNED_MESSAGE = "当前账号已封禁"
ACCOUNT_CANCELLED_MESSAGE = "当前账号不存在"
CANCEL_ACCOUNT_SCENE = "cancel_account"
CANCEL_DAILY_LIMIT_MESSAGE = "一天内不能重复注销账户，请次日再尝试"
CANCEL_MAX_COUNT_MESSAGE = "该邮箱已注销多个账号，无法再注册新账号"
TOKEN_PREFIX = "ohu_"


def account_block_message(account: EndUserAccount | None) -> str | None:
    if account is None:
        return "账号不可用"
    if account.status == ACCOUNT_CANCELLED:
        return ACCOUNT_CANCELLED_MESSAGE
    if account.status == ACCOUNT_DISABLED:
        return ACCOUNT_BANNED_MESSAGE
    if account.status != ACCOUNT_ACTIVE:
        return ACCOUNT_BANNED_MESSAGE
    return None


def ensure_account_active(account: EndUserAccount | None) -> EndUserAccount:
    message = account_block_message(account)
    if message is not None:
        raise ServiceError(message, 403)
    assert account is not None
    return account


def normalize_email(value: str) -> str:
    email = (value or "").strip().lower()
    if not email or len(email) > 320 or not EMAIL_RE.fullmatch(email):
        raise ServiceError("邮箱格式不正确", 400)
    return email


def normalize_phone(value: str) -> str:
    phone = re.sub(r"[\s-]", "", (value or "").strip())
    if phone.startswith("+86"):
        phone = phone[3:]
    if not PHONE_RE.fullmatch(phone):
        raise ServiceError("手机号格式不正确", 400)
    return phone


def validate_password(password: str) -> str:
    value = password or ""
    if len(value) < 8 or len(value) > 64:
        raise ServiceError("密码长度需为 8-64 位", 400)
    if not re.search(r"[A-Za-z]", value) or not re.search(r"\d", value):
        raise ServiceError("密码需同时包含字母和数字", 400)
    if len(value.encode("utf-8")) > 72:
        raise ServiceError("密码过长", 400)
    return value


def validate_client(client: str) -> str:
    value = (client or "").strip()
    if value not in CLIENTS:
        raise ServiceError("client 必须为 app、workstation 或 web", 400)
    if value == "web" and not settings.account_web_client_enabled:
        raise ServiceError("web 客户端未启用", 400)
    return value


def validate_device_client(client: str) -> str:
    value = (client or "").strip()
    if value not in {"app", "workstation"}:
        raise ServiceError("client 必须为 app 或 workstation", 400)
    return value


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def _hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def _public_account(account: EndUserAccount) -> dict:
    return {
        "userId": account.user_id,
        "nickname": account.nickname,
        "email": account.email or "",
        "phone": account.phone or "",
    }


async def get_account(session: AsyncSession, user_id: str) -> EndUserAccount | None:
    return await session.get(EndUserAccount, user_id)


async def find_by_email(session: AsyncSession, email: str) -> EndUserAccount | None:
    return (
        await session.execute(
            select(EndUserAccount).where(EndUserAccount.email == email)
        )
    ).scalar_one_or_none()


async def find_by_account(session: AsyncSession, raw: str) -> EndUserAccount | None:
    value = (raw or "").strip()
    if not value:
        return None
    if "@" in value:
        return await find_by_email(session, value.lower())
    phone = re.sub(r"[\s-]", "", value)
    if phone.startswith("+86"):
        phone = phone[3:]
    if not PHONE_RE.fullmatch(phone):
        return None
    return (
        await session.execute(
            select(EndUserAccount).where(EndUserAccount.phone == phone)
        )
    ).scalar_one_or_none()


def user_namespace(user_id: str) -> str:
    return f"acct:{user_id}"


# ---------------- email codes ----------------


async def _count_cancellations(session: AsyncSession, *, email: str) -> int:
    return int(
        (
            await session.execute(
                select(func.count(EndUserCancellation.id)).where(
                    EndUserCancellation.original_email == email
                )
            )
        ).scalar_one()
        or 0
    )


async def _has_cancellation_record(session: AsyncSession, *, email: str) -> bool:
    return (
        await session.execute(
            select(EndUserCancellation.id)
            .where(EndUserCancellation.original_email == email)
            .limit(1)
        )
    ).first() is not None


async def _issue_scene_code(
    session: AsyncSession, *, email: str, scene: str, existing: EndUserAccount | None
) -> dict:
    now = utcnow()
    cooldown = int(settings.account_email_code_cooldown_seconds)
    recent = (
        await session.execute(
            select(EmailVerificationCode)
            .where(
                EmailVerificationCode.email == email,
                EmailVerificationCode.scene == scene,
            )
            .order_by(EmailVerificationCode.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if recent is not None:
        elapsed = (now - recent.created_at).total_seconds()
        if elapsed < cooldown:
            wait = max(1, int(cooldown - elapsed))
            raise ServiceError(f"发送过于频繁，请 {wait} 秒后再试", 429)
    day_start = now - timedelta(days=1)
    daily = int(
        (
            await session.execute(
                select(func.count(EmailVerificationCode.id)).where(
                    EmailVerificationCode.email == email,
                    EmailVerificationCode.created_at >= day_start,
                )
            )
        ).scalar_one()
    )
    if daily >= int(settings.account_email_code_daily_limit):
        raise ServiceError("今日验证码发送次数已达上限", 429)
    if scene == "reset_password" and existing is None:
        # Do not reveal whether the email is registered.
        return {"sent": True, "cooldownSeconds": cooldown}
    code = f"{secrets.randbelow(1_000_000):06d}"
    row = EmailVerificationCode(
        email=email,
        scene=scene,
        code_hash=_hash_code(code),
        expires_at=now + timedelta(minutes=int(settings.account_email_code_ttl_minutes)),
    )
    session.add(row)
    await session.flush()
    await _deliver_code(email, scene, code, row.id)
    return {"sent": True, "cooldownSeconds": cooldown}


async def send_code(session: AsyncSession, *, email_raw: str, scene: str) -> dict:
    email = normalize_email(email_raw)
    scene = (scene or "").strip()
    if scene == CANCEL_ACCOUNT_SCENE:
        raise ServiceError("请先登录后获取注销验证码", 400)
    if scene not in SCENES:
        raise ServiceError("scene 必须为 register、reset_password 或 device_enroll", 400)
    existing = await find_by_email(session, email)
    if scene == "register" and existing is not None:
        raise ServiceError("该邮箱已注册", 409)
    if scene == "register" and await _count_cancellations(session, email=email) >= 2:
        raise ServiceError(CANCEL_MAX_COUNT_MESSAGE, 409)
    if scene == "device_enroll" and existing is None:
        raise ServiceError("账号不存在", 400)
    return await _issue_scene_code(
        session, email=email, scene=scene, existing=existing
    )


async def send_cancel_code(session: AsyncSession, *, user_id: str) -> dict:
    account = ensure_account_active(await session.get(EndUserAccount, user_id))
    email = (account.email or "").strip()
    if not email:
        raise ServiceError("账号未绑定邮箱", 400)
    return await _issue_scene_code(
        session, email=email, scene=CANCEL_ACCOUNT_SCENE, existing=account
    )


async def _deliver_code(email: str, scene: str, code: str, audit_hint: str) -> None:
    from app.core.database import SessionLocal
    from app.services import usage_alerts

    scene_label = {
        "register": "注册",
        "reset_password": "找回密码",
        "device_enroll": "新设备登录",
        "cancel_account": "注销账号",
    }.get(scene, scene)
    subject = "海驭验证码"
    body = (
        f"您正在进行{scene_label}操作，验证码为：{code}\n"
        f"验证码 {settings.account_email_code_ttl_minutes} 分钟内有效，请勿泄漏给他人。"
    )
    sender = settings.smtp_from or settings.smtp_username
    if not settings.smtp_host or not sender:
        raise ServiceError("邮件服务未配置，无法发送验证码", 503)
    ok, error = await asyncio.to_thread(
        usage_alerts._smtp_send, {"recipients": email}, subject=subject, body=body
    )
    if not ok:
        async with SessionLocal() as db:
            row = await db.get(EmailVerificationCode, audit_hint)
            if row is not None:
                await db.delete(row)
                await db.commit()
        raise ServiceError(f"验证码发送失败：{error or 'unknown'}", 502)


async def _consume_code(session: AsyncSession, *, email: str, scene: str, code: str) -> None:
    now = utcnow()
    row = (
        await session.execute(
            select(EmailVerificationCode)
            .where(
                EmailVerificationCode.email == email,
                EmailVerificationCode.scene == scene,
                EmailVerificationCode.consumed_at.is_(None),
            )
            .order_by(EmailVerificationCode.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None or row.expires_at <= now:
        raise ServiceError("验证码已过期或不存在，请重新获取", 400)
    if row.attempts >= CODE_MAX_ATTEMPTS:
        raise ServiceError("验证码错误次数过多，请重新获取", 400)
    if row.code_hash != _hash_code(code or ""):
        row.attempts += 1
        await session.flush()
        raise ServiceError("验证码不正确", 400)
    row.consumed_at = now
    await session.flush()


# ---------------- tokens ----------------


async def issue_token(
    session: AsyncSession, *, user_id: str, client: str, family_id: str | None = None,
    family_started_at=None,
) -> tuple[str, EndUserToken]:
    """Legacy single token (kept only for old clients behind the upgrade switch)."""
    now = utcnow()
    plain = TOKEN_PREFIX + secrets.token_urlsafe(32)
    from app.models.base import new_id

    row_id = new_id()
    row = EndUserToken(
        id=row_id,
        user_id=user_id,
        client=client,
        token_type="legacy",
        token_hash=_hash_token(plain),
        family_id=family_id or row_id,
        family_started_at=family_started_at or now,
        expires_at=now + timedelta(days=int(settings.account_token_ttl_days)),
    )
    session.add(row)
    await session.flush()
    return plain, row


async def _make_token(
    session: AsyncSession,
    *,
    user_id: str,
    client: str,
    token_type: str,
    device_id: str,
    ttl: timedelta,
    family_id: str,
    family_started_at,
) -> tuple[str, EndUserToken]:
    from app.models.base import new_id

    plain = TOKEN_PREFIX + secrets.token_urlsafe(32)
    row = EndUserToken(
        id=new_id(),
        user_id=user_id,
        client=client,
        token_type=token_type,
        device_id=device_id or "",
        token_hash=_hash_token(plain),
        family_id=family_id,
        family_started_at=family_started_at,
        expires_at=utcnow() + ttl,
    )
    session.add(row)
    await session.flush()
    return plain, row


async def issue_token_pair(
    session: AsyncSession,
    *,
    user_id: str,
    client: str,
    device_id: str = "",
    family_id: str | None = None,
    family_started_at=None,
) -> tuple[str, EndUserToken, str, EndUserToken]:
    from app.models.base import new_id

    now = utcnow()
    family = family_id or new_id()
    started = family_started_at or now
    access_plain, access_row = await _make_token(
        session,
        user_id=user_id,
        client=client,
        token_type="access",
        device_id=device_id,
        ttl=timedelta(seconds=int(settings.account_access_token_ttl_seconds)),
        family_id=family,
        family_started_at=started,
    )
    refresh_plain, refresh_row = await _make_token(
        session,
        user_id=user_id,
        client=client,
        token_type="refresh",
        device_id=device_id,
        ttl=timedelta(days=int(settings.account_refresh_token_ttl_days)),
        family_id=family,
        family_started_at=started,
    )
    return access_plain, access_row, refresh_plain, refresh_row


def _client_matches(expected: str | Collection[str] | None, actual: str) -> bool:
    if not expected:
        return True
    if isinstance(expected, str):
        return actual == expected
    return actual in expected


async def find_token(session: AsyncSession, plain: str) -> EndUserToken | None:
    raw = (plain or "").strip()
    if not raw.startswith(TOKEN_PREFIX):
        return None
    return (
        await session.execute(
            select(EndUserToken).where(EndUserToken.token_hash == _hash_token(raw))
        )
    ).scalar_one_or_none()


async def verify_token(
    session: AsyncSession,
    plain: str,
    *,
    client: str | Collection[str] | None = None,
    token_type: str | Collection[str] | None = "access",
    allow_legacy: bool | None = None,
) -> tuple[EndUserToken, EndUser, EndUserAccount]:
    raw = (plain or "").strip()
    if not raw.startswith(TOKEN_PREFIX):
        raise ServiceError("invalid account token", 401)
    row = (
        await session.execute(
            select(EndUserToken).where(EndUserToken.token_hash == _hash_token(raw))
        )
    ).scalar_one_or_none()
    if row is None:
        raise ServiceError("登录已失效，请重新登录", 401)
    account = ensure_account_active(await session.get(EndUserAccount, row.user_id))
    now = utcnow()
    if row.revoked_at is not None or row.expires_at <= now:
        raise ServiceError("登录已失效，请重新登录", 401)
    if (
        row.family_started_at
        + timedelta(days=int(settings.account_token_max_family_days))
        <= now
    ):
        raise ServiceError("登录已过期，请重新登录", 401)
    if not _client_matches(client, row.client):
        raise ServiceError("登录端不匹配", 401)
    if token_type is not None:
        allowed = {token_type} if isinstance(token_type, str) else set(token_type)
        legacy_ok = (
            settings.account_legacy_clients_upgrade_required is False
            if allow_legacy is None
            else allow_legacy
        )
        if row.token_type not in allowed and not (legacy_ok and row.token_type == "legacy"):
            raise ServiceError("登录已失效，请重新登录", 401)
    user = await session.get(EndUser, row.user_id)
    if user is None:
        raise ServiceError("账号不可用", 403)
    return row, user, account


async def refresh_token(
    session: AsyncSession,
    plain: str,
    *,
    client: str | Collection[str] | None = None,
) -> tuple[str, EndUserToken, EndUserAccount]:
    """Legacy single-token rotation (kept for old clients behind the switch)."""
    row, _user, account = await verify_token(
        session, plain, client=client, token_type="legacy", allow_legacy=True
    )
    now = utcnow()
    row.revoked_at = now
    row.revoked_reason = "rotated"
    row.last_refreshed_at = now
    await session.flush()
    new_plain, new_row = await issue_token(
        session,
        user_id=row.user_id,
        client=row.client,
        family_id=row.family_id,
        family_started_at=row.family_started_at,
    )
    row.replaced_by = new_row.id
    return new_plain, new_row, account


async def _flag_refresh_reuse(session: AsyncSession, row: EndUserToken) -> None:
    from app.models.device import Device, DeviceEvent

    now = utcnow()
    await session.execute(
        update(EndUserToken)
        .where(
            EndUserToken.family_id == row.family_id,
            EndUserToken.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoked_reason="reuse")
    )
    if row.device_id:
        device = await session.get(Device, row.device_id)
        if device is not None:
            flags = list(device.risk_flags or [])
            if "refresh_reuse" not in flags:
                flags.append("refresh_reuse")
            device.risk_flags = flags
            device.risk_level = "high"
        session.add(
            DeviceEvent(
                user_id=row.user_id,
                device_id=row.device_id,
                kind="refresh_reuse",
                title="检测到刷新令牌被重复使用",
                body="同一刷新令牌被多次使用，已吊销该设备的全部登录会话，请重新登录。",
            )
        )
    await session.commit()


async def refresh_token_pair(
    session: AsyncSession,
    plain: str,
    *,
    client: str | Collection[str] | None = None,
) -> tuple[str, EndUserToken, str, EndUserToken, EndUserAccount]:
    raw = (plain or "").strip()
    if not raw.startswith(TOKEN_PREFIX):
        raise ServiceError("登录已失效，请重新登录", 401)
    row = (
        await session.execute(
            select(EndUserToken).where(EndUserToken.token_hash == _hash_token(raw))
        )
    ).scalar_one_or_none()
    if row is None:
        raise ServiceError("登录已失效，请重新登录", 401)
    account = ensure_account_active(await session.get(EndUserAccount, row.user_id))
    if row.revoked_at is not None:
        if row.token_type == "refresh" and row.revoked_reason == "rotated":
            await _flag_refresh_reuse(session, row)
            raise ServiceError("refresh_reused: 刷新令牌已失效，请重新登录", 401)
        raise ServiceError("登录已失效，请重新登录", 401)
    now = utcnow()
    if row.expires_at <= now:
        raise ServiceError("登录已过期，请重新登录", 401)
    if (
        row.family_started_at
        + timedelta(days=int(settings.account_token_max_family_days))
        <= now
    ):
        raise ServiceError("登录已过期，请重新登录", 401)
    if row.token_type != "refresh":
        raise ServiceError("登录已失效，请重新登录", 401)
    if not _client_matches(client, row.client):
        raise ServiceError("登录端不匹配", 401)
    user = await session.get(EndUser, row.user_id)
    if user is None:
        raise ServiceError("账号不可用", 403)
    row.revoked_at = now
    row.revoked_reason = "rotated"
    row.last_refreshed_at = now
    access_plain, access_row, refresh_plain, refresh_row = await issue_token_pair(
        session,
        user_id=row.user_id,
        client=row.client,
        device_id=row.device_id or "",
        family_id=row.family_id,
        family_started_at=row.family_started_at,
    )
    row.replaced_by = refresh_row.id
    await session.flush()
    return access_plain, access_row, refresh_plain, refresh_row, account


async def revoke_family_tokens(
    session: AsyncSession, *, family_id: str, reason: str = "logout"
) -> None:
    await session.execute(
        update(EndUserToken)
        .where(
            EndUserToken.family_id == family_id,
            EndUserToken.revoked_at.is_(None),
        )
        .values(revoked_at=utcnow(), revoked_reason=reason)
    )
    await session.flush()


async def revoke_all_tokens(
    session: AsyncSession, user_id: str, *, reason: str = "admin"
) -> None:
    await session.execute(
        update(EndUserToken)
        .where(EndUserToken.user_id == user_id, EndUserToken.revoked_at.is_(None))
        .values(revoked_at=utcnow(), revoked_reason=reason)
    )
    await session.flush()


# ---------------- account lifecycle ----------------


async def register_account(
    session: AsyncSession, *, email_raw: str, code: str, password: str,
    nickname: str = "",
) -> EndUserAccount:
    email = normalize_email(email_raw)
    validate_password(password)
    if await find_by_email(session, email) is not None:
        raise ServiceError("该邮箱已注册", 409)
    if await _count_cancellations(session, email=email) >= 2:
        raise ServiceError(CANCEL_MAX_COUNT_MESSAGE, 409)
    await _consume_code(session, email=email, scene="register", code=code)
    nick = (nickname or "").strip() or email.split("@")[0]
    if len(nick) > 32:
        raise ServiceError("昵称长度不能超过 32 个字符", 400)
    user = EndUser(id=new_internal_id())
    session.add(user)
    await session.flush()
    now = utcnow()
    account = EndUserAccount(
        user_id=user.id,
        nickname=nick,
        email=email,
        email_verified_at=now,
        password_hash=hash_password(password),
        password_changed_at=now,
        last_login_at=now,
    )
    session.add(account)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ServiceError("该邮箱已注册", 409) from exc
    return account


async def register(
    session: AsyncSession, *, email_raw: str, code: str, password: str,
    nickname: str = "", client: str,
) -> tuple[str, EndUserToken, EndUserAccount]:
    client = validate_client(client)
    account = await register_account(
        session, email_raw=email_raw, code=code, password=password, nickname=nickname
    )
    plain, token = await issue_token(session, user_id=account.user_id, client=client)
    return plain, token, account


async def register_web(
    session: AsyncSession, *, email_raw: str, code: str, password: str,
    nickname: str = "",
) -> tuple[str, EndUserToken, str, EndUserToken, EndUserAccount]:
    account = await register_account(
        session, email_raw=email_raw, code=code, password=password, nickname=nickname
    )
    access_plain, access_row, refresh_plain, refresh_row = await issue_token_pair(
        session, user_id=account.user_id, client="web"
    )
    return access_plain, access_row, refresh_plain, refresh_row, account


async def authenticate_password(
    session: AsyncSession, *, account_raw: str, password: str
) -> EndUserAccount:
    account = await find_by_account(session, account_raw)
    if account is None:
        raw = (account_raw or "").strip()
        if "@" in raw and await _has_cancellation_record(
            session, email=raw.lower()
        ):
            raise ServiceError(ACCOUNT_CANCELLED_MESSAGE, 403)
        raise ServiceError("账号或密码错误", 401)
    now = utcnow()
    if account.locked_until is not None and account.locked_until > now:
        raise ServiceError("登录失败次数过多，请稍后再试", 423)
    if not verify_password(password or "", account.password_hash):
        account.failed_login_attempts += 1
        if account.failed_login_attempts >= int(settings.account_login_max_failures):
            account.locked_until = now + timedelta(
                minutes=int(settings.account_login_lock_minutes)
            )
            account.failed_login_attempts = 0
        await session.flush()
        await session.commit()
        raise ServiceError("账号或密码错误", 401)
    ensure_account_active(account)
    account.failed_login_attempts = 0
    account.locked_until = None
    account.last_login_at = now
    await session.flush()
    return account


async def login(
    session: AsyncSession, *, account_raw: str, password: str, client: str
) -> tuple[str, EndUserToken, EndUserAccount]:
    client = validate_client(client)
    account = await authenticate_password(
        session, account_raw=account_raw, password=password
    )
    plain, token = await issue_token(session, user_id=account.user_id, client=client)
    return plain, token, account


async def login_web(
    session: AsyncSession, *, account_raw: str, password: str
) -> tuple[str, EndUserToken, str, EndUserToken, EndUserAccount]:
    account = await authenticate_password(
        session, account_raw=account_raw, password=password
    )
    access_plain, access_row, refresh_plain, refresh_row = await issue_token_pair(
        session, user_id=account.user_id, client="web"
    )
    return access_plain, access_row, refresh_plain, refresh_row, account


async def change_password(
    session: AsyncSession, *, user_id: str, old_password: str, new_password: str
) -> None:
    account = await get_account(session, user_id)
    if account is None:
        raise ServiceError("账号不存在", 404)
    if not verify_password(old_password or "", account.password_hash):
        raise ServiceError("当前密码不正确", 400)
    validate_password(new_password)
    account.password_hash = hash_password(new_password)
    account.password_changed_at = utcnow()
    await session.flush()
    await revoke_all_tokens(session, user_id)


async def reset_password(
    session: AsyncSession, *, email_raw: str, code: str, new_password: str
) -> None:
    email = normalize_email(email_raw)
    validate_password(new_password)
    await _consume_code(session, email=email, scene="reset_password", code=code)
    account = await find_by_email(session, email)
    if account is None:
        raise ServiceError("账号不存在", 404)
    account.password_hash = hash_password(new_password)
    account.password_changed_at = utcnow()
    account.failed_login_attempts = 0
    account.locked_until = None
    await session.flush()
    await revoke_all_tokens(session, account.user_id)


def account_public(account: EndUserAccount) -> dict:
    return _public_account(account)
