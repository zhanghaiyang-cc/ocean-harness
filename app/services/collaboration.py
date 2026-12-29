"""Workstation collaboration hub: device connections, command lifecycle, events.

Single-worker assumption: the connection registry and event subscribers live in
process memory, mirroring chat_runs / message_outbox. Durable rows (commands,
events) let slow or reconnecting clients recover via ``after`` cursors.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from fastapi import WebSocket
from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.collaboration import (
    CollabArtifact,
    CollabCommand,
    CollabDevice,
    CollabEvent,
    CollabPresence,
)

COMMAND_KINDS = (
    "list_state",
    "session_history",
    "create_session",
    "send_message",
    "delete_session",
    "rename_session",
    "pin_session",
    "archive_session",
    "mark_read",
    "list_models",
    "artifact_request",
)
# Which device switch gates each command kind (read-only commands are always allowed).
COMMAND_SWITCH = {
    "create_session": "allow_create_session",
    "send_message": "allow_send_task",
    "delete_session": "allow_delete_session",
    "rename_session": "allow_delete_session",
    "pin_session": "allow_delete_session",
    "archive_session": "allow_delete_session",
    "mark_read": "allow_delete_session",
}


def is_online(last_heartbeat_at) -> bool:
    if last_heartbeat_at is None:
        return False
    return utcnow() - last_heartbeat_at <= timedelta(
        seconds=settings.collab_online_window_seconds
    )


class CollabHub:
    """In-process registry of live workstation sockets + per-device waiters."""

    def __init__(self) -> None:
        self._sockets: dict[tuple[str, str], WebSocket] = {}
        self._waiters: dict[int, asyncio.Event] = {}
        self._results: dict[int, dict[str, Any]] = {}

    def register(self, user_id: str, device_id: str, websocket: WebSocket) -> None:
        key = (user_id, device_id)
        previous = self._sockets.get(key)
        self._sockets[key] = websocket
        if previous is not None and previous is not websocket:
            asyncio.create_task(self._close(previous))

    @staticmethod
    async def _close(websocket: WebSocket) -> None:
        try:
            await websocket.close(code=4001)
        except Exception:  # noqa: BLE001 - best effort replace of stale socket
            pass

    def unregister(self, user_id: str, device_id: str, websocket: WebSocket) -> None:
        key = (user_id, device_id)
        if self._sockets.get(key) is websocket:
            self._sockets.pop(key, None)

    def connected(self, user_id: str, device_id: str) -> bool:
        return (user_id, device_id) in self._sockets

    async def push_command(self, user_id: str, device_id: str, frame: dict) -> bool:
        websocket = self._sockets.get((user_id, device_id))
        if websocket is None:
            return False
        try:
            await websocket.send_json(frame)
            return True
        except Exception as exc:  # noqa: BLE001 - socket died; command stays pending
            logger.warning("[collab] push failed device={} err={}", device_id, str(exc)[:200])
            self._sockets.pop((user_id, device_id), None)
            return False

    def waiter(self, command_id: int) -> asyncio.Event:
        event = self._waiters.get(command_id)
        if event is None:
            event = asyncio.Event()
            self._waiters[command_id] = event
        return event

    def resolve(self, command_id: int, result: dict[str, Any]) -> None:
        self._results[command_id] = result
        event = self._waiters.pop(command_id, None)
        if event is not None:
            event.set()

    def take_result(self, command_id: int) -> dict[str, Any] | None:
        return self._results.pop(command_id, None)


hub = CollabHub()

_event_subscribers: dict[tuple[str, str], set[asyncio.Queue[CollabEvent]]] = defaultdict(set)


@asynccontextmanager
async def subscribe_events(
    user_id: str, device_id: str
) -> AsyncIterator[asyncio.Queue[CollabEvent]]:
    queue: asyncio.Queue[CollabEvent] = asyncio.Queue(maxsize=256)
    subscribers = _event_subscribers[(user_id, device_id)]
    subscribers.add(queue)
    try:
        yield queue
    finally:
        subscribers.discard(queue)
        if not subscribers:
            _event_subscribers.pop((user_id, device_id), None)


def publish_event(row: CollabEvent) -> None:
    for queue in tuple(_event_subscribers.get((row.user_id, row.device_id), ())):
        try:
            queue.put_nowait(row)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
                queue.put_nowait(row)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass


async def append_event(
    session: AsyncSession,
    *,
    api_key_id: str,
    user_id: str,
    device_id: str,
    kind: str,
    payload: dict,
    task_id: str = "",
) -> CollabEvent:
    row = CollabEvent(
        api_key_id=api_key_id,
        user_id=user_id,
        device_id=device_id,
        task_id=task_id,
        kind=kind,
        payload=payload,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    publish_event(row)
    return row


async def upsert_presence(
    session: AsyncSession,
    *,
    api_key_id: str,
    user_id: str,
    kind: str,
    device_id: str = "",
    name: str = "",
) -> None:
    row = (
        await session.execute(
            select(CollabPresence).where(
                CollabPresence.user_id == user_id,
                CollabPresence.kind == kind,
                CollabPresence.device_id == device_id,
            )
        )
    ).scalar_one_or_none()
    now = utcnow()
    if row is None:
        session.add(
            CollabPresence(
                api_key_id=api_key_id,
                user_id=user_id,
                kind=kind,
                device_id=device_id,
                name=name,
                last_heartbeat_at=now,
            )
        )
    else:
        row.last_heartbeat_at = now
        row.api_key_id = api_key_id
        if name:
            row.name = name
    await session.flush()


async def get_device(
    session: AsyncSession, *, api_key_id: str, user_id: str, device_id: str
) -> CollabDevice:
    row = (
        await session.execute(
            select(CollabDevice).where(
                CollabDevice.api_key_id == api_key_id,
                CollabDevice.user_id == user_id,
                CollabDevice.device_id == device_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise ServiceError("工作站设备不存在", 404)
    return row


def device_public(row: CollabDevice) -> dict[str, Any]:
    return {
        "deviceId": row.device_id,
        "name": row.name,
        "online": is_online(row.last_heartbeat_at),
        "collaboration": {
            "enabled": row.collab_enabled,
            "allowCreateSession": row.allow_create_session,
            "allowDeleteSession": row.allow_delete_session,
            "allowSendTask": row.allow_send_task,
        },
        "lastHeartbeatAt": row.last_heartbeat_at.isoformat() + "Z"
        if row.last_heartbeat_at
        else None,
    }


def command_public(row: CollabCommand) -> dict[str, Any]:
    return {
        "commandId": row.id,
        "kind": row.kind,
        "status": row.status,
        "result": row.result,
        "error": row.error,
    }


async def create_command(
    session: AsyncSession,
    *,
    api_key_id: str,
    user_id: str,
    device: CollabDevice,
    kind: str,
    payload: dict,
) -> CollabCommand:
    if kind not in COMMAND_KINDS:
        raise ServiceError("未知指令类型", 400)
    if not device.collab_enabled:
        raise ServiceError("工作站未开启协作", 403)
    switch = COMMAND_SWITCH.get(kind)
    if switch and not getattr(device, switch):
        raise ServiceError("工作站未允许该操作", 403)
    if not is_online(device.last_heartbeat_at) and not hub.connected(user_id, device.device_id):
        raise ServiceError("工作站离线", 409)
    row = CollabCommand(
        api_key_id=api_key_id,
        user_id=user_id,
        device_id=device.device_id,
        kind=kind,
        payload=payload,
        status="pending",
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return row


async def dispatch_command(session: AsyncSession, row: CollabCommand) -> bool:
    pushed = await hub.push_command(
        row.user_id,
        row.device_id,
        {"type": "command", "commandId": row.id, "kind": row.kind, "payload": row.payload or {}},
    )
    if pushed:
        row.status = "dispatched"
        await session.flush()
    return pushed


async def wait_command_result(command_id: int) -> dict[str, Any] | None:
    event = hub.waiter(command_id)
    try:
        await asyncio.wait_for(event.wait(), timeout=settings.collab_command_wait_seconds)
    except TimeoutError:
        hub.waiter(command_id)  # keep waiter registered for late resolution
        return None
    return hub.take_result(command_id)


async def finish_command(
    session: AsyncSession,
    *,
    user_id: str,
    device_id: str,
    command_id: int,
    ok: bool,
    result: dict | None,
    error: str,
) -> CollabCommand:
    row = (
        await session.execute(
            select(CollabCommand).where(
                CollabCommand.id == command_id,
                CollabCommand.user_id == user_id,
                CollabCommand.device_id == device_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise ServiceError("指令不存在", 404)
    if row.status in ("done", "failed", "expired"):
        return row
    row.status = "done" if ok else "failed"
    row.result = result
    row.error = (error or "")[:2000]
    row.finished_at = utcnow()
    await session.flush()
    await append_event(
        session,
        api_key_id=row.api_key_id,
        user_id=user_id,
        device_id=device_id,
        kind="command_result",
        payload=command_public(row),
    )
    hub.resolve(command_id, command_public(row))
    return row


async def pending_commands(
    session: AsyncSession, *, user_id: str, device_id: str, after: int = 0
) -> list[CollabCommand]:
    rows = (
        await session.execute(
            select(CollabCommand)
            .where(
                CollabCommand.user_id == user_id,
                CollabCommand.device_id == device_id,
                CollabCommand.status.in_(("pending", "dispatched")),
                CollabCommand.id > max(0, after),
            )
            .order_by(CollabCommand.id.asc())
            .limit(100)
        )
    ).scalars().all()
    return list(rows)


async def expire_stale_commands() -> int:
    cutoff = utcnow() - timedelta(seconds=settings.collab_command_ttl_seconds)
    async with SessionLocal() as session:
        result = await session.execute(
            update(CollabCommand)
            .where(
                CollabCommand.status.in_(("pending", "dispatched")),
                CollabCommand.created_at < cutoff,
            )
            .values(status="expired", finished_at=utcnow(), error="指令超时未执行")
        )
        await session.commit()
        return int(result.rowcount or 0)


async def get_artifact(
    session: AsyncSession,
    *,
    api_key_id: str,
    user_id: str,
    device_id: str,
    task_id: str,
    path: str,
    kind: str,
) -> CollabArtifact | None:
    return (
        await session.execute(
            select(CollabArtifact).where(
                CollabArtifact.api_key_id == api_key_id,
                CollabArtifact.user_id == user_id,
                CollabArtifact.device_id == device_id,
                CollabArtifact.task_id == task_id,
                CollabArtifact.path == path,
                CollabArtifact.kind == kind,
            )
        )
    ).scalar_one_or_none()


async def upsert_artifact(
    session: AsyncSession,
    *,
    api_key_id: str,
    user_id: str,
    device_id: str,
    task_id: str,
    path: str,
    kind: str,
    status: str,
    name: str = "",
    mime: str = "",
    size: int = 0,
    oss_key: str = "",
    error: str = "",
) -> CollabArtifact:
    row = await get_artifact(
        session,
        api_key_id=api_key_id,
        user_id=user_id,
        device_id=device_id,
        task_id=task_id,
        path=path,
        kind=kind,
    )
    if row is None:
        row = CollabArtifact(
            api_key_id=api_key_id,
            user_id=user_id,
            device_id=device_id,
            task_id=task_id,
            path=path,
            path_hash=hashlib.sha256(path.encode("utf-8")).hexdigest(),
            kind=kind,
        )
        session.add(row)
    row.status = status
    row.error = (error or "")[:2000]
    if name:
        row.name = name[:256]
    if mime:
        row.mime = mime[:128]
    if size:
        row.size = size
    if oss_key:
        row.oss_key = oss_key[:512]
    await session.flush()
    await session.refresh(row)
    return row


def artifact_public(row: CollabArtifact) -> dict[str, Any]:
    return {
        "taskId": row.task_id,
        "path": row.path,
        "name": row.name,
        "mime": row.mime,
        "size": row.size,
        "kind": row.kind,
        "status": row.status,
        "error": row.error,
        "ossKey": row.oss_key,
    }