"""DeepSeek official balance snapshots, derived spend and reconciliation."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx
from loguru import logger
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import deepseek_pricing, model_prices
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.secret_codec import SecretCodecError, decrypt_secret, redact_secret_text
from app.core.timeutils import utc_iso
from app.models.agent import Agent
from app.models.llm import LlmProvider
from app.models.usage import LlmUsageEvent, VendorBalanceSnapshot, VendorBalanceState

VENDOR = "deepseek"
BALANCE_PATH = "/user/balance"
MAX_ATTRIBUTION_ROWS = 20

_account_locks: dict[str, asyncio.Lock] = {}
_poll_task: asyncio.Task[None] | None = None
_last_cleanup_date: date | None = None


class BalanceError(RuntimeError):
    pass


class BalanceAuthError(BalanceError):
    pass


class BalanceFormatError(BalanceError):
    pass


@dataclass(frozen=True, slots=True)
class BalanceInfo:
    currency: str
    total_micro: int
    granted_micro: int
    topped_up_micro: int
    is_available: bool


@dataclass(frozen=True, slots=True)
class ProviderAccount:
    account_key: str
    providers: tuple[LlmProvider, ...]
    api_key: str
    base_url: str
    canonical: LlmProvider


@dataclass(slots=True)
class SpendWindow:
    official_micro: int = 0
    topup_micro: int = 0
    dirty: bool = False
    coverage: float = 0.0
    by_date: dict[str, int] = field(default_factory=dict)
    coverage_by_date: dict[str, float] = field(default_factory=dict)
    dirty_by_date: dict[str, bool] = field(default_factory=dict)


def balance_url(base_url: str) -> str:
    parts = urlsplit((base_url or "").strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("invalid DeepSeek base_url")
    return urlunsplit((parts.scheme, parts.netloc, BALANCE_PATH, "", ""))


def account_key_for(api_key: str) -> str:
    raw = f"{VENDOR}\x00{(api_key or '').strip()}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


async def fetch_balance(
    api_key: str,
    base_url: str,
    *,
    timeout: float | None = None,
    retries: int = 2,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[BalanceInfo], bool]:
    url = balance_url(base_url)
    limit = timeout if timeout is not None else float(
        getattr(settings, "deepseek_balance_timeout_seconds", 10.0)
    )
    if client is None:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(limit, connect=min(5.0, limit)),
            trust_env=settings.llm_trust_env,
        ) as owned:
            return await _fetch_with_client(
                owned, url, api_key, retries=retries
            )
    return await _fetch_with_client(client, url, api_key, retries=retries)


async def _fetch_with_client(
    client: httpx.AsyncClient,
    url: str,
    api_key: str,
    *,
    retries: int,
) -> tuple[list[BalanceInfo], bool]:
    last_error = "balance request failed"
    for attempt in range(retries + 1):
        try:
            response = await client.get(
                url,
                headers={
                    "Authorization": f"Bearer {(api_key or '').strip()}",
                    "Accept": "application/json",
                },
            )
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                await asyncio.sleep(0.4 * (2**attempt))
                continue
            raise BalanceError(last_error) from exc

        if response.status_code in (401, 403):
            raise BalanceAuthError(f"HTTP {response.status_code}")
        if response.status_code == 429 or response.status_code >= 500:
            last_error = f"HTTP {response.status_code}"
            if attempt < retries:
                await asyncio.sleep(0.4 * (2**attempt))
                continue
            raise BalanceError(last_error)
        if response.status_code >= 400:
            raise BalanceError(f"HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise BalanceFormatError("balance response is not JSON") from exc
        return _parse_balance(payload)
    raise BalanceError(last_error)


def _parse_balance(payload: Any) -> tuple[list[BalanceInfo], bool]:
    if not isinstance(payload, dict):
        raise BalanceFormatError("balance response must be an object")
    is_available = bool(payload.get("is_available", True))
    rows = payload.get("balance_infos")
    if not isinstance(rows, list):
        raise BalanceFormatError("balance_infos missing")
    infos: list[BalanceInfo] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        currency = str(item.get("currency") or "").strip().upper()
        if not currency:
            continue
        infos.append(
            BalanceInfo(
                currency=currency,
                total_micro=_micro(item.get("total_balance")),
                granted_micro=_micro(item.get("granted_balance")),
                topped_up_micro=_micro(item.get("topped_up_balance")),
                is_available=is_available,
            )
        )
    if not infos:
        raise BalanceFormatError("balance_infos is empty")
    return infos, is_available


def _micro(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        amount = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError) as exc:
        raise BalanceFormatError("invalid balance amount") from exc
    return int((amount * Decimal("1000000")).to_integral_value(rounding=ROUND_HALF_UP))


async def sync_once(
    session: AsyncSession | None = None,
    *,
    ignore_backoff: bool = False,
) -> dict[str, int]:
    if session is None:
        async with SessionLocal() as owned:
            return await _sync(owned, ignore_backoff=ignore_backoff)
    return await _sync(session, ignore_backoff=ignore_backoff)


async def _sync(session: AsyncSession, *, ignore_backoff: bool) -> dict[str, int]:
    providers = await _deepseek_providers(session)
    if not providers:
        return {"providers": 0, "accounts": 0, "synced": 0, "failed": 0, "skipped": 0}

    accounts, failures = _resolve_accounts(providers)
    interval = max(1, int(getattr(settings, "deepseek_balance_poll_minutes", 5)))
    for provider, error in failures:
        await _upsert_state(
            session,
            provider.provider_key,
            "",
            "error",
            None,
            error,
            success=False,
            interval_minutes=interval,
        )

    synced = failed = skipped = 0
    for account in accounts:
        outcome = await _sync_account(
            session,
            account,
            interval_minutes=interval,
            ignore_backoff=ignore_backoff,
        )
        if outcome == "ok":
            synced += 1
        elif outcome == "skipped":
            skipped += 1
        else:
            failed += 1

    await _cleanup_snapshots(session)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        logger.warning("[balance] snapshot race skipped: {}", str(exc)[:160])
    return {
        "providers": len(providers),
        "accounts": len(accounts),
        "synced": synced,
        "failed": failed + len(failures),
        "skipped": skipped,
    }


async def _sync_account(
    session: AsyncSession,
    account: ProviderAccount,
    *,
    interval_minutes: int,
    ignore_backoff: bool,
) -> str:
    if not ignore_backoff:
        state = await session.get(VendorBalanceState, account.canonical.provider_key)
        if state is not None and state.next_attempt_at is not None:
            if state.next_attempt_at > _naive_now():
                return "skipped"

    lock = _account_locks.setdefault(account.account_key, asyncio.Lock())
    async with lock:
        try:
            infos, is_available = await fetch_balance(account.api_key, account.base_url)
        except BalanceAuthError as exc:
            await _mark_group(
                session,
                account,
                "auth_error",
                None,
                f"余额接口鉴权失败：{exc}",
                interval_minutes=interval_minutes,
            )
            return "failed"
        except Exception as exc:  # noqa: BLE001 - one account must not stop the loop
            await _mark_group(
                session,
                account,
                "error",
                None,
                str(exc),
                interval_minutes=interval_minutes,
            )
            return "failed"

        await _write_snapshots(session, account, infos)
        status = "ok" if is_available else "unavailable"
        await _mark_group(
            session,
            account,
            status,
            is_available,
            "",
            interval_minutes=interval_minutes,
            success=True,
        )
        return "ok"


async def _mark_group(
    session: AsyncSession,
    account: ProviderAccount,
    status: str,
    is_available: bool | None,
    error: str,
    *,
    interval_minutes: int,
    success: bool = False,
) -> None:
    for provider in account.providers:
        await _upsert_state(
            session,
            provider.provider_key,
            account.account_key,
            status,
            is_available,
            error,
            success=success,
            interval_minutes=interval_minutes,
        )


async def _upsert_state(
    session: AsyncSession,
    provider_key: str,
    account_key: str,
    status: str,
    is_available: bool | None,
    error: str,
    *,
    success: bool,
    interval_minutes: int,
) -> None:
    state = await session.get(VendorBalanceState, provider_key)
    now = _naive_now()
    if state is None:
        state = VendorBalanceState(provider_key=provider_key, vendor=VENDOR)
        session.add(state)
    state.vendor = VENDOR
    if account_key:
        state.account_key = account_key
    state.status = status
    state.is_available = is_available
    state.last_attempt_at = now
    state.last_error = redact_secret_text(error)[:500] if error else ""
    if success:
        state.last_success_at = now
        state.consecutive_failures = 0
        state.next_attempt_at = None
        return
    failures = max(0, int(state.consecutive_failures or 0)) + 1
    state.consecutive_failures = failures
    backoff = min(interval_minutes * 60 * (2 ** min(failures - 1, 6)), 3600)
    state.next_attempt_at = now + timedelta(seconds=backoff)


async def _write_snapshots(
    session: AsyncSession,
    account: ProviderAccount,
    infos: list[BalanceInfo],
) -> None:
    captured_at = _minute_now()
    stat_date = _local_date(captured_at)
    for info in infos:
        existing = (
            await session.execute(
                select(VendorBalanceSnapshot).where(
                    VendorBalanceSnapshot.account_key == account.account_key,
                    VendorBalanceSnapshot.currency == info.currency,
                    VendorBalanceSnapshot.captured_at == captured_at,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                VendorBalanceSnapshot(
                    vendor=VENDOR,
                    account_key=account.account_key,
                    provider_key=account.canonical.provider_key,
                    currency=info.currency,
                    total_micro=info.total_micro,
                    granted_micro=info.granted_micro,
                    topped_up_micro=info.topped_up_micro,
                    is_available=info.is_available,
                    captured_at=captured_at,
                    stat_date=stat_date,
                )
            )
        else:
            existing.total_micro = info.total_micro
            existing.granted_micro = info.granted_micro
            existing.topped_up_micro = info.topped_up_micro
            existing.is_available = info.is_available


async def _cleanup_snapshots(session: AsyncSession) -> None:
    global _last_cleanup_date
    today = _local_today()
    if _last_cleanup_date == today:
        return
    _last_cleanup_date = today
    retention = max(1, int(getattr(settings, "deepseek_balance_retention_days", 90)))
    cutoff = today - timedelta(days=retention)
    await session.execute(
        delete(VendorBalanceSnapshot).where(VendorBalanceSnapshot.stat_date < cutoff)
    )


async def overview(
    session: AsyncSession,
    start: date,
    end: date,
    *,
    dimension: str = "agent",
) -> dict[str, Any]:
    if start > end:
        raise ValueError("start must not be after end")
    if dimension not in {"agent", "model"}:
        raise ValueError("dimension must be agent or model")

    providers = await _deepseek_providers(session)
    if not providers:
        return {
            "enabled": False,
            "available": False,
            "currency": settings.usage_currency,
            "timezone": settings.usage_timezone,
            "range": {"start": start.isoformat(), "end": end.isoformat()},
            "accounts": [],
            "errors": [],
            "reconciliation": {
                "totals": _empty_totals(),
                "items": [],
                "attribution": [],
            },
            "notes": [],
        }

    accounts, failures = _resolve_accounts(providers)
    states = await _load_states(session, [provider.provider_key for provider in providers])
    today = _local_today()
    month_start = today.replace(day=1)
    load_start = min(start, month_start)
    load_end = max(end, today)
    snapshots = await _load_snapshots(
        session,
        [account.account_key for account in accounts],
        load_start,
        load_end,
    )
    interval = max(1, int(getattr(settings, "deepseek_balance_poll_minutes", 5)))
    target_currency = settings.usage_currency.upper()

    account_views: list[dict[str, Any]] = []
    all_provider_keys: set[str] = set()
    official_by_date: dict[str, int] = {}
    local_by_date: dict[str, int] = {}
    coverage_by_date: dict[str, float] = {}
    dirty_by_date: dict[str, bool] = {}
    official_total = local_total = topup_total = 0
    coverages: list[float] = []
    dirty_any = False
    available = False

    currency_mismatch = False
    for account in accounts:
        provider_keys = [provider.provider_key for provider in account.providers]
        account_snapshots = snapshots.get(account.account_key, {})
        series = account_snapshots.get(target_currency, [])
        has_target_currency = bool(series)
        if has_target_currency:
            all_provider_keys.update(provider_keys)
            local_micro, local_days = await _local_spend(
                session, provider_keys, start, end
            )
        else:
            local_micro, local_days = 0, {}
            if account_snapshots:
                currency_mismatch = True
        window = _spend_window(series, start, end, interval)
        latest = _latest_balances(account_snapshots)
        account_state = states.get(account.canonical.provider_key)
        today_window = _spend_window(
            snapshots.get(account.account_key, {}).get(target_currency, []),
            today,
            today,
            interval,
        )
        month_window = _spend_window(
            snapshots.get(account.account_key, {}).get(target_currency, []),
            month_start,
            today,
            interval,
        )
        if not latest:
            status = account_state.status if account_state is not None else "pending"
        else:
            status = account_state.status if account_state is not None else "ok"
        available = available or bool(latest)
        account_views.append(
            {
                "account_key": account.account_key,
                "provider_keys": provider_keys,
                "display_names": [
                    provider.display_name or provider.provider_key
                    for provider in account.providers
                ],
                "status": status,
                "is_available": (
                    account_state.is_available
                    if account_state is not None
                    else (latest[0]["is_available"] if latest else None)
                ),
                "balances": latest,
                "last_success_at": utc_iso(
                    account_state.last_success_at if account_state is not None else None
                ),
                "last_error": account_state.last_error if account_state is not None else "",
                "today_spend": _money(today_window.official_micro),
                "month_spend": _money(month_window.official_micro),
            }
        )

        if has_target_currency:
            official_total += window.official_micro
            local_total += local_micro
            topup_total += window.topup_micro
            dirty_any = dirty_any or window.dirty
            coverages.append(window.coverage)
        for day, amount in window.by_date.items():
            official_by_date[day] = official_by_date.get(day, 0) + amount
        for day, amount in local_days.items():
            local_by_date[day] = local_by_date.get(day, 0) + amount
        for day, value in window.coverage_by_date.items():
            current = coverage_by_date.get(day)
            coverage_by_date[day] = value if current is None else min(current, value)
        for day, value in window.dirty_by_date.items():
            dirty_by_date[day] = dirty_by_date.get(day, False) or value

    coverage = min(coverages) if coverages else 0.0
    totals_status = _reconcile_status(
        official_total, local_total, coverage, dirty_any
    )
    factor = _calibrated_factor(official_total, local_total, totals_status)
    items = []
    cursor = start
    while cursor <= end:
        day = cursor.isoformat()
        official = official_by_date.get(day, 0)
        local = local_by_date.get(day, 0)
        day_coverage = coverage_by_date.get(day, 0.0)
        day_dirty = dirty_by_date.get(day, False)
        day_status = _reconcile_status(
            official,
            local,
            day_coverage,
            day_dirty,
        )
        items.append(
            {
                "date": day,
                "official": _money(official),
                "local": _money(local),
                "diff": _money(official - local),
                "ratio": _ratio(official, local),
                "status": day_status,
                "coverage": round(day_coverage, 4),
                "factor": _calibrated_factor(official, local, day_status),
            }
        )
        cursor += timedelta(days=1)

    attribution = await _attribution(
        session,
        all_provider_keys,
        start,
        end,
        dimension=dimension,
        factor=factor,
    )
    notes = [
        "官方余额为账户级，包含同账户下所有 key/应用的消费",
        f"余额差分按 {interval} 分钟快照估算，日终建议以官方账单为准",
        "充值或赠金过期会造成余额波动，相关日期会标记为 dirty",
    ]
    if currency_mismatch:
        notes.append("部分账户币种与统计币种不一致，只展示余额，不参与对账")
    if deepseek_pricing.profile_is_stale():
        notes.append("DeepSeek 本地价格表可能过期，请按官方价格页更新")
    errors = [
        {
            "provider_key": provider.provider_key,
            "display_name": provider.display_name or provider.provider_key,
            "error": redact_secret_text(error)[:500],
        }
        for provider, error in failures
    ]
    return {
        "enabled": True,
        "available": available,
        "currency": target_currency,
        "timezone": settings.usage_timezone,
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "accounts": account_views,
        "errors": errors,
        "reconciliation": {
            "totals": {
                "official": _money(official_total),
                "local": _money(local_total),
                "diff": _money(official_total - local_total),
                "ratio": _ratio(official_total, local_total),
                "status": totals_status,
                "coverage": round(coverage, 4),
                "factor": factor,
                "topup": _money(topup_total),
            },
            "items": items,
            "attribution": attribution,
        },
        "notes": notes,
    }


async def _deepseek_providers(session: AsyncSession) -> list[LlmProvider]:
    rows = (
        await session.execute(
            select(LlmProvider)
            .where(LlmProvider.is_active.is_(True))
            .order_by(LlmProvider.id.asc())
        )
    ).scalars().all()
    return [
        row
        for row in rows
        if model_prices.vendor_for_base_url(row.base_url) == VENDOR
    ]


def _resolve_accounts(
    providers: list[LlmProvider],
) -> tuple[list[ProviderAccount], list[tuple[LlmProvider, str]]]:
    groups: dict[str, list[LlmProvider]] = {}
    keys: dict[str, str] = {}
    failures: list[tuple[LlmProvider, str]] = []
    for provider in providers:
        try:
            api_key = decrypt_secret(provider.api_key_cipher)
        except SecretCodecError:
            failures.append((provider, "API Key 无法解密"))
            continue
        if not api_key.strip():
            failures.append((provider, "API Key 为空"))
            continue
        account_key = account_key_for(api_key)
        groups.setdefault(account_key, []).append(provider)
        keys[account_key] = api_key

    accounts: list[ProviderAccount] = []
    for account_key, items in groups.items():
        canonical = min(items, key=lambda item: item.id)
        accounts.append(
            ProviderAccount(
                account_key=account_key,
                providers=tuple(items),
                api_key=keys[account_key],
                base_url=canonical.base_url,
                canonical=canonical,
            )
        )
    return accounts, failures


async def _load_states(
    session: AsyncSession, provider_keys: list[str]
) -> dict[str, VendorBalanceState]:
    if not provider_keys:
        return {}
    rows = (
        await session.execute(
            select(VendorBalanceState).where(
                VendorBalanceState.provider_key.in_(provider_keys)
            )
        )
    ).scalars().all()
    return {row.provider_key: row for row in rows}


async def _load_snapshots(
    session: AsyncSession,
    account_keys: list[str],
    start: date,
    end: date,
) -> dict[str, dict[str, list[VendorBalanceSnapshot]]]:
    if not account_keys:
        return {}
    rows = (
        await session.execute(
            select(VendorBalanceSnapshot)
            .where(
                VendorBalanceSnapshot.account_key.in_(account_keys),
                VendorBalanceSnapshot.stat_date >= start - timedelta(days=1),
                VendorBalanceSnapshot.stat_date <= end + timedelta(days=1),
            )
            .order_by(
                VendorBalanceSnapshot.account_key.asc(),
                VendorBalanceSnapshot.currency.asc(),
                VendorBalanceSnapshot.captured_at.asc(),
            )
        )
    ).scalars().all()
    out: dict[str, dict[str, list[VendorBalanceSnapshot]]] = {}
    for row in rows:
        out.setdefault(row.account_key, {}).setdefault(row.currency, []).append(row)
    return out


def _spend_window(
    rows: list[VendorBalanceSnapshot],
    start: date,
    end: date,
    interval_minutes: int,
) -> SpendWindow:
    window = SpendWindow()
    if not rows:
        return window
    pairs = 0
    good_pairs = 0
    expected = max(1, int((24 * 60) / max(1, interval_minutes)))
    day_pairs: dict[str, int] = {}
    day_good: dict[str, int] = {}
    for prev, curr in zip(rows, rows[1:], strict=False):
        if not (start <= curr.stat_date <= end):
            continue
        pairs += 1
        day = curr.stat_date.isoformat()
        day_pairs[day] = day_pairs.get(day, 0) + 1
        gap_minutes = max(
            0.0, (curr.captured_at - prev.captured_at).total_seconds() / 60
        )
        if gap_minutes <= max(10, interval_minutes * 2):
            good_pairs += 1
            day_good[day] = day_good.get(day, 0) + 1
        delta = prev.total_micro - curr.total_micro
        if delta > 0:
            window.official_micro += delta
            window.by_date[day] = window.by_date.get(day, 0) + delta
        elif delta < 0:
            window.topup_micro += -delta
            window.dirty = True
            window.dirty_by_date[day] = True
        # A topped-up increase while total did not rise means a top-up or
        # reclassification, not normal token spend.
        if delta <= 0 and curr.topped_up_micro > prev.topped_up_micro:
            window.dirty = True
            window.dirty_by_date[day] = True
    if pairs == 0:
        return window
    days = max(1, (end - start).days + 1)
    window.coverage = min(1.0, good_pairs / (expected * days))
    for day, _count in day_pairs.items():
        window.coverage_by_date[day] = min(1.0, day_good.get(day, 0) / expected)
    return window


def _latest_balances(
    snapshots_by_currency: dict[str, list[VendorBalanceSnapshot]],
) -> list[dict[str, Any]]:
    output = []
    for currency, rows in sorted(snapshots_by_currency.items()):
        if not rows:
            continue
        latest = rows[-1]
        output.append(
            {
                "currency": currency,
                "total": _money(latest.total_micro),
                "granted": _money(latest.granted_micro),
                "topped_up": _money(latest.topped_up_micro),
                "is_available": latest.is_available,
                "captured_at": utc_iso(latest.captured_at),
            }
        )
    return output


async def _local_spend(
    session: AsyncSession,
    provider_keys: list[str],
    start: date,
    end: date,
) -> tuple[int, dict[str, int]]:
    if not provider_keys:
        return 0, {}
    rows = (
        await session.execute(
            select(
                LlmUsageEvent.stat_date,
                func.coalesce(func.sum(LlmUsageEvent.amount_micro), 0),
            )
            .where(
                LlmUsageEvent.provider_key.in_(provider_keys),
                LlmUsageEvent.stat_date >= start,
                LlmUsageEvent.stat_date <= end,
            )
            .group_by(LlmUsageEvent.stat_date)
        )
    ).all()
    by_date: dict[str, int] = {}
    total = 0
    for stat_date, amount in rows:
        value = int(amount or 0)
        by_date[stat_date.isoformat()] = by_date.get(stat_date.isoformat(), 0) + value
        total += value
    return total, by_date


async def _attribution(
    session: AsyncSession,
    provider_keys: set[str],
    start: date,
    end: date,
    *,
    dimension: str,
    factor: float | None,
) -> list[dict[str, Any]]:
    if not provider_keys:
        return []
    filters = [
        LlmUsageEvent.provider_key.in_(list(provider_keys)),
        LlmUsageEvent.stat_date >= start,
        LlmUsageEvent.stat_date <= end,
    ]
    amount = func.coalesce(func.sum(LlmUsageEvent.amount_micro), 0)
    if dimension == "model":
        stmt = (
            select(
                LlmUsageEvent.provider_key,
                LlmUsageEvent.model_name,
                amount,
            )
            .where(*filters)
            .group_by(LlmUsageEvent.provider_key, LlmUsageEvent.model_name)
            .order_by(amount.desc())
        )
        rows = (await session.execute(stmt)).all()
        entries = [
            {
                "key": f"{provider_key}/{model_name}",
                "label": f"{provider_key}/{model_name}",
                "amount_micro": int(value or 0),
            }
            for provider_key, model_name, value in rows
        ]
    else:
        stmt = (
            select(LlmUsageEvent.agent_id, amount)
            .where(*filters)
            .group_by(LlmUsageEvent.agent_id)
            .order_by(amount.desc())
        )
        rows = (await session.execute(stmt)).all()
        keys = [str(row[0] or "") for row in rows if row[0]]
        labels = await _agent_labels(session, keys)
        entries = [
            {
                "key": str(row[0] or ""),
                "label": labels.get(str(row[0] or ""), str(row[0] or "")),
                "amount_micro": int(row[1] or 0),
            }
            for row in rows
        ]

    total = sum(item["amount_micro"] for item in entries)
    entries = entries[:MAX_ATTRIBUTION_ROWS]
    return [
        {
            "dimension": dimension,
            "key": item["key"],
            "label": item["label"],
            "local_amount": _money(item["amount_micro"]),
            "calibrated_amount": (
                _money(int(round(item["amount_micro"] * factor)))
                if factor is not None
                else None
            ),
            "share": round(item["amount_micro"] / total, 6) if total else 0,
        }
        for item in entries
    ]


async def _agent_labels(session: AsyncSession, agent_ids: list[str]) -> dict[str, str]:
    if not agent_ids:
        return {}
    rows = (
        await session.execute(
            select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids))
        )
    ).all()
    return {str(row[0]): str(row[1] or "") for row in rows}


def _reconcile_status(
    official_micro: int,
    local_micro: int,
    coverage: float,
    dirty: bool,
) -> str:
    if coverage < 0.8:
        return "insufficient"
    if dirty:
        return "dirty"
    if local_micro <= 0:
        return "ok" if official_micro <= 0 else "mismatch"
    diff = official_micro - local_micro
    ratio = diff / local_micro
    if abs(ratio) > 0.3:
        return "mismatch"
    tolerance = float(getattr(settings, "deepseek_balance_reconcile_tolerance", 0.1))
    minimum = int(getattr(settings, "deepseek_balance_min_abs_micro", 100_000))
    if abs(diff) > max(minimum, tolerance * official_micro):
        return "warn"
    return "ok"


def _calibrated_factor(
    official_micro: int, local_micro: int, status: str
) -> float | None:
    if status not in {"ok", "warn"} or local_micro <= 0:
        return None
    raw = official_micro / local_micro
    if raw <= 0:
        return None
    return round(max(0.5, min(2.0, raw)), 6)


def _ratio(official_micro: int, local_micro: int) -> float | None:
    if local_micro <= 0:
        return None
    return round((official_micro - local_micro) / local_micro, 6)


def _empty_totals() -> dict[str, Any]:
    return {
        "official": 0.0,
        "local": 0.0,
        "diff": 0.0,
        "ratio": None,
        "status": "insufficient",
        "coverage": 0.0,
        "factor": None,
        "topup": 0.0,
    }


def _money(micro: int) -> float:
    return round(micro / 1_000_000, 6)


def _naive_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _minute_now() -> datetime:
    now = datetime.now(UTC)
    return now.replace(second=0, microsecond=0, tzinfo=None)


def _local_today() -> date:
    return datetime.now(UTC).astimezone(ZoneInfo(settings.usage_timezone)).date()


def _local_date(value: datetime) -> date:
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return aware.astimezone(ZoneInfo(settings.usage_timezone)).date()


async def _poll_loop() -> None:
    while True:
        try:
            await sync_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - loop must survive one bad cycle
            logger.warning("[balance] sync failed: {}", str(exc)[:200])
        minutes = max(1, int(getattr(settings, "deepseek_balance_poll_minutes", 5)))
        await asyncio.sleep(minutes * 60)


def start_poll_loop() -> None:
    global _poll_task
    if not bool(getattr(settings, "deepseek_balance_enabled", True)):
        return
    if int(getattr(settings, "deepseek_balance_poll_minutes", 5)) <= 0:
        return
    if _poll_task is None or _poll_task.done():
        _poll_task = asyncio.create_task(_poll_loop())


async def stop_poll_loop() -> None:
    global _poll_task
    task = _poll_task
    _poll_task = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def reset_state_for_tests() -> None:
    global _poll_task, _last_cleanup_date
    _poll_task = None
    _last_cleanup_date = None
    _account_locks.clear()