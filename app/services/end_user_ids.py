"""Terminal-user identity: internal ``u_`` ids, scoped external ``x_`` ids and resolvers."""

from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ServiceError
from app.models.base import new_id
from app.models.end_user import EndUser
from app.services.user_memory import ensure_basic_info_skeleton

INTERNAL_PREFIX = "u_"
EXTERNAL_PREFIX = "x_"
EXTERNAL_REF_MAX = 64
END_USER_ID_RE = re.compile(r"^(?:u|x)_[0-9a-f]{32}$")
# Built-in mapping scope for admin-side debugging; it is not a real API key and
# never matches an open-API caller, so admin test users stay isolated.
ADMIN_DEBUG_SCOPE_ID = "admin_debug"
ADMIN_DEBUG_SCOPE_NAME = "后台调试（内部）"


def new_internal_id() -> str:
    """Backend-created / implicit chat user: ``u_`` + uuid4 hex (34 chars)."""
    return INTERNAL_PREFIX + new_id().replace("-", "")


WORKSTATION_REF_PREFIX = "ohapp_"


def normalize_external_ref(value: str) -> str:
    raw = unicodedata.normalize("NFKC", value or "").strip()
    if not raw:
        raise ServiceError("user_id is required", 400)
    if len(raw) > EXTERNAL_REF_MAX:
        raise ServiceError(f"user_id must be at most {EXTERNAL_REF_MAX} characters", 400)
    if any(ord(ch) < 32 for ch in raw):
        raise ServiceError("user_id contains control characters", 400)
    return raw


def _hash_secret() -> bytes:
    secret = (settings.user_id_hash_secret or "").strip()
    if not secret:
        raise ServiceError(
            "服务端未配置 OH_USER_ID_HASH_SECRET，无法映射业务 user_id", 503
        )
    return secret.encode()


def external_user_id(api_key_id: str, external_ref: str) -> str:
    """Deterministic, key-scoped id: ``x_`` + first 32 hex of HMAC-SHA256."""
    if not api_key_id:
        raise ServiceError("api_key_id is required for external user mapping", 400)
    ref = normalize_external_ref(external_ref)
    digest = hmac.new(
        _hash_secret(), f"{api_key_id}:{ref}".encode(), hashlib.sha256
    ).hexdigest()[:32]
    return EXTERNAL_PREFIX + digest


def id_kind(value: str) -> str:
    """Return ``internal`` | ``external`` | ``""``; format-only, no DB access."""
    raw = (value or "").strip()
    if not raw.startswith((INTERNAL_PREFIX, EXTERNAL_PREFIX)):
        return ""
    if not END_USER_ID_RE.fullmatch(raw):
        return ""
    return "internal" if raw.startswith(INTERNAL_PREFIX) else "external"


def _meta(source: str, api_key_id: str, external_ref: str) -> dict:
    return {
        "source": source,
        "api_key_id": api_key_id,
        "external_user_id": external_ref,
    }


async def _get_by_ref(
    session: AsyncSession, api_key_id: str, external_ref: str
) -> EndUser | None:
    return (
        await session.execute(
            select(EndUser).where(
                EndUser.api_key_id == api_key_id,
                EndUser.external_ref == external_ref,
            )
        )
    ).scalar_one_or_none()


async def _create_external(
    session: AsyncSession,
    *,
    api_key_id: str,
    external_ref: str,
    source: str,
) -> tuple[EndUser, bool]:
    user = EndUser(
        id=external_user_id(api_key_id, external_ref),
        external_ref=external_ref,
        api_key_id=api_key_id,
        basic_info=ensure_basic_info_skeleton(
            {}, meta=_meta(source, api_key_id, external_ref)
        ),
        profile="",
    )
    try:
        async with session.begin_nested():
            session.add(user)
            await session.flush()
    except IntegrityError:
        existing = await _get_by_ref(session, api_key_id, external_ref)
        if existing is None:
            raise
        return existing, False
    return user, True


async def ensure_external_user(
    session: AsyncSession,
    *,
    api_key_id: str,
    external_user_id: str,
    source: str = "open_api",
) -> tuple[EndUser, bool]:
    """Open API: input is always treated as a business id, never as an internal id."""
    _hash_secret()  # missing config fails ensure even when a mapping already exists
    ref = normalize_external_ref(external_user_id)
    existing = await _get_by_ref(session, api_key_id, ref)
    if existing is not None:
        return existing, False
    return await _create_external(
        session, api_key_id=api_key_id, external_ref=ref, source=source
    )


async def find_external_user(
    session: AsyncSession,
    *,
    api_key_id: str,
    external_user_id: str,
) -> EndUser | None:
    """Open API read-only lookup: no creation; ``None`` when unmapped."""
    ref = normalize_external_ref(external_user_id)
    return await _get_by_ref(session, api_key_id, ref)


async def resolve_user_ref(
    session: AsyncSession,
    *,
    ref: str,
    api_key_id: str = "",
    create: bool = False,
    source: str = "admin_ref",
) -> tuple[EndUser, bool]:
    """Admin entries: internal/external id first, then business id (optionally create)."""
    raw = (ref or "").strip()
    if not raw:
        raise ServiceError("用户 ID 不能为空", 400)
    if END_USER_ID_RE.fullmatch(raw):
        user = await session.get(EndUser, raw)
        if user is None:
            raise ServiceError("无效用户", 404)
        if api_key_id and user.api_key_id and user.api_key_id != api_key_id:
            raise ServiceError("无效用户", 404)
        return user, False
    if not api_key_id:
        raise ServiceError("填写业务 user_id 时必须指定 API Key 作用域", 400)
    external = normalize_external_ref(raw)
    existing = await _get_by_ref(session, api_key_id, external)
    if existing is not None:
        return existing, False
    if not create:
        raise ServiceError("无效用户", 404)
    return await _create_external(
        session, api_key_id=api_key_id, external_ref=external, source=source
    )
