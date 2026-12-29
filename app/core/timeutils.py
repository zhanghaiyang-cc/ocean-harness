"""Timestamp helpers: storage is naive UTC, API output must carry the timezone."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import PlainSerializer


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return as_utc(value).isoformat().replace("+00:00", "Z")


def local_day_bounds(start: date, end: date, tz_name: str) -> tuple[datetime, datetime]:
    """Local calendar range [start, end] -> naive UTC [lower, upper) for stored columns."""
    tz = ZoneInfo(tz_name)
    lower = datetime.combine(start, time.min, tzinfo=tz).astimezone(UTC).replace(tzinfo=None)
    upper = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz).astimezone(UTC)
    return lower, upper.replace(tzinfo=None)


UtcDateTime = Annotated[
    datetime, PlainSerializer(utc_iso, return_type=str, when_used="json")
]
