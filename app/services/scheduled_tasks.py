from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.scheduled_task import ScheduledTask, ScheduledTaskDraft
from app.services import schedule_rules

# canonical ids -> human label; the single source for schema, prompts and errors
INSPECTION_TYPES: dict[str, str] = {
    "memory": "内存",
    "load": "负载",
    "disk": "磁盘",
    "systemd": "服务状态",
}
SUPPORTED_INSPECTIONS = frozenset(INSPECTION_TYPES)
TERMINAL_STATUSES = frozenset({"cancelled", "expired"})
_EXPLICIT_CONFIRMATION = re.compile(r"^(确认创建|确认创建任务|确定创建|确认|是的，?确认创建)[。！! ]*$")


def payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_inspection_checks(raw: Any) -> tuple[list[dict[str, Any]], list[str]]:
    checks: list[dict[str, Any]] = []
    unsupported: list[str] = []
    if raw in (None, ""):
        return checks, unsupported
    if not isinstance(raw, list):
        return [], [str(raw)]
    allowed_units = {item.strip() for item in settings.host_systemd_units.split(",") if item.strip()}
    for item in raw:
        if isinstance(item, str):
            item = {"type": item}
        if not isinstance(item, dict):
            unsupported.append(str(item))
            continue
        kind = str(item.get("type") or item.get("check") or "").strip().lower()
        aliases = {"内存": "memory", "负载": "load", "磁盘": "disk", "服务": "systemd"}
        kind = aliases.get(kind, kind)
        if kind not in SUPPORTED_INSPECTIONS:
            unsupported.append(kind or str(item))
            continue
        check: dict[str, Any] = {"type": kind}
        if kind == "systemd":
            units = item.get("units") or ([item["unit"]] if item.get("unit") else sorted(allowed_units))
            if not isinstance(units, list) or not units:
                unsupported.append("systemd (no allowlisted unit)")
                continue
            invalid = [str(unit) for unit in units if str(unit) not in allowed_units]
            if invalid:
                unsupported.extend(f"systemd:{unit}" for unit in invalid)
                continue
            check["units"] = sorted({str(unit) for unit in units})
        checks.append(check)
    return checks, unsupported


def normalize_preview_payload(args: dict[str, Any], now: datetime) -> tuple[dict[str, Any], list[str], list[str]]:
    missing: list[str] = []
    unsupported: list[str] = []
    task_type = str(args.get("task_type") or args.get("taskType") or "agent").strip()
    if task_type not in {"agent", "inspection"}:
        unsupported.append(f"task_type:{task_type}")
        task_type = "agent"
    instruction = str(args.get("instruction") or args.get("description") or "").strip()
    if not instruction:
        missing.append("instruction")
    name = str(args.get("name") or instruction[:40] or "定时任务").strip()[:120]
    checks: list[dict[str, Any]] = []
    if task_type == "inspection":
        checks, unsupported = normalize_inspection_checks(args.get("inspection_checks", args.get("inspectionChecks")))
        if not checks and not unsupported:
            missing.append("inspection_checks")
    repeat_type = str(args.get("repeat_type") or args.get("repeatType") or "").strip()
    if not repeat_type:
        missing.append("repeat_type")
    raw_params = args.get("repeat_params", args.get("repeatParams"))
    if raw_params is None and repeat_type == "interval":
        raw_params = {"interval_minutes": args.get("interval_minutes", args.get("intervalMinutes"))}
    try:
        params = schedule_rules.normalize_rule(
            repeat_type,
            raw_params,
            str(args.get("timezone") or schedule_rules.DEFAULT_TIMEZONE),
        )
    except schedule_rules.ScheduleRuleError as exc:
        missing.append(f"repeat_params ({exc})")
        params = {}
    tz_name = str(args.get("timezone") or schedule_rules.DEFAULT_TIMEZONE)
    try:
        schedule_rules.timezone(tz_name)
    except schedule_rules.ScheduleRuleError:
        missing.append("timezone")
    raw_until = args.get("valid_until", args.get("validUntil"))
    try:
        valid_until = schedule_rules.validate_valid_until(raw_until, now, tz_name)
    except schedule_rules.ScheduleRuleError as exc:
        missing.append(f"valid_until ({exc})")
        valid_until = None
    email_enabled = bool(args.get("email_enabled", args.get("emailEnabled", False)))
    email_to = str(args.get("email_to", args.get("emailTo", "")) or "").strip()
    if email_to and (len(email_to) > 320 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email_to)):
        missing.append("email_to")
    payload: dict[str, Any] = {
        "name": name,
        "task_type": task_type,
        "instruction": instruction,
        "inspection_checks": checks,
        "repeat_type": repeat_type,
        "repeat_params": params,
        "timezone": tz_name,
        "valid_until": valid_until.isoformat() + "Z" if valid_until else None,
        "email_enabled": email_enabled,
        "email_to": email_to,
    }
    return payload, missing, unsupported


def public_preview(payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    until = schedule_rules.naive_utc(payload["valid_until"]) if payload.get("valid_until") else None
    runs = schedule_rules.upcoming_runs(
        payload["repeat_type"],
        payload["repeat_params"],
        payload["timezone"],
        now,
        valid_until=until,
        count=3,
    )
    return {
        **payload,
        "nextRuns": [item.isoformat() + "Z" for item in runs],
    }


async def create_draft(
    session: AsyncSession,
    *,
    end_user_id: str,
    api_key_id: str,
    agent_id: str,
    scenario_id: str,
    source_session_id: str,
    created_message_id: int | None,
    args: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or utcnow()
    payload, missing, unsupported = normalize_preview_payload(args, current)
    if missing or unsupported:
        return {
            "status": "needs_confirmation",
            "missing": missing,
            "unsupported": unsupported,
            "draftId": "",
            "payloadHash": "",
        }
    preview = public_preview(payload, current)
    if not preview["nextRuns"]:
        return {
            "status": "needs_confirmation",
            "missing": ["schedule has no future execution before valid_until"],
            "unsupported": [],
            "draftId": "",
            "payloadHash": "",
        }
    digest = payload_hash(payload)
    draft = ScheduledTaskDraft(
        end_user_id=end_user_id,
        api_key_id=api_key_id,
        agent_id=agent_id,
        scenario_id=scenario_id,
        source_session_id=source_session_id,
        payload_json=payload,
        payload_hash=digest,
        created_message_id=created_message_id,
        expires_at=current + timedelta(minutes=settings.scheduled_task_draft_ttl_minutes),
    )
    session.add(draft)
    await session.flush()
    return {
        "status": "awaiting_confirmation",
        **preview,
        "draftId": draft.id,
        "payloadHash": digest,
        "expiresAt": draft.expires_at.isoformat() + "Z",
        "confirmationRequired": "请在后续消息中明确回复“确认创建”",
    }


async def confirm_draft(
    session: AsyncSession,
    *,
    draft_id: str,
    supplied_hash: str,
    end_user_id: str,
    api_key_id: str,
    agent_id: str,
    scenario_id: str,
    source_session_id: str,
    current_message_id: int | None,
    current_user_message: str,
    now: datetime | None = None,
) -> ScheduledTask:
    current = now or utcnow()
    draft = (
        await session.execute(select(ScheduledTaskDraft).where(ScheduledTaskDraft.id == draft_id).with_for_update())
    ).scalar_one_or_none()
    if (
        draft is None
        or draft.end_user_id != end_user_id
        or draft.api_key_id != api_key_id
        or draft.agent_id != agent_id
        or draft.scenario_id != scenario_id
        or draft.source_session_id != source_session_id
    ):
        raise ServiceError("scheduled task draft not found", 404)
    if supplied_hash != draft.payload_hash:
        raise ServiceError("payloadHash does not match the preview", 409)
    if draft.status == "consumed" and draft.consumed_task_id:
        task = await session.get(ScheduledTask, draft.consumed_task_id)
        if task is not None:
            return task
    if draft.status != "pending" or draft.expires_at <= current:
        if draft.status == "pending":
            draft.status = "expired"
            await session.flush()
        raise ServiceError("scheduled task draft has expired", 409)
    if current_message_id is None or draft.created_message_id is None or current_message_id <= draft.created_message_id:
        raise ServiceError("creation requires a later user turn after the preview", 409)
    if not _EXPLICIT_CONFIRMATION.fullmatch(current_user_message.strip()):
        raise ServiceError("请明确回复“确认创建”后再调用创建工具", 409)
    payload = dict(draft.payload_json)
    until = schedule_rules.naive_utc(payload["valid_until"]) if payload.get("valid_until") else None
    next_at = schedule_rules.first_run_at(
        payload["repeat_type"], payload["repeat_params"], payload["timezone"], current, valid_until=until
    )
    status = "enabled" if next_at is not None else "expired"
    task = ScheduledTask(
        end_user_id=end_user_id,
        api_key_id=api_key_id,
        creator_end_user_id=end_user_id,
        agent_id=agent_id,
        scenario_id=scenario_id,
        name=payload["name"],
        task_type=payload["task_type"],
        instruction=payload["instruction"],
        inspection_checks_json=payload["inspection_checks"],
        repeat_type=payload["repeat_type"],
        repeat_params_json=payload["repeat_params"],
        timezone=payload["timezone"],
        valid_until=until,
        email_enabled=payload["email_enabled"],
        email_to=payload["email_to"],
        status=status,
        next_run_at=next_at,
    )
    session.add(task)
    await session.flush()
    draft.status = "consumed"
    draft.consumed_task_id = task.id
    await session.flush()
    return task


def recompute_schedule(task: ScheduledTask, now: datetime) -> None:
    if task.status != "enabled":
        task.next_run_at = None
        return
    if task.valid_until is not None and now >= task.valid_until:
        task.status = "expired"
        task.next_run_at = None
        return
    task.next_run_at = schedule_rules.first_run_at(
        task.repeat_type, task.repeat_params_json, task.timezone, now, valid_until=task.valid_until
    )
    if task.next_run_at is None:
        task.status = "expired"
