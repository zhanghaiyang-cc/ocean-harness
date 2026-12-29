"""Budget evaluation and SMTP alerting for LLM spend."""

from __future__ import annotations

import asyncio
import smtplib
import time
from datetime import UTC, date, datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.core.timeutils import local_day_bounds, utc_iso
from app.models.agent import AgentScenario
from app.models.base import utcnow
from app.models.usage import TokenAlert, TokenBudget
from app.services.usage_stats import (
    budget_kind_filters,
    budget_usage,
    budget_visibility_filters,
    period_key_for,
)

BUDGET_SCOPES = ("global", "agent", "scenario", "relay")
BUDGET_PERIODS = ("day", "month")
BUDGET_METRICS = ("amount", "tokens")
ALERT_STATUSES = ("pending", "sent", "failed", "skipped")
MAX_LIMIT_YUAN = 100_000
# Token budgets are entered in k/M units in the UI; the smallest tracked cap is 1k.
MIN_LIMIT_TOKENS = 1_000
MAX_LIMIT_TOKENS = 2_000_000_000

_alert_tasks: set[asyncio.Task[None]] = set()

# Per-recipient last test-email timestamp; in-process guard is enough because the
# app runs a single uvicorn worker.
_test_email_last_sent: dict[str, float] = {}


def _test_slot_key(recipients: str) -> str:
    return ",".join(
        sorted({item.strip().lower() for item in recipients.split(",") if item.strip()})
    )


def _acquire_test_slot(recipients: str) -> str:
    """Reserve a test-send slot; identical back-to-back sends are what tripped
    the provider's spam engine in practice."""
    cooldown = float(settings.smtp_test_cooldown_seconds or 0)
    key = _test_slot_key(recipients)
    if cooldown <= 0:
        return key
    now = time.monotonic()
    for stale in [k for k, ts in _test_email_last_sent.items() if now - ts >= cooldown]:
        _test_email_last_sent.pop(stale, None)
    last = _test_email_last_sent.get(key)
    if last is not None:
        remaining = cooldown - (now - last)
        if remaining > 0:
            raise ServiceError(
                f"测试邮件发送过于频繁，请 {int(remaining) + 1} 秒后再试", 429
            )
    _test_email_last_sent[key] = now
    return key


def _release_test_slot(key: str) -> None:
    _test_email_last_sent.pop(key, None)


def _money(micro: int) -> float:
    return round(micro / 1_000_000, 6)


def _budget_view(row: TokenBudget) -> dict[str, Any]:
    is_tokens = row.metric == "tokens"
    return {
        "id": row.id,
        "scope": row.scope,
        "agent_id": row.agent_id,
        "scenario_id": row.scenario_id,
        "period": row.period,
        "metric": row.metric,
        "limit": row.limit_tokens if is_tokens else _money(row.limit_micro),
        "limit_micro": row.limit_micro,
        "limit_tokens": row.limit_tokens,
        "notify_emails": row.notify_emails,
        "is_active": row.is_active,
        "created_at": utc_iso(row.created_at),
    }


def _scope_label(scope: str) -> str:
    return {
        "global": "全局",
        "agent": "Agent",
        "scenario": "场景",
        "relay": "模型转发",
    }.get(scope, scope)


def _normalize_emails(raw: Any, field: str) -> list[str]:
    if raw is None:
        return []
    text = str(raw).strip()
    if not text:
        return []
    if len(text) > 500:
        raise ServiceError(f"{field} is too long", 400)
    emails: list[str] = []
    for item in text.split(","):
        address = item.strip()
        if not address or "@" not in address or len(address) > 120:
            raise ServiceError(f"{field} contains an invalid address", 400)
        emails.append(address)
    return emails


def _validate_budget(data: dict[str, Any]) -> dict[str, Any]:
    scope = str(data.get("scope") or "").strip()
    if scope not in BUDGET_SCOPES:
        raise ServiceError(f"scope must be one of {BUDGET_SCOPES}", 400)
    agent_id = str(data.get("agent_id") or "").strip()
    scenario_id = str(data.get("scenario_id") or "").strip()
    if scope == "agent":
        if not agent_id or len(agent_id) > 36:
            raise ServiceError("agent_id is required for agent scope", 400)
        if scenario_id:
            raise ServiceError("scenario_id must be empty for agent scope", 400)
    elif scope == "scenario":
        if not scenario_id or len(scenario_id) > 36:
            raise ServiceError("scenario_id is required for scenario scope", 400)
        if agent_id:
            raise ServiceError("agent_id must be empty for scenario scope", 400)
    else:
        if agent_id or scenario_id:
            raise ServiceError("scope must not set agent_id/scenario_id", 400)

    period = str(data.get("period") or "").strip()
    if period not in BUDGET_PERIODS:
        raise ServiceError(f"period must be one of {BUDGET_PERIODS}", 400)
    metric = str(data.get("metric") or "amount").strip()
    if metric not in BUDGET_METRICS:
        raise ServiceError(f"metric must be one of {BUDGET_METRICS}", 400)

    emails = ",".join(_normalize_emails(data.get("notify_emails"), "notify_emails"))
    payload: dict[str, Any] = {
        "scope": scope,
        "agent_id": agent_id,
        "scenario_id": scenario_id,
        "period": period,
        "metric": metric,
        "limit_micro": 0,
        "limit_tokens": 0,
        "notify_emails": emails,
        "is_active": bool(data.get("is_active", True)),
    }
    if metric == "tokens":
        try:
            limit_tokens = int(data.get("limit_tokens"))
        except (TypeError, ValueError) as exc:
            raise ServiceError("limit_tokens must be an integer", 400) from exc
        if not MIN_LIMIT_TOKENS <= limit_tokens <= MAX_LIMIT_TOKENS:
            raise ServiceError(
                f"limit_tokens must be between {MIN_LIMIT_TOKENS} and {MAX_LIMIT_TOKENS} tokens",
                400,
            )
        payload["limit_tokens"] = limit_tokens
    else:
        try:
            limit = float(data.get("limit"))
        except (TypeError, ValueError) as exc:
            raise ServiceError("limit must be a number", 400) from exc
        if not 0 < limit <= MAX_LIMIT_YUAN:
            raise ServiceError(f"limit must be between 0 and {MAX_LIMIT_YUAN} CNY", 400)
        payload["limit_micro"] = int(round(limit * 1_000_000))
    return payload


def _ensure_budget_in_scope(
    agent_scope: frozenset[str] | None,
    scope: str,
    agent_id: str,
    scenario_agent_id: str | None,
) -> None:
    if agent_scope is None:
        return
    if scope in ("global", "relay"):
        raise ServiceError("仅超级管理员可管理全局预算", 403)
    if scope == "agent":
        if agent_id not in agent_scope:
            raise ServiceError("无权访问该预算", 403)
        return
    if scope == "scenario":
        if scenario_agent_id is None or scenario_agent_id not in agent_scope:
            raise ServiceError("无权访问该预算", 403)


async def _scenario_agent_id(session: AsyncSession, scenario_id: str) -> str | None:
    if not scenario_id:
        return None
    scenario = await session.get(AgentScenario, scenario_id)
    return scenario.agent_id if scenario is not None else None


async def ensure_budget_visible(
    session: AsyncSession, budget: TokenBudget, agent_scope: frozenset[str] | None
) -> None:
    _ensure_budget_in_scope(
        agent_scope,
        budget.scope,
        budget.agent_id,
        await _scenario_agent_id(session, budget.scenario_id),
    )


async def ensure_budget_payload_allowed(
    session: AsyncSession, payload: dict[str, Any], agent_scope: frozenset[str] | None
) -> None:
    _ensure_budget_in_scope(
        agent_scope,
        str(payload["scope"]),
        str(payload["agent_id"]),
        await _scenario_agent_id(session, str(payload["scenario_id"])),
    )


async def list_budgets(
    session: AsyncSession,
    agent_scope: frozenset[str] | None = None,
    *,
    kind: str = "",
) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(TokenBudget)
            .where(
                *budget_visibility_filters(agent_scope),
                *budget_kind_filters(kind),
            )
            .order_by(TokenBudget.id.asc())
        )
    ).scalars().all()
    return [_budget_view(row) for row in rows]


async def get_budget(session: AsyncSession, budget_id: int) -> TokenBudget:
    row = await session.get(TokenBudget, budget_id)
    if row is None:
        raise ServiceError("budget not found", 404)
    return row


async def create_budget(
    session: AsyncSession,
    data: dict[str, Any],
    agent_scope: frozenset[str] | None = None,
) -> dict[str, Any]:
    payload = _validate_budget(data)
    await ensure_budget_payload_allowed(session, payload, agent_scope)
    existing = (
        await session.execute(
            select(TokenBudget).where(
                TokenBudget.scope == payload["scope"],
                TokenBudget.agent_id == payload["agent_id"],
                TokenBudget.scenario_id == payload["scenario_id"],
                TokenBudget.period == payload["period"],
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ServiceError("budget already exists for this scope and period", 409)
    row = TokenBudget(**payload)
    session.add(row)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ServiceError("budget already exists for this scope and period", 409) from exc
    await session.refresh(row)
    return _budget_view(row)


async def update_budget(
    session: AsyncSession,
    budget_id: int,
    data: dict[str, Any],
    agent_scope: frozenset[str] | None = None,
) -> dict[str, Any]:
    row = await get_budget(session, budget_id)
    await ensure_budget_visible(session, row, agent_scope)
    metric = data.get("metric", row.metric)
    merged: dict[str, Any] = {
        "scope": data.get("scope", row.scope),
        "agent_id": data.get("agent_id", row.agent_id),
        "scenario_id": data.get("scenario_id", row.scenario_id),
        "period": data.get("period", row.period),
        "metric": metric,
        "notify_emails": data.get("notify_emails", row.notify_emails),
        "is_active": data.get("is_active", row.is_active),
    }
    if metric == "tokens":
        merged["limit_tokens"] = data.get("limit_tokens", row.limit_tokens)
    else:
        merged["limit"] = data.get("limit", _money(row.limit_micro))
    payload = _validate_budget(merged)
    await ensure_budget_payload_allowed(session, payload, agent_scope)
    for key, value in payload.items():
        setattr(row, key, value)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ServiceError("budget already exists for this scope and period", 409) from exc
    await session.refresh(row)
    return _budget_view(row)


async def delete_budget(
    session: AsyncSession,
    budget_id: int,
    agent_scope: frozenset[str] | None = None,
) -> None:
    row = await get_budget(session, budget_id)
    await ensure_budget_visible(session, row, agent_scope)
    await session.delete(row)
    await session.commit()


async def test_email(
    session: AsyncSession,
    budget_id: int,
    agent_scope: frozenset[str] | None = None,
    triggered_by: str = "admin",
) -> dict[str, bool]:
    row = await get_budget(session, budget_id)
    await ensure_budget_visible(session, row, agent_scope)
    if not settings.smtp_host:
        raise ServiceError("SMTP is not configured", 400)
    if not _normalize_emails(row.notify_emails, "notify_emails"):
        raise ServiceError("该预算未配置告警邮箱，请先在预算中填写后再测试", 400)
    slot = _acquire_test_slot(row.notify_emails)
    try:
        period_key = period_key_for(row)
        used_micro, used_tokens, requests = await budget_usage(session, row, period_key)
        snapshot = {
            "budget_id": row.id,
            "scope": row.scope,
            "period_key": period_key,
            "metric": row.metric,
            "used_micro": used_micro,
            "limit_micro": row.limit_micro,
            "used_tokens": used_tokens,
            "limit_tokens": row.limit_tokens,
            "requests": requests,
            "agent_id": row.agent_id,
            "scenario_id": row.scenario_id,
            "recipients": row.notify_emails,
        }
        ok, error = await _audited_smtp_send(
            snapshot, True, template_id="test", source="manual", triggered_by=triggered_by
        )
        if not ok:
            raise ServiceError(f"send failed: {error}", 400)
    except BaseException:
        # Only successful sends consume the slot so a failed attempt can retry.
        _release_test_slot(slot)
        raise
    return {"ok": True}


def _alert_view(alert: TokenAlert, budget: TokenBudget | None) -> dict[str, Any]:
    is_tokens = alert.metric == "tokens"
    return {
        "id": alert.id,
        "budget_id": alert.budget_id,
        "scope": budget.scope if budget is not None else "",
        "agent_id": budget.agent_id if budget is not None else "",
        "scenario_id": budget.scenario_id if budget is not None else "",
        "period": budget.period if budget is not None else "",
        "period_key": alert.period_key,
        "metric": alert.metric,
        "used": alert.used_tokens if is_tokens else _money(alert.used_micro),
        "used_micro": alert.used_micro,
        "used_tokens": alert.used_tokens,
        "limit": alert.limit_tokens if is_tokens else _money(alert.limit_micro),
        "limit_micro": alert.limit_micro,
        "limit_tokens": alert.limit_tokens,
        "recipients": alert.recipients,
        "send_status": alert.send_status,
        "send_error": alert.send_error,
        "created_at": utc_iso(alert.created_at),
        "sent_at": utc_iso(alert.sent_at),
    }


def _alert_filters(
    budget_id: int | None, status: str, start: str, end: str
) -> list[Any]:
    filters: list[Any] = []
    if budget_id is not None:
        filters.append(TokenAlert.budget_id == budget_id)
    if status:
        if status not in ALERT_STATUSES:
            raise ServiceError(f"status must be one of {ALERT_STATUSES}", 400)
        filters.append(TokenAlert.send_status == status)
    if start or end:
        try:
            start_day = date.fromisoformat(start) if start else date.fromisoformat(end)
            end_day = date.fromisoformat(end) if end else start_day
        except ValueError as exc:
            raise ServiceError("invalid date, expected YYYY-MM-DD", 400) from exc
        lower, upper = local_day_bounds(start_day, end_day, settings.usage_timezone)
        filters.extend([TokenAlert.created_at >= lower, TokenAlert.created_at < upper])
    return filters


async def list_alerts(
    session: AsyncSession,
    *,
    budget_id: int | None = None,
    status: str = "",
    start: str = "",
    end: str = "",
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    filters = _alert_filters(budget_id, status, start, end)
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(TokenAlert).where(*filters)
            )
        ).scalar_one()
        or 0
    )
    rows = (
        await session.execute(
            select(TokenAlert, TokenBudget)
            .outerjoin(TokenBudget, TokenAlert.budget_id == TokenBudget.id)
            .where(*filters)
            .order_by(TokenAlert.created_at.desc(), TokenAlert.id.desc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 200)))
        )
    ).all()
    return [_alert_view(alert, budget) for alert, budget in rows], total


async def send_test_email_to(
    session: AsyncSession,
    recipients: Any,
    budget_id: int | None = None,
    triggered_by: str = "admin",
) -> dict[str, Any]:
    if not settings.smtp_host:
        raise ServiceError("SMTP is not configured", 400)
    emails = _normalize_emails(recipients, "recipients")
    if not emails:
        raise ServiceError("recipients is required", 400)
    slot = _acquire_test_slot(", ".join(emails))
    try:
        snapshot: dict[str, Any] = {
            "budget_id": None,
            "scope": "",
            "period_key": "",
            "metric": "amount",
            "used_micro": 0,
            "limit_micro": 0,
            "used_tokens": 0,
            "limit_tokens": 0,
            "requests": 0,
            "agent_id": "",
            "scenario_id": "",
            "recipients": ", ".join(emails),
        }
        if budget_id is not None:
            row = await get_budget(session, budget_id)
            period_key = period_key_for(row)
            used_micro, used_tokens, requests = await budget_usage(session, row, period_key)
            snapshot.update(
                {
                    "budget_id": row.id,
                    "scope": row.scope,
                    "period_key": period_key,
                    "metric": row.metric,
                    "used_micro": used_micro,
                    "limit_micro": row.limit_micro,
                    "used_tokens": used_tokens,
                    "limit_tokens": row.limit_tokens,
                    "requests": requests,
                    "agent_id": row.agent_id,
                    "scenario_id": row.scenario_id,
                }
            )
        ok, error = await _audited_smtp_send(
            snapshot, True, template_id="test", source="manual", triggered_by=triggered_by
        )
        if not ok:
            raise ServiceError(f"send failed: {error}", 400)
    except BaseException:
        _release_test_slot(slot)
        raise
    return {"recipients": emails, "budget_id": budget_id}


async def evaluate_and_alert(scope: Any) -> list[int]:
    """Create at most one alert per budget/period and send mails asynchronously."""
    if scope is None or not settings.usage_stats_enabled:
        return []
    alert_ids: list[int] = []
    snapshots: list[tuple[int, dict[str, Any]]] = []
    async with SessionLocal() as session:
        budgets = (
            await session.execute(
                select(TokenBudget).where(TokenBudget.is_active.is_(True))
            )
        ).scalars().all()
        for budget in budgets:
            is_relay = budget.scope == "relay"
            if is_relay and scope.pipeline != "model_proxy":
                continue
            if not is_relay and scope.pipeline == "model_proxy":
                continue
            if budget.scope == "agent" and budget.agent_id != scope.agent_id:
                continue
            if budget.scope == "scenario" and budget.scenario_id != scope.scenario_id:
                continue
            period_key = period_key_for(budget)
            used_micro, used_tokens, requests = await budget_usage(session, budget, period_key)
            if budget.metric == "tokens":
                breached = used_tokens >= budget.limit_tokens
            else:
                breached = used_micro >= budget.limit_micro
            if not breached:
                continue
            exists = (
                await session.execute(
                    select(TokenAlert.id).where(
                        TokenAlert.budget_id == budget.id,
                        TokenAlert.period_key == period_key,
                    )
                )
            ).first()
            if exists is not None:
                continue
            alert = TokenAlert(
                budget_id=budget.id,
                period_key=period_key,
                metric=budget.metric,
                used_micro=used_micro,
                limit_micro=budget.limit_micro,
                used_tokens=used_tokens,
                limit_tokens=budget.limit_tokens,
                recipients=budget.notify_emails,
                send_status="pending",
            )
            try:
                async with session.begin_nested():
                    session.add(alert)
                    await session.flush()
                alert_id = alert.id
            except IntegrityError:
                try:
                    session.expunge(alert)
                except Exception:  # noqa: BLE001 - already detached after savepoint rollback
                    pass
                continue
            alert_ids.append(budget.id)
            snapshots.append(
                (
                    alert_id,
                    {
                        "budget_id": budget.id,
                        "scope": budget.scope,
                        "period_key": period_key,
                        "metric": budget.metric,
                        "used_micro": used_micro,
                        "limit_micro": budget.limit_micro,
                        "used_tokens": used_tokens,
                        "limit_tokens": budget.limit_tokens,
                        "requests": requests,
                        "agent_id": budget.agent_id,
                        "scenario_id": budget.scenario_id,
                        "recipients": budget.notify_emails,
                    },
                )
            )
        if alert_ids:
            await session.commit()
    for alert_id, snapshot in snapshots:
        schedule_alert_email(alert_id, snapshot)
    return alert_ids


def schedule_alert_email(alert_id: int, snapshot: dict[str, Any]) -> None:
    task = asyncio.create_task(_send_and_record(alert_id, snapshot))
    _alert_tasks.add(task)
    task.add_done_callback(_alert_tasks.discard)


def pending_count() -> int:
    return sum(1 for task in list(_alert_tasks) if not task.done())


async def wait_pending_alerts() -> None:
    if _alert_tasks:
        await asyncio.gather(*list(_alert_tasks), return_exceptions=True)


async def _send_and_record(alert_id: int, snapshot: dict[str, Any]) -> None:
    ok, error = await _audited_smtp_send(snapshot, template_id="budget_alert", source="system")
    if ok:
        status = "sent"
    elif error in {"smtp not configured", "no recipients"}:
        status = "skipped"
    else:
        status = "failed"
    try:
        async with SessionLocal() as session:
            row = await session.get(TokenAlert, alert_id)
            if row is not None:
                row.send_status = status
                row.send_error = "" if ok else error[:500]
                row.sent_at = utcnow() if ok else None
                await session.commit()
    except Exception as exc:  # noqa: BLE001 - mail bookkeeping is best-effort
        logger.warning("[usage] alert status update failed alert_id={} err={}", alert_id, str(exc)[:160])


def _test_stamp() -> str:
    """Unique per-send marker so repeated test mails are not byte-identical."""
    local = datetime.now(UTC).astimezone(ZoneInfo(settings.usage_timezone))
    return local.strftime("%Y-%m-%d %H:%M:%S")


def _render_budget_email(snapshot: dict[str, Any], is_test: bool = False) -> tuple[str, str]:
    scope_label = _scope_label(str(snapshot.get("scope") or ""))
    metric = str(snapshot.get("metric") or "amount")
    stamp = _test_stamp() if is_test else ""
    subject = (
        f"[Ocean Harness] 预警邮件测试 · {stamp}"
        if is_test
        else f"[Ocean Harness] 预算超限：{scope_label} {snapshot.get('period_key', '')}"
    )
    if metric == "tokens":
        used = f"{int(snapshot.get('used_tokens') or 0):,} Token"
        limit = f"{int(snapshot.get('limit_tokens') or 0):,} Token"
    else:
        used = f"{_money(int(snapshot.get('used_micro') or 0)):.2f} CNY"
        limit = f"{_money(int(snapshot.get('limit_micro') or 0)):.2f} CNY"
    lines = [
        "这是一封 Ocean Harness 预算预警邮件通道测试邮件，收到即表示 SMTP 配置可用。",
        f"发送时间：{stamp}",
    ] if is_test else []
    if not is_test or snapshot.get("budget_id") is not None:
        lines.extend(
            [
                f"预算范围：{scope_label}",
                f"计量单位：{'Token' if metric == 'tokens' else '金额'}",
                f"统计周期：{snapshot.get('period_key', '')}",
                f"已用：{used}",
                f"预算上限：{limit}",
                f"本期请求数：{snapshot.get('requests', 0)}",
                f"Agent：{snapshot.get('agent_id') or '-'}",
                f"场景：{snapshot.get('scenario_id') or '-'}",
            ]
        )
    return subject, "\n".join(lines)


async def _audited_smtp_send(
    snapshot: dict[str, Any],
    is_test: bool = False,
    *,
    template_id: str,
    source: str,
    triggered_by: str | None = None,
) -> tuple[bool, str]:
    """record → _smtp_send → mark；审计全程异常隔离，绝不影响发送。"""
    from app.services import email_audit

    subject, body = _render_budget_email(snapshot, is_test)
    sender = settings.smtp_from or settings.smtp_username
    recipient = str(snapshot.get("recipients") or "")
    audit_id: int | None = None
    try:
        async with SessionLocal() as db:
            row = await email_audit.record(
                db,
                sender=sender or "(未配置发件人)",
                recipient=recipient or "(无收件人)",
                subject=subject,
                body=body,
                template_id=template_id,
                source=source,
                triggered_by=triggered_by,
            )
            await db.commit()
            audit_id = row.id
    except Exception as exc:  # noqa: BLE001 - audit must never block sending
        logger.warning("[usage] email audit record failed err={}", str(exc)[:160])
    ok, error = await asyncio.to_thread(_smtp_send, snapshot, is_test, subject=subject, body=body)
    try:
        if audit_id is not None:
            async with SessionLocal() as db:
                if ok:
                    await email_audit.mark(db, audit_id, "success")
                elif error in {"smtp not configured", "no recipients", "smtp sender is not configured"}:
                    await email_audit.mark(db, audit_id, "skipped")
                else:
                    await email_audit.mark(db, audit_id, "failed", error=error)
                await db.commit()
    except Exception as exc:  # noqa: BLE001 - audit must never block sending
        logger.warning("[usage] email audit mark failed err={}", str(exc)[:160])
    return ok, error


def _smtp_send(
    snapshot: dict[str, Any],
    is_test: bool = False,
    *,
    subject: str | None = None,
    body: str | None = None,
) -> tuple[bool, str]:
    if not settings.smtp_host:
        return False, "smtp not configured"
    recipients = [item.strip() for item in str(snapshot.get("recipients") or "").split(",") if item.strip()]
    if not recipients:
        return False, "no recipients"
    sender = settings.smtp_from or settings.smtp_username
    if not sender:
        return False, "smtp sender is not configured"
    if subject is None or body is None:
        subject, body = _render_budget_email(snapshot, is_test)
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    message.set_content(body)
    try:
        if settings.smtp_use_ssl:
            client: smtplib.SMTP = smtplib.SMTP_SSL(
                settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds
            )
        else:
            client = smtplib.SMTP(
                settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds
            )
            client.starttls()
        try:
            if settings.smtp_username:
                client.login(settings.smtp_username, settings.smtp_password)
            client.send_message(message)
        finally:
            try:
                client.quit()
            except Exception:  # noqa: BLE001 - close best-effort
                pass
        return True, ""
    except Exception as exc:  # noqa: BLE001 - surface as data
        error = str(exc)
        if settings.smtp_password:
            error = error.replace(settings.smtp_password, "***")
        return False, error[:500]
