"""SQLAlchemy ``before_flush`` hook that turns ORM update/delete into audit rows.

Only whitelisted admin resources are tracked (see ``AUDIT_MODEL_WHITELIST``);
high-frequency or PII tables are explicitly excluded. Core ``delete()``
statements bypass this hook and are audited manually at each call site.
"""

from __future__ import annotations

import time
from typing import Any

from loguru import logger
from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.audit import AdminAuditLog
from app.services.audit import current_actor, record_request, sanitize_changes

AUDIT_MODEL_WHITELIST: frozenset[str] = frozenset(
    {
        "Agent",
        "AgentScenario",
        "ApiKey",
        "AdminUser",
        "AdminUserPermission",
        "AdminAgentScope",
        "LlmProvider",
        "LlmBinding",
        "Skill",
        "KnowledgeBase",
        "KbFile",
        "McpServer",
        "McpServerTool",
        "McpGroup",
        "McpToolConfig",
        "McpToolResultMode",
        "McpToolTag",
        "App",
        "ScenarioApp",
        "ScenarioTool",
        "TerminalApp",
        "ClientRelease",
        "Vault",
        "IpBan",
    }
)

AUDIT_EXCLUDED_MODELS: frozenset[str] = frozenset(
    {
        "AdminAuditLog",
        "AdminLoginLog",
        "AdminRequestLog",
        "Message",
        "ChatSession",
        "ChatRunEvent",
        "PipelineCheckpoint",
        "PipelineRun",
        "LlmUsageEvent",
        "AgentRequestUsage",
        "TokenAlert",
        "TokenBudget",
        "EndUser",
        "EndUserMemory",
        "EndUserMemoryExtraction",
        "EndUserAccount",
        "ScheduledTask",
        "ScheduledTaskResult",
        "ScheduledTaskEvent",
        "TraceScore",
    }
)

_installed = False


def _is_audited(obj: Any) -> bool:
    cls = type(obj).__name__
    if cls in AUDIT_EXCLUDED_MODELS:
        return False
    return cls in AUDIT_MODEL_WHITELIST


def _label(obj: Any) -> str:
    return (
        getattr(obj, "name", "")
        or getattr(obj, "display_name", "")
        or getattr(obj, "username", "")
        or getattr(obj, "ip", "")
        or ""
    )


def _resource_id(obj: Any) -> str:
    identity = sa_inspect(obj).identity
    return str(identity[0]) if identity else ""


def _column_changes(obj: Any) -> dict[str, dict[str, Any]]:
    state = sa_inspect(obj)
    mapper = sa_inspect(type(obj))
    out: dict[str, dict[str, Any]] = {}
    for prop in mapper.column_attrs:
        history = state.attrs[prop.key].history
        if not history.has_changes():
            continue
        deleted = list(history.deleted)
        added = list(history.added)
        out[prop.key] = {
            "old": deleted[0] if len(deleted) <= 1 and deleted else deleted,
            "new": added[0] if len(added) <= 1 and added else added,
        }
    return out


def _audit_one(session: Session, obj: Any, action: str, changes: dict[str, dict[str, Any]]) -> None:
    session.add(
        AdminAuditLog(
            actor=current_actor(),
            action=action,
            resource_type=type(obj).__name__,
            resource_id=_resource_id(obj),
            label=_label(obj),
            changes=sanitize_changes(changes),
            source="api",
        )
    )


def _on_before_flush(session: Session, flush_context: Any, instances: Any) -> None:
    if not settings.audit_enabled:
        return
    try:
        for obj in session.dirty:
            if obj in session.new or not _is_audited(obj):
                continue
            try:
                changes = _column_changes(obj)
                if not changes:
                    continue
                _audit_one(session, obj, "update", changes)
            except Exception as exc:  # noqa: BLE001 - one bad object must not break the batch
                logger.warning("[audit] before_flush update err={}", str(exc)[:200])
        for obj in session.deleted:
            if not _is_audited(obj):
                continue
            try:
                _audit_one(session, obj, "delete", {})
            except Exception as exc:  # noqa: BLE001 - one bad object must not break the batch
                logger.warning("[audit] before_flush delete err={}", str(exc)[:200])
    except Exception as exc:  # noqa: BLE001 - audit must never block the flush
        logger.warning("[audit] before_flush failed err={}", str(exc)[:200])


def install_audit_hooks() -> None:
    global _installed
    if _installed:
        return
    event.listen(Session, "before_flush", _on_before_flush)
    _installed = True


_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _header(scope: Any, name: bytes) -> str:
    for key, value in scope.get("headers") or ():
        if key == name:
            return value.decode("latin-1", "ignore")
    return ""


class AuditMiddleware:
    """Pure ASGI middleware: logs non-GET admin writes to ``oh_admin_request_log``."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not settings.audit_enabled:
            return await self.app(scope, receive, send)
        started = time.monotonic()
        info = {"status": 500}

        async def send_wrapper(message: Any) -> None:
            if message["type"] == "http.response.start":
                info["status"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            try:
                await self._record(scope, info["status"], started)
            except Exception:  # noqa: BLE001 - request logging must never raise
                logger.warning("[audit] request log failed", exc_info=True)

    async def _record(self, scope: Any, status: int, started: float) -> None:
        prefixes = [
            p.strip().rstrip("/")
            for p in settings.audit_request_prefixes.split(",")
            if p.strip()
        ]
        path = scope["path"]
        if not any(path.startswith(prefix) for prefix in prefixes):
            return
        if any(path.startswith(prefix + "/audit") for prefix in prefixes):
            return
        if scope["method"] not in _WRITE_METHODS:
            return
        state = scope.setdefault("state", {})
        actor = state.get("audit_actor") or "anonymous"
        route = getattr(scope.get("route"), "path_format", "") or scope["path"]
        duration_ms = int((time.monotonic() - started) * 1000)
        async with SessionLocal() as session:
            await record_request(
                session,
                actor=actor,
                method=scope["method"],
                route=route,
                path=scope["path"],
                status_code=status,
                duration_ms=duration_ms,
                ip=(scope.get("client") or ("", 0))[0],
                user_agent=_header(scope, b"user-agent")[:256],
            )
            await session.commit()
