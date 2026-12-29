"""Audit write core: actor contextvar, sanitizing, and the record/purge helpers.

Record functions never commit on their own: ``record_change`` is folded into the
caller's transaction so an audit row exists iff the change persisted, while
``record_login`` / ``record_request`` are called with an independent session and
the caller commits. Errors always degrade to a warning — audit must not take
business down.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import delete

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.audit import AdminAuditLog, AdminLoginLog, AdminRequestLog
from app.models.base import utcnow

_actor: ContextVar[str] = ContextVar("audit_actor", default="anonymous")

_SENSITIVE_SUFFIXES = ("cipher", "hint", "hash")

# Columns never written into audit changes; matched by explicit name or suffix.
_EXPLICIT_SENSITIVE: frozenset[str] = frozenset(
    {
        "ciphertext",
        "password_hash",
        "headers_hint",
        "values_hint",
        "api_key_hint",
        "key_hash",
        "oauth_state_hash",
        "fingerprint",
    }
)

SENSITIVE_COLUMNS: frozenset[str] = frozenset(
    {
        "api_key_cipher",
        "headers_cipher",
        "oauth_token_cipher",
        "oauth_pending_cipher",
        "headers_hint",
        "values_hint",
        "api_key_hint",
        "key_hash",
        "password_hash",
        "oauth_state_hash",
        "ciphertext",
        "fingerprint",
    }
)


def set_current_actor(actor: str) -> None:
    _actor.set(actor)


def current_actor() -> str:
    return _actor.get()


def reset_current_actor() -> None:
    _actor.set("anonymous")


def _is_sensitive(name: str) -> bool:
    return name in _EXPLICIT_SENSITIVE or any(
        suffix in name for suffix in _SENSITIVE_SUFFIXES
    )


def _jsonable(value: Any) -> Any:
    """Coerce a value into something JSON can serialize without raising."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return "<bytes>"
    if isinstance(value, (set, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (list, dict, str, int, float, bool)) or value is None:
        return value
    return str(value)


def sanitize_changes(
    changes: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for field, pair in changes.items():
        if _is_sensitive(field):
            out[field] = {"old": "***", "new": "***"}
            continue
        out[field] = {
            "old": _jsonable(pair.get("old")),
            "new": _jsonable(pair.get("new")),
        }
    return out


async def record_login(
    session,
    *,
    username: str,
    user_id: int | None,
    success: bool,
    reason: str,
    ip: str,
    user_agent: str,
) -> None:
    if not settings.audit_enabled:
        return
    try:
        session.add(
            AdminLoginLog(
                username=username[:64],
                user_id=user_id,
                success=success,
                reason=reason[:64],
                ip=ip[:64],
                user_agent=user_agent[:256],
            )
        )
    except Exception as exc:  # noqa: BLE001 - audit must never block login
        logger.warning("[audit] login record failed err={}", str(exc)[:200])


async def record_request(
    session,
    *,
    actor: str,
    method: str,
    route: str,
    path: str,
    status_code: int,
    duration_ms: int,
    ip: str,
    user_agent: str,
    error: str = "",
) -> None:
    if not settings.audit_enabled:
        return
    try:
        session.add(
            AdminRequestLog(
                actor=actor[:80],
                method=method[:10],
                route=route[:200],
                path=path[:300],
                status_code=status_code,
                duration_ms=duration_ms,
                ip=ip[:64],
                user_agent=user_agent[:256],
                error=error[:256],
            )
        )
    except Exception as exc:  # noqa: BLE001 - audit must never block the request
        logger.warning("[audit] request record failed err={}", str(exc)[:200])


async def record_change(
    session,
    *,
    actor: str,
    action: str,
    resource_type: str,
    resource_id: str,
    label: str,
    changes: dict[str, dict[str, Any]] | None,
    source: str = "api",
) -> None:
    if not settings.audit_enabled:
        return
    try:
        session.add(
            AdminAuditLog(
                actor=actor[:80],
                action=action[:20],
                resource_type=resource_type[:80],
                resource_id=resource_id[:64],
                label=label[:128],
                changes=sanitize_changes(changes or {}),
                source=source[:20],
            )
        )
    except Exception as exc:  # noqa: BLE001 - audit must never block the write
        logger.warning("[audit] change record failed err={}", str(exc)[:200])


async def purge_old_audit_logs() -> dict[str, int]:
    if not settings.audit_enabled:
        return {"login": 0, "request": 0, "change": 0}
    counts = {"login": 0, "request": 0, "change": 0}
    cutoffs = {
        "login": (AdminLoginLog, settings.audit_login_retention_days),
        "request": (AdminRequestLog, settings.audit_request_retention_days),
        "change": (AdminAuditLog, settings.audit_change_retention_days),
    }
    try:
        async with SessionLocal() as session:
            for key, (model, days) in cutoffs.items():
                cutoff = utcnow() - timedelta(days=int(days))
                result = await session.execute(
                    delete(model).where(model.created_at < cutoff)
                )
                counts[key] = int(result.rowcount or 0)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - purge must never crash the loop
        logger.warning("[audit] purge failed err={}", str(exc)[:200])
    return counts


_purge_task: Any = None


async def _purge_loop() -> None:
    while True:
        try:
            tz = ZoneInfo(settings.usage_timezone)
            now = datetime.now(tz)
            hour = max(0, min(23, int(settings.audit_purge_hour)))
            next_run = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            if next_run <= now:
                next_run = next_run + timedelta(days=1)
            await asyncio.sleep(max(1.0, (next_run - now).total_seconds()))
            await purge_old_audit_logs()
            try:
                from app.services import api_request_log

                await api_request_log.purge_old()
            except Exception as exc:  # noqa: BLE001 - purge must never crash the loop
                logger.warning("[reqlog] purge loop err={}", str(exc)[:160])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            logger.warning("[audit] purge loop err={}", str(exc)[:200])


async def start_purge_loop() -> None:
    global _purge_task
    if not settings.audit_enabled and not settings.api_request_log_enabled:
        return
    if _purge_task is None or _purge_task.done():
        _purge_task = asyncio.create_task(_purge_loop())


async def stop_purge_loop() -> None:
    global _purge_task
    task = _purge_task
    _purge_task = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
