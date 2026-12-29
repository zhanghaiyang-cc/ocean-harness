from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import timedelta

from loguru import logger
from sqlalchemy import delete, text

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.request_context import ReqCtx
from app.models.api_request_log import ApiRequestLog
from app.models.base import utcnow
from app.models.device import DeviceChallenge, DeviceEnrollSession, DeviceNonce

_queue: asyncio.Queue[dict] | None = None
_writer: asyncio.Task | None = None
_BATCH_SIZE = 50
_BATCH_WAIT_SECONDS = 0.5


def _build_record(ctx: ReqCtx) -> dict:
    finished = utcnow()
    duration_ms = max(0, int((time.monotonic() - ctx.started_at) * 1000))
    terminal = ctx.terminal
    auth_method = ctx.auth_method
    if not terminal and ctx.path.startswith("/account/"):
        terminal = "account"
    if not auth_method:
        auth_method = "anonymous"
    return {
        "request_id": ctx.request_id[:64],
        "created_at": finished,
        "finished_at": finished,
        "ip": (ctx.ip or "")[:64],
        "user_agent": (ctx.user_agent or "")[:256],
        "device_id": (ctx.device_id or "")[:36],
        "account_user_id": (ctx.account_user_id or "")[:36],
        "api_key_id": (ctx.api_key_id or "")[:36],
        "api_key_prefix": (ctx.api_key_prefix or "")[:24],
        "auth_method": auth_method[:16],
        "is_api_key": bool(ctx.is_api_key),
        "terminal": terminal[:16],
        "method": (ctx.method or "")[:10],
        "route": (ctx.route or "")[:200],
        "path": (ctx.path or "")[:300],
        "status_code": int(ctx.status_code or 0),
        "duration_ms": duration_ms,
        "stream": bool(ctx.stream),
        "signed": bool(ctx.signed),
        "auth_error": (ctx.auth_error or "")[:64],
        "model_name": (ctx.model_name or "")[:128],
        "provider_key": (ctx.provider_key or "")[:64],
        "input_tokens": int(ctx.input_tokens or 0),
        "output_tokens": int(ctx.output_tokens or 0),
        "total_tokens": int(ctx.total_tokens or 0),
        "usage_filled": bool(ctx.total_tokens or ctx.input_tokens or ctx.output_tokens),
    }


def enqueue(ctx: ReqCtx) -> None:
    global _queue
    if not settings.api_request_log_enabled:
        return
    if _queue is None:
        _queue = asyncio.Queue(maxsize=max(1, int(settings.api_request_log_queue_max)))
    record = _build_record(dataclasses.replace(ctx))
    try:
        _queue.put_nowait(record)
    except asyncio.QueueFull:
        logger.warning("[reqlog] queue full, dropping request_id={}", record["request_id"])


async def _flush_batch(rows: list[dict]) -> None:
    if not rows:
        return
    try:
        async with SessionLocal() as session:
            session.add_all([ApiRequestLog(**row) for row in rows])
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - audit logging is best effort
        logger.warning("[reqlog] batch write failed rows={} err={}", len(rows), str(exc)[:160])


async def _writer_loop() -> None:
    global _queue
    while True:
        queue = _queue
        if queue is None:
            await asyncio.sleep(0.2)
            continue
        first = await queue.get()
        rows = [first]
        deadline = time.monotonic() + _BATCH_WAIT_SECONDS
        while len(rows) < _BATCH_SIZE:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                rows.append(queue.get_nowait())
            except asyncio.QueueEmpty:
                await asyncio.sleep(min(0.05, remaining))
        try:
            await _flush_batch(rows)
        finally:
            for _ in rows:
                try:
                    queue.task_done()
                except ValueError:
                    pass


async def start_writer() -> None:
    global _writer, _queue
    if not settings.api_request_log_enabled:
        return
    if _queue is None:
        _queue = asyncio.Queue(maxsize=max(1, int(settings.api_request_log_queue_max)))
    if _writer is None or _writer.done():
        _writer = asyncio.create_task(_writer_loop())


async def stop_writer() -> None:
    global _writer
    task = _writer
    _writer = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    # Drain what is left in the queue synchronously.
    queue = _queue
    if queue is not None:
        rows: list[dict] = []
        while not queue.empty():
            try:
                rows.append(queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if rows:
            await _flush_batch(rows)


async def purge_old() -> dict[str, int]:
    counts = {"request_log": 0, "nonce": 0, "challenge": 0, "enroll": 0}
    now = utcnow()
    try:
        async with SessionLocal() as session:
            if settings.api_request_log_enabled:
                cutoff = now - timedelta(days=int(settings.api_request_log_retention_days))
                result = await session.execute(
                    delete(ApiRequestLog).where(ApiRequestLog.created_at < cutoff)
                )
                counts["request_log"] = int(result.rowcount or 0)
            nonce_cutoff = now - timedelta(
                seconds=max(600, int(settings.device_signature_window_seconds) + 600)
            )
            result = await session.execute(
                delete(DeviceNonce).where(DeviceNonce.created_at < nonce_cutoff)
            )
            counts["nonce"] = int(result.rowcount or 0)
            result = await session.execute(
                delete(DeviceChallenge).where(
                    (DeviceChallenge.expires_at < now - timedelta(hours=1))
                    | (DeviceChallenge.consumed_at < now - timedelta(hours=1))
                )
            )
            counts["challenge"] = int(result.rowcount or 0)
            result = await session.execute(
                delete(DeviceEnrollSession).where(
                    (DeviceEnrollSession.expires_at < now - timedelta(hours=1))
                    | (DeviceEnrollSession.consumed_at < now - timedelta(hours=1))
                )
            )
            counts["enroll"] = int(result.rowcount or 0)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - purge must never crash the loop
        logger.warning("[reqlog] purge failed err={}", str(exc)[:160])
    return counts


async def queue_size() -> int:
    return _queue.qsize() if _queue is not None else 0


def reset_for_tests() -> None:
    global _queue, _writer
    _queue = None
    _writer = None


async def flush_pending() -> int:
    """Synchronously drain the queue; used by tests and graceful shutdown."""
    queue = _queue
    if queue is None:
        return 0
    rows: list[dict] = []
    while not queue.empty():
        try:
            rows.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            break
    if rows:
        await _flush_batch(rows)
    return len(rows)


def record_websocket(
    *,
    path: str,
    terminal: str,
    auth_method: str,
    ip: str = "",
    user_agent: str = "",
    device_id: str = "",
    account_user_id: str = "",
    api_key_id: str = "",
    api_key_prefix: str = "",
    is_api_key: bool = False,
    signed: bool = False,
    status_code: int = 101,
) -> None:
    """Record a WebSocket connection handshake (one row per accepted socket)."""
    global _queue
    if not settings.api_request_log_enabled:
        return
    if _queue is None:
        _queue = asyncio.Queue(maxsize=max(1, int(settings.api_request_log_queue_max)))
    now = utcnow()
    record = {
        "request_id": "",
        "created_at": now,
        "finished_at": now,
        "ip": (ip or "")[:64],
        "user_agent": (user_agent or "")[:256],
        "device_id": (device_id or "")[:36],
        "account_user_id": (account_user_id or "")[:36],
        "api_key_id": (api_key_id or "")[:36],
        "api_key_prefix": (api_key_prefix or "")[:24],
        "auth_method": (auth_method or "anonymous")[:16],
        "is_api_key": bool(is_api_key),
        "terminal": (terminal or "")[:16],
        "method": "WS",
        "route": "",
        "path": (path or "")[:300],
        "status_code": int(status_code),
        "duration_ms": 0,
        "stream": True,
        "signed": bool(signed),
        "auth_error": "",
        "model_name": "",
        "provider_key": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "usage_filled": False,
    }
    try:
        _queue.put_nowait(record)
    except asyncio.QueueFull:
        logger.warning("[reqlog] queue full, dropping websocket event")
