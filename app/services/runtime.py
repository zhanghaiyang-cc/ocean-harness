"""Process runtime state: graceful drain flag and advisory-lock leader election.

Blue-green deploys run the new slot next to the old one. Only the slot holding
the MySQL advisory lock is allowed to run startup recovery and leader-only
background loops (scheduled tasks, audit purge, balance polling), so the new
slot can boot without touching in-flight rows owned by the old slot. When the
old slot exits it releases the lock and the new slot takes over, running
recovery at that point.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import settings

_draining = False
_drain_started_at: float | None = None
_active_requests = 0
_active_websockets = 0
_idle_probes: dict[str, Callable[[], int]] = {}


def request_enter() -> None:
    global _active_requests
    _active_requests += 1


def request_exit() -> None:
    global _active_requests
    _active_requests = max(0, _active_requests - 1)


def websocket_enter() -> None:
    global _active_websockets
    _active_websockets += 1


def websocket_exit() -> None:
    global _active_websockets
    _active_websockets = max(0, _active_websockets - 1)


def register_idle_probe(name: str, probe: Callable[[], int]) -> None:
    _idle_probes[name] = probe


def reset_idle_probes() -> None:
    _idle_probes.clear()


def inflight_counts() -> dict[str, int]:
    counts: dict[str, int] = {
        "requests": _active_requests,
        "websockets": _active_websockets,
    }
    for name, probe in list(_idle_probes.items()):
        try:
            counts[name] = int(probe())
        except Exception:  # noqa: BLE001 - probe failure must not block drain
            counts[name] = 1
    return counts


def is_idle() -> bool:
    # WebSocket connections are closed by uvicorn during shutdown; waiting on
    # them would block the drain for permanent sockets like workstation collab.
    if _active_requests > 0:
        return False
    for probe in list(_idle_probes.values()):
        try:
            if int(probe()) > 0:
                return False
        except Exception:  # noqa: BLE001 - unknown state must not count as idle
            return False
    return True


class InflightMiddleware:
    """ASGI middleware tracking in-flight HTTP/WebSocket connections for drain."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        kind = scope.get("type")
        if kind == "http":
            request_enter()
            try:
                await self.app(scope, receive, send)
            finally:
                request_exit()
            return
        if kind == "websocket":
            websocket_enter()
            try:
                await self.app(scope, receive, send)
            finally:
                websocket_exit()
            return
        await self.app(scope, receive, send)


def request_drain() -> None:
    """Mark the process as draining; long-lived SSE loops poll ``is_draining``."""
    global _draining, _drain_started_at
    if _draining:
        return
    _draining = True
    _drain_started_at = time.monotonic()
    logger.info("[runtime] drain requested")


def is_draining() -> bool:
    return _draining


def reset_for_tests() -> None:
    global _draining, _drain_started_at, _active_requests, _active_websockets
    _draining = False
    _drain_started_at = None
    _active_requests = 0
    _active_websockets = 0
    _idle_probes.clear()


PromoteHook = Callable[[], Awaitable[None]]


class Leader:
    """MySQL GET_LOCK based leader election with takeover and retries.

    Uses a dedicated engine/connection: the lock lives for the connection's
    lifetime and must never be recycled into the application pool.
    """

    def __init__(self) -> None:
        self._engine: AsyncEngine | None = None
        self._conn = None
        self._leader = False
        self._task: asyncio.Task[None] | None = None
        self._on_promote: PromoteHook | None = None
        self._on_demote: PromoteHook | None = None

    @property
    def is_leader(self) -> bool:
        return self._leader

    async def start(self, *, on_promote: PromoteHook, on_demote: PromoteHook) -> None:
        self._on_promote = on_promote
        self._on_demote = on_demote
        if self._engine is None:
            self._engine = create_async_engine(settings.database_url)
        if self._engine.dialect.name != "mysql":
            await self._promote()
            return
        if await self._try_acquire():
            await self._promote()
        self._task = asyncio.create_task(self._watch(), name="leader-watch")

    async def _try_acquire(self) -> bool:
        if self._conn is not None:
            return self._leader
        engine = self._engine
        if engine is None:
            return False
        try:
            conn = await engine.connect()
        except Exception as exc:  # noqa: BLE001 - DB may still be warming up
            logger.warning("[leader] connect failed: {}", str(exc)[:200])
            return False
        try:
            got = await conn.scalar(
                text("SELECT GET_LOCK(:name, 0)"), {"name": settings.leader_lock_name}
            )
        except Exception as exc:  # noqa: BLE001 - retry on next tick
            logger.warning("[leader] GET_LOCK failed: {}", str(exc)[:200])
            with suppress(Exception):
                await conn.close()
            return False
        if int(got or 0) == 1:
            self._conn = conn
            self._leader = True
            logger.info("[leader] acquired lock={}", settings.leader_lock_name)
            return True
        with suppress(Exception):
            await conn.close()
        return False

    async def _verify(self) -> bool:
        conn = self._conn
        if conn is None:
            return False
        try:
            used = await conn.scalar(
                text("SELECT IS_USED_LOCK(:name) = CONNECTION_ID()"),
                {"name": settings.leader_lock_name},
            )
        except Exception as exc:  # noqa: BLE001 - connection died
            logger.warning("[leader] lock verify failed: {}", str(exc)[:200])
            return False
        return bool(used)

    async def _drop_connection(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            with suppress(Exception):
                await conn.close()
        engine, self._engine = self._engine, None
        if engine is not None:
            with suppress(Exception):
                await engine.dispose()

    async def _promote(self) -> None:
        self._leader = True
        logger.info("[leader] promoted")
        if self._on_promote is not None:
            try:
                await self._on_promote()
            except Exception:  # noqa: BLE001 - keep watcher alive
                logger.exception("[leader] promote hook failed")

    async def _demote(self) -> None:
        if not self._leader:
            return
        self._leader = False
        await self._drop_connection()
        logger.warning("[leader] demoted (advisory lock lost)")
        if self._on_demote is not None:
            try:
                await self._on_demote()
            except Exception:  # noqa: BLE001
                logger.exception("[leader] demote hook failed")

    async def _watch(self) -> None:
        while True:
            try:
                await asyncio.sleep(max(0.2, settings.leader_poll_seconds))
                if self._leader:
                    if is_draining():
                        continue
                    if not await self._verify():
                        await self._demote()
                elif not is_draining():
                    if self._engine is None:
                        self._engine = create_async_engine(settings.database_url)
                    if await self._try_acquire():
                        await self._promote()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - watcher must survive
                logger.warning("[leader] watch tick failed: {}", str(exc)[:200])

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._leader = False
        await self._drop_connection()


leader = Leader()
