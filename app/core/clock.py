"""Request-scoped clock rendered into LLM prompts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.core.config import settings

_WEEKDAYS = "一二三四五六日"
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_DATE_HINT_RE = re.compile(r"日期|date|YYYY-MM-DD", re.IGNORECASE)


class PlaceholderError(ValueError):
    """Raised when tool arguments still contain an unsupported placeholder."""


@dataclass(frozen=True)
class TimeContext:
    now: datetime
    tz: str

    @classmethod
    def capture(cls, tz: str | None = None, now: datetime | None = None) -> TimeContext:
        zone = ZoneInfo(tz or settings.usage_timezone)
        return cls(now=(now or datetime.now(zone)).astimezone(zone), tz=str(zone))

    @property
    def today(self) -> date:
        return self.now.date()

    @property
    def yesterday(self) -> date:
        return self.today - timedelta(days=1)

    @property
    def tomorrow(self) -> date:
        return self.today + timedelta(days=1)

    def block(self) -> str:
        weekday = f"星期{_WEEKDAYS[self.now.weekday()]}"
        return (
            "时间上下文（系统注入，可信）：\n"
            f"当前时间：{self.now.strftime('%Y-%m-%d %H:%M:%S %z')}"
            f"（{self.tz}，{weekday}）\n"
            f"今天：{self.today.isoformat()}　"
            f"昨天：{self.yesterday.isoformat()}　"
            f"明天：{self.tomorrow.isoformat()}\n"
            "规则：用户说“今天/昨天/本周/上个月”等相对时间时，必须换算成绝对日期（YYYY-MM-DD）；"
            "工具参数中不得出现 {{yesterday}} 这类占位符；无法确定时以上面的日期为准。"
        )


def resolve_placeholders(value: Any, time_context: TimeContext | None) -> Any:
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            key = match.group(1).lower()
            if time_context is not None:
                if key == "today":
                    return time_context.today.isoformat()
                if key == "yesterday":
                    return time_context.yesterday.isoformat()
                if key == "tomorrow":
                    return time_context.tomorrow.isoformat()
                if key == "now":
                    return time_context.now.isoformat()
            raise PlaceholderError(
                f"unsupported placeholder {match.group(0)}; use an absolute date (YYYY-MM-DD)"
            )

        return _PLACEHOLDER_RE.sub(_replace, value)
    if isinstance(value, dict):
        return {key: resolve_placeholders(item, time_context) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_placeholders(item, time_context) for item in value]
    return value


def has_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_PLACEHOLDER_RE.search(value))
    if isinstance(value, dict):
        return any(has_placeholder(item) for item in value.values())
    if isinstance(value, list):
        return any(has_placeholder(item) for item in value)
    return False


def date_like_fields(schema: dict[str, Any] | None) -> set[str]:
    properties = (schema or {}).get("properties") or {}
    fields: set[str] = set()
    for name, prop in properties.items():
        if not isinstance(prop, dict):
            continue
        if str(prop.get("type") or "string") != "string":
            continue
        if _DATE_HINT_RE.search(str(prop.get("description") or "")):
            fields.add(str(name))
    return fields


def resolve_date_fields(
    arguments: dict[str, Any],
    schema: dict[str, Any] | None,
    time_context: TimeContext | None,
) -> dict[str, Any]:
    """Resolve placeholders only in schema-declared date fields.

    Other string fields may legitimately contain ``{{...}}`` text and are left untouched.
    """

    fields = date_like_fields(schema)
    if not fields:
        return arguments
    resolved = dict(arguments)
    for key in fields:
        value = resolved.get(key)
        if isinstance(value, str):
            resolved[key] = resolve_placeholders(value, time_context)
    return resolved


def unresolved_date_fields(
    arguments: dict[str, Any],
    schema: dict[str, Any] | None,
) -> list[str]:
    fields = date_like_fields(schema)
    return sorted(
        key
        for key in fields
        if isinstance(arguments.get(key), str) and has_placeholder(arguments.get(key))
    )
