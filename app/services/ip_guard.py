"""IP guard: nginx log rate detection, tiered auto bans and edge sync.

Flow:
- The leader-only log tailer watches the nginx combined access log and counts
  requests per IP in a sliding window. Exceeding the threshold creates a tiered
  auto ban (duration ladder, see ``ip_guard_ban_seconds``).
- All requests pass through ``IpBanMiddleware`` which rejects active bans with
  HTTP 429 (or closes WebSocket with 1008).
- The leader maintenance loop expires finished bans and syncs the active IP set
  to the nginx geo blocklist file and to the OSS Bucket Policy deny statement.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import tempfile
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.ip_ban import IpBan
from app.services import runtime
from app.services.oss_storage import get_oss_storage

SOURCE_AUTO = "auto"
SOURCE_MANUAL = "manual"
OSS_POLICY_SID = "ocean-harness-ip-guard"
MAX_MANUAL_DURATION_SECONDS = 10 * 365 * 24 * 3600

_ACCESS_RE = re.compile(
    r'^(\S+)\s+\S+\s+\S+\s+\[[^\]]+\]\s+"([^"]*)"\s+(\d{3})\s+(\d+|-)'
)


# ------------------------------------------------------------------ ip helpers
def normalize_ip(raw: str) -> str:
    value = (raw or "").strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    if "%" in value:
        value = value.split("%", 1)[0]
    addr = ipaddress.ip_address(value)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def _parse_networks(raw: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in (raw or "").split(","):
        item = part.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("[ip-guard] invalid whitelist entry: {}", item)
    return networks


_whitelist_cache: tuple[str, list[Any]] | None = None


def whitelist_networks() -> list[Any]:
    global _whitelist_cache
    raw = settings.ip_guard_whitelist or ""
    if _whitelist_cache is None or _whitelist_cache[0] != raw:
        _whitelist_cache = (raw, _parse_networks(raw))
    return _whitelist_cache[1]


def is_whitelisted(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for net in whitelist_networks():
        if addr.version == net.version and addr in net:
            return True
    return False


def is_ignored_path(path: str) -> bool:
    items = {
        item.strip()
        for item in (settings.ip_guard_ignore_paths or "").split(",")
        if item.strip()
    }
    return path in items


def ban_durations() -> list[int]:
    values: list[int] = []
    for part in (settings.ip_guard_ban_seconds or "").split(","):
        try:
            value = int(part.strip())
        except ValueError:
            continue
        if value > 0:
            values.append(value)
    return values or [60, 120, 300, 43200, 604800]


# ------------------------------------------------------------------ ban CRUD
def active_filters(now: datetime) -> list[Any]:
    return [
        IpBan.released_at.is_(None),
        or_(IpBan.expires_at.is_(None), IpBan.expires_at > now),
    ]


def is_active(row: IpBan, now: datetime | None = None) -> bool:
    if row.released_at is not None:
        return False
    current = now or utcnow()
    return row.expires_at is None or row.expires_at > current


def remaining_seconds_for(row: IpBan, now: datetime | None = None) -> int | None:
    if row.released_at is not None:
        return 0
    if row.expires_at is None:
        return None
    current = now or utcnow()
    return max(0, int((row.expires_at - current).total_seconds()))


async def get_active_ban(
    session: AsyncSession, ip: str, now: datetime | None = None
) -> IpBan | None:
    current = now or utcnow()
    stmt = (
        select(IpBan)
        .where(IpBan.ip == ip, *active_filters(current))
        .order_by(IpBan.banned_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


async def list_active_ips(
    session: AsyncSession, now: datetime | None = None
) -> list[str]:
    current = now or utcnow()
    stmt = (
        select(IpBan.ip)
        .where(*active_filters(current))
        .order_by(IpBan.banned_at.desc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    seen: set[str] = set()
    out: list[str] = []
    for ip in rows:
        if ip not in seen:
            seen.add(ip)
            out.append(ip)
    return out


def _validate_duration(duration_seconds: int | None) -> int | None:
    if duration_seconds is None:
        return None
    value = int(duration_seconds)
    if value < 1:
        raise ServiceError("封禁时长必须大于 0 秒", 400)
    if value > MAX_MANUAL_DURATION_SECONDS:
        raise ServiceError("封禁时长过长", 400)
    return value


async def create_manual_ban(
    session: AsyncSession,
    *,
    ip: str,
    duration_seconds: int | None,
    reason: str,
    created_by: str,
) -> IpBan:
    try:
        normalized = normalize_ip(ip)
    except ValueError as exc:
        raise ServiceError("IP 地址格式不正确", 400) from exc
    if is_whitelisted(normalized):
        raise ServiceError("该 IP 在白名单内，无法封禁", 400)
    duration = _validate_duration(duration_seconds)
    now = utcnow()
    if await get_active_ban(session, normalized, now) is not None:
        raise ServiceError("该 IP 当前已在封禁中，请调整封禁时长或先解封", 409)
    reason_text = (reason or "").strip()[:200] or "管理员手动封禁"
    row = IpBan(
        ip=normalized,
        source=SOURCE_MANUAL,
        category="manual",
        level=None,
        reason=reason_text,
        duration_seconds=duration,
        banned_at=now,
        expires_at=None if duration is None else now + timedelta(seconds=duration),
        created_by=(created_by or "")[:64],
    )
    session.add(row)
    await session.flush()
    return row


async def update_ban_duration(
    session: AsyncSession, row: IpBan, duration_seconds: int | None
) -> IpBan:
    now = utcnow()
    if not is_active(row, now):
        raise ServiceError("该封禁已结束，无法调整封禁时长", 409)
    duration = _validate_duration(duration_seconds)
    row.duration_seconds = duration
    row.expires_at = None if duration is None else now + timedelta(seconds=duration)
    await session.flush()
    return row


async def release_ban(
    session: AsyncSession, row: IpBan, released_by: str
) -> IpBan:
    now = utcnow()
    if not is_active(row, now):
        raise ServiceError("该封禁已结束，无需解封", 409)
    row.released_at = now
    row.release_reason = "manual"
    row.released_by = (released_by or "")[:64]
    await session.flush()
    return row


async def sweep_expired(session: AsyncSession, now: datetime | None = None) -> list[str]:
    current = now or utcnow()
    stmt = select(IpBan).where(
        IpBan.released_at.is_(None),
        IpBan.expires_at.is_not(None),
        IpBan.expires_at <= current,
    )
    rows = (await session.execute(stmt)).scalars().all()
    released: list[str] = []
    for row in rows:
        row.released_at = row.expires_at or current
        row.release_reason = "expired"
        if row.ip not in released:
            released.append(row.ip)
    if rows:
        await session.flush()
    return released


async def trigger_auto_ban(
    session: AsyncSession,
    *,
    ip: str,
    count: int,
    errors: int = 0,
    now: datetime | None = None,
    detail: dict[str, Any] | None = None,
) -> IpBan | None:
    current = now or utcnow()
    try:
        normalized = normalize_ip(ip)
    except ValueError:
        return None
    if is_whitelisted(normalized):
        return None
    if await get_active_ban(session, normalized, current) is not None:
        return None
    durations = ban_durations()
    last = (
        await session.execute(
            select(IpBan)
            .where(IpBan.ip == normalized, IpBan.source == SOURCE_AUTO)
            .order_by(IpBan.banned_at.desc())
            .limit(1)
        )
    ).scalars().first()
    level = 1
    if last is not None:
        reference = last.released_at or last.expires_at or last.banned_at
        escalate_window = max(0, int(settings.ip_guard_escalate_window_seconds))
        if (current - reference).total_seconds() <= escalate_window:
            level = min((last.level or 1) + 1, len(durations))
    duration = durations[min(level, len(durations)) - 1]
    window = max(1, int(settings.ip_guard_window_seconds))
    threshold = max(1, int(settings.ip_guard_max_requests))
    error_threshold = max(1, int(settings.ip_guard_max_errors))
    if errors > error_threshold:
        reason = f"{window} 秒内异常响应 {errors} 次，触发自动封禁"
    else:
        reason = f"{window} 秒内请求 {count} 次，超过阈值 {threshold} 次"
    row = IpBan(
        ip=normalized,
        source=SOURCE_AUTO,
        category="rate_limit",
        level=level,
        reason=reason[:200],
        duration_seconds=duration,
        banned_at=current,
        expires_at=current + timedelta(seconds=duration),
        detail={
            "count": count,
            "errors": errors,
            "window_seconds": window,
            "threshold": threshold,
            "error_threshold": error_threshold,
            **(detail or {}),
        },
    )
    session.add(row)
    await session.flush()
    logger.warning(
        "[ip-guard] auto ban ip={} level={} duration={}s count={} errors={}",
        normalized,
        level,
        duration,
        count,
        errors,
    )
    return row


# ------------------------------------------------------------------ active cache
_active_cache: dict[str, datetime | None] = {}
_cache_loaded_at: float = 0.0
_cache_lock = asyncio.Lock()


def invalidate_active_cache() -> None:
    global _cache_loaded_at
    _cache_loaded_at = 0.0


async def ensure_active_cache(force: bool = False) -> None:
    global _active_cache, _cache_loaded_at
    ttl = max(0.0, float(settings.ip_guard_middleware_cache_seconds))
    if not force and (time.monotonic() - _cache_loaded_at) < ttl:
        return
    async with _cache_lock:
        if not force and (time.monotonic() - _cache_loaded_at) < ttl:
            return
        now = utcnow()
        try:
            async with SessionLocal() as session:
                rows = (
                    await session.execute(
                        select(IpBan).where(*active_filters(now))
                    )
                ).scalars().all()
        except Exception as exc:  # noqa: BLE001 - fail open, keep last cache
            logger.warning("[ip-guard] refresh cache failed: {}", str(exc)[:200])
            _cache_loaded_at = time.monotonic()
            return
        new_cache: dict[str, datetime | None] = {}
        for row in rows:
            if row.ip in new_cache:
                existing = new_cache[row.ip]
                if existing is None:
                    continue
                if row.expires_at is None or row.expires_at > existing:
                    new_cache[row.ip] = row.expires_at
            else:
                new_cache[row.ip] = row.expires_at
        _active_cache = new_cache
        _cache_loaded_at = time.monotonic()


def get_cached_ban(ip: str) -> tuple[bool, float | None]:
    try:
        normalized = normalize_ip(ip)
    except ValueError:
        return False, None
    if normalized not in _active_cache:
        return False, None
    expires_at = _active_cache[normalized]
    if expires_at is None:
        return True, None
    now = utcnow()
    if expires_at <= now:
        _active_cache.pop(normalized, None)
        return False, None
    return True, (expires_at - now).total_seconds()


class IpBanMiddleware:
    """ASGI middleware rejecting active IP bans before the app handles a request."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if not settings.ip_guard_enabled or kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        ip = client[0] if client else ""
        if ip:
            await ensure_active_cache()
            banned, remaining = get_cached_ban(ip)
            if banned:
                if kind == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                retry_after = None if remaining is None else max(1, int(remaining))
                response = JSONResponse(
                    status_code=429,
                    content={
                        "detail": "请求过于频繁，已被限制访问",
                        "retry_after": retry_after,
                    },
                )
                if retry_after is not None:
                    response.headers["Retry-After"] = str(retry_after)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# ------------------------------------------------------------------ log detection
def parse_access_line(line: str) -> tuple[str, str, int] | None:
    """Parse an nginx combined log line into (client_ip, path, status)."""
    match = _ACCESS_RE.match(line.strip())
    if match is None:
        return None
    raw_ip, request, status = match.group(1), match.group(2), int(match.group(3))
    parts = request.split()
    path = parts[1].split("?", 1)[0] if len(parts) >= 2 else "-"
    return raw_ip, path, status


class SlidingWindowCounter:
    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = {}

    def hit(self, ip: str, now: float, window: float) -> int:
        events = self._events.get(ip)
        if events is None:
            events = deque()
            self._events[ip] = events
        events.append(now)
        cutoff = now - window
        while events and events[0] < cutoff:
            events.popleft()
        return len(events)

    def peek(self, ip: str, now: float, window: float) -> int:
        events = self._events.get(ip)
        if not events:
            return 0
        cutoff = now - window
        while events and events[0] < cutoff:
            events.popleft()
        if not events:
            self._events.pop(ip, None)
            return 0
        return len(events)

    def clear(self, ip: str) -> None:
        self._events.pop(ip, None)

    def prune(self, now: float, window: float) -> None:
        cutoff = now - window
        stale = [
            ip for ip, events in self._events.items() if not events or events[-1] < cutoff
        ]
        for ip in stale:
            self._events.pop(ip, None)

    def reset(self) -> None:
        self._events.clear()


class AccessLogTailer:
    """Tail nginx access log and trigger auto bans on per-IP request floods."""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._counter = SlidingWindowCounter()
        self._error_counter = SlidingWindowCounter()
        self._gen: tuple[int, int] | None = None
        self._offset = 0
        self._pending = b""
        self._stopping = False

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name="ip-guard-log-tailer")

    async def stop(self) -> None:
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def reset_for_tests(self) -> None:
        self._counter.reset()
        self._error_counter.reset()
        self._gen = None
        self._offset = 0
        self._pending = b""

    async def _run(self) -> None:
        while not self._stopping and not runtime.is_draining():
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - tailer must survive
                logger.warning("[ip-guard] log poll failed: {}", str(exc)[:200])
            await asyncio.sleep(max(0.1, float(settings.ip_guard_poll_seconds)))

    async def _poll_once(self) -> None:
        path = (settings.ip_guard_access_log or "").strip()
        if not path:
            return
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return
        gen = (st.st_dev, st.st_ino)
        if self._gen != gen or st.st_size < self._offset:
            # New or rotated file: only count requests written from now on.
            self._gen = gen
            self._offset = st.st_size
            self._pending = b""
            return
        if st.st_size <= self._offset:
            return
        with open(path, "rb") as handle:
            handle.seek(self._offset)
            chunk = handle.read(min(st.st_size - self._offset, 4 * 1024 * 1024))
            self._offset = handle.tell()
        data = self._pending + chunk
        lines = data.split(b"\n")
        self._pending = lines.pop() if lines else b""
        if not lines:
            return
        await ensure_active_cache()
        now = time.monotonic()
        window = max(1, int(settings.ip_guard_window_seconds))
        threshold = max(1, int(settings.ip_guard_max_requests))
        error_threshold = max(1, int(settings.ip_guard_max_errors))
        for raw in lines:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            parsed = parse_access_line(line)
            if parsed is None:
                continue
            raw_ip, path_only, status = parsed
            if is_ignored_path(path_only):
                continue
            try:
                ip = normalize_ip(raw_ip)
            except ValueError:
                continue
            if is_whitelisted(ip):
                continue
            if get_cached_ban(ip)[0]:
                continue
            count = self._counter.hit(ip, now, window)
            # 499 is a client-closed stream (SSE disconnect), not abuse.
            is_error = status >= 400 and status != 499
            errors = (
                self._error_counter.hit(ip, now, window)
                if is_error
                else self._error_counter.peek(ip, now, window)
            )
            if count > threshold or errors > error_threshold:
                self._counter.clear(ip)
                self._error_counter.clear(ip)
                await self._ban(ip, count, errors, path_only, window, status)
        self._counter.prune(now, window)
        self._error_counter.prune(now, window)

    async def _ban(
        self, ip: str, count: int, errors: int, path: str, window: int, status: int
    ) -> None:
        try:
            async with SessionLocal() as session:
                row = await trigger_auto_ban(
                    session,
                    ip=ip,
                    count=count,
                    errors=errors,
                    detail={"sample_path": path[:200], "sample_status": status},
                )
                if row is None:
                    return
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - one bad ban must not stop tailer
            logger.warning("[ip-guard] auto ban failed ip={} err={}", ip, str(exc)[:200])
            return
        invalidate_active_cache()


tailer = AccessLogTailer()


# ------------------------------------------------------------------ nginx blocklist sync
_sync_lock = asyncio.Lock()
_oss_sync_lock = asyncio.Lock()
_last_nginx_content: str | None = None
_last_oss_signature: tuple[str, ...] | None = None


def build_nginx_blocklist(ips: list[str]) -> str:
    lines = ["# Managed by ocean_harness ip_guard; do not edit manually."]
    for ip in sorted({ip for ip in ips if ip}):
        lines.append(f"{ip} 1;")
    return "\n".join(lines) + "\n"


async def _run_nginx(args: list[str]) -> tuple[int, str]:
    binary = (settings.ip_guard_nginx_bin or "").strip()
    if not binary or not os.access(binary, os.X_OK):
        return 127, "nginx binary not executable"
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=10)
        return int(proc.returncode or 0), err.decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)[:300]


async def sync_nginx_blocklist(active_ips: list[str]) -> bool:
    global _last_nginx_content
    path = (settings.ip_guard_nginx_blocklist_file or "").strip()
    if not path:
        return False
    filtered = sorted({ip for ip in active_ips if ip and not is_whitelisted(ip)})
    content = build_nginx_blocklist(filtered)
    target = Path(path)
    if not target.parent.is_dir():
        return False
    try:
        existing = target.read_text(encoding="utf-8") if target.exists() else None
    except OSError:
        existing = None
    if existing == content:
        _last_nginx_content = content
        return False
    async with _sync_lock:
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=".ip_blocklist.", dir=str(target.parent)
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, target)
        except OSError as exc:
            logger.warning("[ip-guard] write nginx blocklist failed: {}", str(exc)[:200])
            return False
        _last_nginx_content = content
        code, err = await _run_nginx(["-t"])
        if code != 0:
            if code != 127:
                logger.error("[ip-guard] nginx -t failed: {}", err[:500])
                # Roll back the include file so the next reload (e.g. deploy) stays valid.
                try:
                    if existing is not None:
                        target.write_text(existing, encoding="utf-8")
                    elif target.exists():
                        target.unlink()
                except OSError:
                    pass
                _last_nginx_content = existing
            return False
        code, err = await _run_nginx(["-s", "reload"])
        if code != 0:
            logger.error("[ip-guard] nginx reload failed: {}", err[:500])
        else:
            logger.info("[ip-guard] nginx blocklist synced count={}", len(filtered))
        return True


# ------------------------------------------------------------------ OSS bucket policy sync
def _normalize_for_compare(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _normalize_for_compare(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_for_compare(item) for item in value]
    return value


def build_oss_policy(
    existing_policy: str | None,
    *,
    bucket: str,
    banned_ips: list[str],
    max_ips: int | None = None,
) -> tuple[str | None, str]:
    """Merge the guard deny statement into a Bucket Policy.

    Returns ``(policy_json_or_None, action)`` where action is ``noop``, ``put``
    or ``delete``. Other statements in the existing policy are preserved.
    """
    existing_text = (existing_policy or "").strip()
    original: dict[str, Any] | None = None
    if existing_text:
        try:
            parsed = json.loads(existing_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"现有 Bucket Policy 不是合法 JSON：{exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("现有 Bucket Policy 格式不正确")
        original = parsed
    raw_statements_value = (original or {}).get("Statement") or []
    if not isinstance(raw_statements_value, list):
        raise ValueError("现有 Bucket Policy Statement 格式不正确")
    raw_statements = list(raw_statements_value)
    kept = [
        stmt
        for stmt in raw_statements
        if not (isinstance(stmt, dict) and stmt.get("Sid") == OSS_POLICY_SID)
    ]

    unique: list[str] = []
    seen: set[str] = set()
    for raw in banned_ips:
        try:
            ip = normalize_ip(raw)
        except ValueError:
            continue
        if ip in seen or is_whitelisted(ip):
            continue
        seen.add(ip)
        unique.append(ip)
    if max_ips is not None and max_ips > 0:
        unique = unique[:max_ips]
    unique.sort()

    if unique:
        kept.append(
            {
                "Sid": OSS_POLICY_SID,
                "Effect": "Deny",
                "Action": "oss:*",
                "Principal": ["*"],
                "Resource": [
                    f"acs:oss:*:*:{bucket}/*",
                    f"acs:oss:*:*:{bucket}",
                ],
                "Condition": {
                    "IpAddress": {"acs:SourceIp": unique},
                    # Required by OSS whenever acs:SourceIp is used; wildcard
                    # keeps the condition effectively open to every VPC.
                    "StringLike": {"acs:SourceVpc": ["*"]},
                },
            }
        )

    desired: dict[str, Any] = {
        "Version": str((original or {}).get("Version") or "1"),
        "Statement": kept,
    }
    if original:
        for key, value in original.items():
            if key not in ("Version", "Statement"):
                desired[key] = value

    if original is not None:
        if json.dumps(
            _normalize_for_compare(original), sort_keys=True, ensure_ascii=False
        ) == json.dumps(
            _normalize_for_compare(desired), sort_keys=True, ensure_ascii=False
        ):
            return None, "noop"
    elif not kept:
        return None, "noop"
    if not kept:
        return None, "delete"
    return (
        json.dumps(desired, ensure_ascii=False, separators=(",", ":")),
        "put",
    )


async def sync_oss_policy(active_ips: list[str]) -> bool:
    global _last_oss_signature
    if not settings.ip_guard_oss_sync_enabled:
        return False
    unique: list[str] = []
    seen: set[str] = set()
    for raw in active_ips:
        try:
            ip = normalize_ip(raw)
        except ValueError:
            continue
        if ip in seen or is_whitelisted(ip):
            continue
        seen.add(ip)
        unique.append(ip)
    max_ips = max(1, int(settings.ip_guard_oss_policy_max_ips))
    signature = tuple(sorted(unique[:max_ips]))
    if signature == _last_oss_signature:
        return False
    if not settings.oss_enabled:
        _last_oss_signature = signature
        return False
    try:
        storage = get_oss_storage()
    except Exception as exc:  # noqa: BLE001 - OSS optional / not configured
        logger.warning("[ip-guard] oss storage unavailable: {}", str(exc)[:200])
        return False
    async with _oss_sync_lock:
        if signature == _last_oss_signature:
            return False
        try:
            existing = await storage.get_bucket_policy()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[ip-guard] get bucket policy failed: {}", str(exc)[:300])
            return False
        try:
            policy, action = build_oss_policy(
                existing,
                bucket=storage.bucket_name,
                banned_ips=unique,
                max_ips=max_ips,
            )
        except ValueError as exc:
            logger.warning("[ip-guard] build bucket policy failed: {}", str(exc)[:200])
            return False
        try:
            if action == "delete":
                await storage.delete_bucket_policy()
            elif action == "put" and policy:
                await storage.put_bucket_policy(policy)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[ip-guard] sync bucket policy failed: {}", str(exc)[:300])
            return False
        _last_oss_signature = signature
        if action != "noop":
            logger.info(
                "[ip-guard] oss bucket policy synced action={} count={}",
                action,
                len(signature),
            )
        return action != "noop"


async def sync_blocks(active_ips: list[str]) -> None:
    await sync_nginx_blocklist(active_ips)
    await sync_oss_policy(active_ips)


# ------------------------------------------------------------------ leader loops
_maintenance_task: asyncio.Task[None] | None = None
_maintenance_stopping = False


async def sweep_and_sync() -> None:
    now = utcnow()
    try:
        async with SessionLocal() as session:
            expired = await sweep_expired(session, now)
            if expired:
                await session.commit()
            active_ips = await list_active_ips(session, now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ip-guard] sweep failed: {}", str(exc)[:200])
        return
    if expired:
        invalidate_active_cache()
        logger.info("[ip-guard] expired bans released count={}", len(expired))
    await sync_blocks(active_ips)


async def _maintenance_loop() -> None:
    while not _maintenance_stopping and not runtime.is_draining():
        try:
            await sweep_and_sync()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[ip-guard] maintenance failed: {}", str(exc)[:200])
        await asyncio.sleep(max(0.2, float(settings.ip_guard_sync_interval_seconds)))


async def start_leader_loop() -> None:
    global _maintenance_stopping, _maintenance_task
    if not settings.ip_guard_enabled:
        return
    if _maintenance_task is None or _maintenance_task.done():
        _maintenance_stopping = False
        _maintenance_task = asyncio.create_task(
            _maintenance_loop(), name="ip-guard-maintenance"
        )
    tailer.start()


async def stop_leader_loop() -> None:
    global _maintenance_stopping, _maintenance_task
    _maintenance_stopping = True
    task, _maintenance_task = _maintenance_task, None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await tailer.stop()


def reset_state_for_tests() -> None:
    global _cache_loaded_at, _last_nginx_content, _last_oss_signature, _maintenance_stopping
    _active_cache.clear()
    _cache_loaded_at = 0.0
    _last_nginx_content = None
    _last_oss_signature = None
    _maintenance_stopping = False
    tailer.reset_for_tests()
