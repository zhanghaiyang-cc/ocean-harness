"""Pure, deterministic schedule calculations. All persisted datetimes are naive UTC."""

from __future__ import annotations

import calendar
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

REPEAT_TYPES = frozenset({"interval", "once", "daily", "weekly", "monthly", "yearly"})
DEFAULT_TIMEZONE = "Asia/Shanghai"


class ScheduleRuleError(ValueError):
    pass


def timezone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo((name or DEFAULT_TIMEZONE).strip())
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ScheduleRuleError("invalid timezone") from exc


def as_utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ScheduleRuleError("invalid datetime") from exc
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def naive_utc(value: datetime | str) -> datetime:
    return as_utc(value).replace(tzinfo=None)


def _positive_int(value: Any, field: str, low: int = 1, high: int | None = None) -> int:
    if isinstance(value, bool):
        raise ScheduleRuleError(f"{field} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ScheduleRuleError(f"{field} must be an integer") from exc
    if parsed != value and not (isinstance(value, str) and str(parsed) == value.strip()):
        raise ScheduleRuleError(f"{field} must be an integer")
    if parsed < low or (high is not None and parsed > high):
        raise ScheduleRuleError(f"{field} is out of range")
    return parsed


def _time_params(params: dict[str, Any]) -> time:
    if not params.get("time"):
        raise ScheduleRuleError("time is required")
    raw = str(params["time"]).strip()
    try:
        parsed = time.fromisoformat(raw)
    except ValueError as exc:
        raise ScheduleRuleError("time must be HH:MM or HH:MM:SS") from exc
    return parsed.replace(tzinfo=None, microsecond=0)


def normalize_rule(
    repeat_type: str,
    params: dict[str, Any] | None,
    tz_name: str = DEFAULT_TIMEZONE,
) -> dict[str, Any]:
    if repeat_type not in REPEAT_TYPES:
        raise ScheduleRuleError("unsupported repeat type")
    data = dict(params or {})
    if repeat_type == "interval":
        value = data.get("interval_minutes", data.get("minutes"))
        return {"interval_minutes": _positive_int(value, "interval_minutes")}
    if repeat_type == "once":
        at = data.get("at") or data.get("run_at")
        if not at:
            raise ScheduleRuleError("once.at is required")
        try:
            parsed = datetime.fromisoformat(str(at).strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ScheduleRuleError("invalid datetime") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone(tz_name))
        parsed = as_utc(parsed)
        return {"at": parsed.isoformat().replace("+00:00", "Z")}
    normalized: dict[str, Any] = {"time": _time_params(data).isoformat()}
    if repeat_type == "weekly":
        raw = data.get("weekdays", data.get("weekday"))
        if isinstance(raw, int):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            raise ScheduleRuleError("weekly.weekdays is required")
        normalized["weekdays"] = sorted({_positive_int(item, "weekday", 1, 7) for item in raw})
    elif repeat_type == "monthly":
        normalized["day"] = _positive_int(data.get("day"), "day", 1, 31)
    elif repeat_type == "yearly":
        normalized["month"] = _positive_int(data.get("month"), "month", 1, 12)
        normalized["day"] = _positive_int(data.get("day"), "day", 1, 31)
    return normalized


def _valid(candidate: datetime, valid_until: datetime | None) -> bool:
    return valid_until is None or candidate < valid_until


def _calendar_candidates(
    repeat_type: str,
    params: dict[str, Any],
    tz: ZoneInfo,
    after_utc: datetime,
    *,
    inclusive: bool,
) -> datetime | None:
    local_after = after_utc.astimezone(tz)
    at = _time_params(params)
    candidate: datetime | None = None
    if repeat_type == "daily":
        for offset in range(0, 8):
            day = (local_after + timedelta(days=offset)).date()
            value = datetime.combine(day, at, tzinfo=tz)
            if value.astimezone(UTC) > after_utc or (inclusive and value.astimezone(UTC) == after_utc):
                candidate = value
                break
    elif repeat_type == "weekly":
        weekdays = set(params["weekdays"])
        for offset in range(0, 15):
            day = (local_after + timedelta(days=offset)).date()
            if day.isoweekday() not in weekdays:
                continue
            value = datetime.combine(day, at, tzinfo=tz)
            if value.astimezone(UTC) > after_utc or (inclusive and value.astimezone(UTC) == after_utc):
                candidate = value
                break
    elif repeat_type in {"monthly", "yearly"}:
        year, month = local_after.year, local_after.month
        for _ in range(0, 12 * 400):
            if repeat_type == "yearly":
                month = int(params["month"])
            day = int(params["day"])
            if day <= calendar.monthrange(year, month)[1]:
                value = datetime.combine(datetime(year, month, day).date(), at, tzinfo=tz)
                if value.astimezone(UTC) > after_utc or (inclusive and value.astimezone(UTC) == after_utc):
                    candidate = value
                    break
            if repeat_type == "monthly":
                month += 1
                if month == 13:
                    year, month = year + 1, 1
            else:
                year += 1
    return candidate.astimezone(UTC).replace(tzinfo=None) if candidate is not None else None


def next_run_at(
    repeat_type: str,
    params: dict[str, Any] | None,
    tz_name: str,
    after: datetime,
    *,
    valid_until: datetime | None = None,
    inclusive: bool = False,
) -> datetime | None:
    """Return the first plan strictly after ``after`` (or equal when inclusive)."""
    normalized = normalize_rule(repeat_type, params, tz_name)
    tz = timezone(tz_name)
    after_utc = as_utc(after)
    candidate: datetime | None
    if repeat_type == "interval":
        candidate = (after_utc + timedelta(minutes=normalized["interval_minutes"])).replace(tzinfo=None)
    elif repeat_type == "once":
        value = as_utc(normalized["at"])
        candidate = value.replace(tzinfo=None) if value > after_utc or (inclusive and value == after_utc) else None
    else:
        candidate = _calendar_candidates(repeat_type, normalized, tz, after_utc, inclusive=inclusive)
    return candidate if candidate is not None and _valid(candidate, valid_until) else None


def first_run_at(
    repeat_type: str,
    params: dict[str, Any] | None,
    tz_name: str,
    created_at: datetime,
    *,
    valid_until: datetime | None = None,
) -> datetime | None:
    """Creation starts interval tasks one full interval later; calendar rules find the next local slot."""
    return next_run_at(repeat_type, params, tz_name, created_at, valid_until=valid_until)


def upcoming_runs(
    repeat_type: str,
    params: dict[str, Any] | None,
    tz_name: str,
    created_at: datetime,
    *,
    valid_until: datetime | None = None,
    count: int = 3,
) -> list[datetime]:
    result: list[datetime] = []
    cursor = first_run_at(repeat_type, params, tz_name, created_at, valid_until=valid_until)
    while cursor is not None and len(result) < count:
        result.append(cursor)
        if repeat_type == "once":
            break
        cursor = next_run_at(repeat_type, params, tz_name, cursor, valid_until=valid_until)
    return result


def validate_valid_until(
    value: datetime | str | None,
    now: datetime,
    tz_name: str = DEFAULT_TIMEZONE,
) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            parsed_value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ScheduleRuleError("invalid datetime") from exc
    else:
        parsed_value = value
    if parsed_value.tzinfo is None:
        parsed_value = parsed_value.replace(tzinfo=timezone(tz_name))
    parsed = naive_utc(parsed_value)
    if parsed <= as_utc(now).replace(tzinfo=None):
        raise ScheduleRuleError("valid_until must be in the future")
    return parsed
