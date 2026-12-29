"""DeepSeek direct-vendor pricing: cache hit/miss and peak/off-peak bands."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger

from app.core.config import settings

PEAK = "peak"
OFF_PEAK = "off_peak"

DEFAULT_PROFILE = (
    Path(__file__).resolve().parent.parent / "data" / "pricing" / "deepseek.json"
)
DEFAULT_WINDOWS: tuple[tuple[str, str], ...] = (("09:00", "12:00"), ("14:00", "18:00"))

_profile: dict[str, Any] | None = None
_profile_mtime: float = 0.0


@dataclass(frozen=True, slots=True)
class DeepSeekRates:
    cache_hit_micro: int
    cache_miss_micro: int
    output_micro: int
    peak_multiplier: float


@dataclass(frozen=True, slots=True)
class DeepSeekQuote:
    amount_micro: int
    band: str
    cache_hit_price_micro: int
    cache_miss_price_micro: int
    output_price_micro: int


def profile_path() -> Path:
    override = str(getattr(settings, "deepseek_pricing_file", "") or "").strip()
    return Path(override) if override else DEFAULT_PROFILE


def load_profile(force: bool = False) -> dict[str, Any]:
    global _profile, _profile_mtime
    path = profile_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _profile or _empty_profile()
    if not force and _profile is not None and mtime == _profile_mtime:
        return _profile
    try:
        _profile = json.loads(path.read_text(encoding="utf-8"))
        _profile_mtime = mtime
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[deepseek-price] profile load failed: {}", str(exc)[:160])
    return _profile or _empty_profile()


def time_band(occurred_at: datetime | None) -> str:
    profile = load_profile()
    zone = ZoneInfo(str(profile.get("timezone") or "Asia/Shanghai"))
    if occurred_at is None:
        at = datetime.now(UTC)
    elif occurred_at.tzinfo is None:
        at = occurred_at.replace(tzinfo=UTC)
    else:
        at = occurred_at
    local = at.astimezone(zone)
    day = local.date().isoformat()
    if day in _string_set(profile.get("holidays")):
        return OFF_PEAK
    is_workday = local.weekday() < 5 or day in _string_set(
        profile.get("makeup_workdays")
    )
    if not is_workday:
        return OFF_PEAK
    clock = local.time().replace(tzinfo=None)
    for start, end in _windows(profile):
        if start <= clock < end:
            return PEAK
    return OFF_PEAK


def rates_for(
    model_name: str,
    provider_input_micro: int,
    provider_output_micro: int,
) -> DeepSeekRates:
    profile = load_profile()
    multiplier = _float(profile.get("peak_multiplier"), 2.0)
    entry = (profile.get("models") or {}).get((model_name or "").strip())
    if isinstance(entry, dict):
        return DeepSeekRates(
            cache_hit_micro=_micro(entry.get("cache_hit"), 0),
            cache_miss_micro=_micro(entry.get("cache_miss"), provider_input_micro),
            output_micro=_micro(entry.get("output"), provider_output_micro),
            peak_multiplier=multiplier,
        )
    miss = max(0, int(provider_input_micro or 0))
    ratio = _float(getattr(settings, "deepseek_cache_hit_ratio", 0.1), 0.1)
    return DeepSeekRates(
        cache_hit_micro=int(round(miss * max(0.0, ratio))),
        cache_miss_micro=miss,
        output_micro=max(0, int(provider_output_micro or 0)),
        peak_multiplier=multiplier,
    )


def quote(delta: Any, meta: Any, occurred_at: datetime | None = None) -> DeepSeekQuote:
    band = time_band(occurred_at)
    rates = rates_for(
        str(getattr(meta, "model_name", "") or ""),
        int(getattr(meta, "input_price_micro", 0) or 0),
        int(getattr(meta, "output_price_micro", 0) or 0),
    )
    multiplier = rates.peak_multiplier if band == PEAK else 1.0
    hit_price = _scaled(rates.cache_hit_micro, multiplier)
    miss_price = _scaled(rates.cache_miss_micro, multiplier)
    output_price = _scaled(rates.output_micro, multiplier)

    hit_tokens = max(0, int(getattr(delta, "cache_read_tokens", 0) or 0))
    input_tokens = max(0, int(getattr(delta, "input_tokens", 0) or 0))
    miss_tokens = max(0, input_tokens - hit_tokens) + max(
        0, int(getattr(delta, "cache_creation_tokens", 0) or 0)
    )
    output_tokens = max(0, int(getattr(delta, "output_tokens", 0) or 0))
    numerator = (
        hit_tokens * hit_price
        + miss_tokens * miss_price
        + output_tokens * output_price
    )
    return DeepSeekQuote(
        amount_micro=(numerator + 500_000) // 1_000_000,
        band=band,
        cache_hit_price_micro=hit_price,
        cache_miss_price_micro=miss_price,
        output_price_micro=output_price,
    )


def profile_updated_at() -> str:
    return str(load_profile().get("updated_at") or "")


def profile_is_stale(days: int = 90) -> bool:
    stamp = profile_updated_at()
    if not stamp:
        return True
    try:
        updated = datetime.fromisoformat(stamp)
    except ValueError:
        return True
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return (datetime.now(UTC) - updated).days >= days


def reset_state_for_tests() -> None:
    global _profile, _profile_mtime
    _profile = None
    _profile_mtime = 0.0


def _empty_profile() -> dict[str, Any]:
    return {
        "timezone": "Asia/Shanghai",
        "peak_windows": [list(item) for item in DEFAULT_WINDOWS],
        "peak_multiplier": 2.0,
        "models": {},
        "holidays": [],
        "makeup_workdays": [],
    }


def _windows(profile: dict[str, Any]) -> list[tuple[time, time]]:
    raw = profile.get("peak_windows")
    if not isinstance(raw, list) or not raw:
        raw = [list(item) for item in DEFAULT_WINDOWS]
    windows: list[tuple[time, time]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            windows.append((time.fromisoformat(str(item[0])), time.fromisoformat(str(item[1]))))
        except ValueError:
            continue
    return windows or [
        (time.fromisoformat(start), time.fromisoformat(end))
        for start, end in DEFAULT_WINDOWS
    ]


def _string_set(value: Any) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {str(item) for item in value if item}


def _micro(value: Any, fallback: int) -> int:
    if value is None:
        return max(0, int(fallback or 0))
    try:
        price = float(value)
    except (TypeError, ValueError):
        return max(0, int(fallback or 0))
    return max(0, int(round(price * 1_000_000)))


def _float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _scaled(value: int, multiplier: float) -> int:
    return max(0, int(round(value * multiplier)))