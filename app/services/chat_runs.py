"""In-process chat run broker: durable, addressable conversation turns.

A turn is persisted (session, user message, run row) before execution returns, then
executed in a detached asyncio task so a dropped SSE client no longer aborts it.
Events are buffered in memory for live subscribers and persisted in batches for replay.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from loguru import logger
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.base import utcnow
from app.models.session import ChatRunEvent, ChatSession, PipelineRun
from app.services.chat import ChatResult, PreparedRun
from app.services.sessions import SessionRepository

TERMINAL_EVENTS = {"done", "error"}
TERMINAL_STATUSES = {"done", "error", "aborted"}
FLUSH_INTERVAL_SECONDS = 0.2
RING_SIZE = 2000
EVENT_RETENTION_DAYS = 7
_JOB_LOST_MESSAGE = "服务重启导致执行中断，请重试"


@dataclass(frozen=True)
class RunParams:
    agent_id: str
    message: str
    scenario_id: str = ""
    session_id: str = ""
    user_id: str = ""
    external_user_id: str = ""
    api_key_id: str = ""
    reasoning_level: str = ""
    attachments: tuple[dict[str, Any], ...] = ()
    enterprise_id: str = ""
    auto_enterprise_name: str = ""
    replace_user_message_id: int | None = None


@dataclass(frozen=True)
class RunOutcome:
    status: str
    result: ChatResult | None = None
    error: str = ""
    status_code: int = 500


@dataclass
class _Event:
    seq: int
    event: str
    data: dict[str, Any]


def _json_safe(data: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(data, ensure_ascii=False, default=str))


class RunBroker:
    def __init__(self, prepared: PreparedRun) -> None:
        self.prepared = prepared
        self.run_id = prepared.run_public_id
        self.run_pk = prepared.run_pk
        self.session_id = prepared.session_id
        self.seq = 0
        self.status = "running"
        self.status_code = 200
        self.error = ""
        self.result: ChatResult | None = None
        self.events: deque[_Event] = deque(maxlen=RING_SIZE)
        self.pending: list[_Event] = []
        self.wakeups: set[asyncio.Event] = set()
        self.finished = asyncio.Event()
        self._flush_stop = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self.task: asyncio.Task[Any] | None = None
        self.flush_task: asyncio.Task[Any] | None = None

    async def emit(self, event: str, data: dict[str, Any]) -> None:
        self.publish(event, data)

    def emit_sync(self, event: str, data: dict[str, Any]) -> None:
        self.publish(event, data)

    def publish(
        self, event: str, data: dict[str, Any], *, notify: bool = True
    ) -> _Event:
        self.seq += 1
        item = _Event(seq=self.seq, event=event, data=_json_safe(data))
        self.events.append(item)
        self.pending.append(item)
        if notify:
            self._notify()
        return item

    def _notify(self) -> None:
        for wakeup in list(self.wakeups):
            wakeup.set()

    async def flush_loop(self) -> None:
        while not self._flush_stop.is_set():
            try:
                await asyncio.wait_for(self._flush_stop.wait(), timeout=FLUSH_INTERVAL_SECONDS)
            except TimeoutError:
                pass
            await self.flush()

    async def flush(self) -> None:
        async with self._flush_lock:
            if not self.pending:
                return
            batch = self.pending
            self.pending = []
        try:
            async with SessionLocal() as session:
                session.add_all(
                    [
                        ChatRunEvent(
                            run_id=self.run_pk,
                            seq=item.seq,
                            event=item.event,
                            data=item.data,
                            created_at=utcnow(),
                        )
                        for item in batch
                    ]
                )
                await session.commit()
        except IntegrityError:
            # A retried batch may already be committed; sequence is unique per run.
            logger.warning("[chat-run] duplicate event batch dropped run={}", self.run_id)
        except Exception as exc:  # noqa: BLE001 - events must not break the run
            logger.warning(
                "[chat-run] persist events failed run={} err={}",
                self.run_id,
                str(exc)[:200],
            )
            async with self._flush_lock:
                self.pending = batch + self.pending

    async def finalize(
        self,
        *,
        status: str,
        event: str,
        data: dict[str, Any],
        result: ChatResult | None = None,
        status_code: int = 200,
    ) -> None:
        if self.finished.is_set():
            return
        self.status = status
        self.status_code = status_code
        self.result = result
        if status == "error":
            self.error = str(data.get("message") or "")
        await _mark_run_terminal(self.run_pk, status, self.error)
        # Persist the terminal event before subscribers can observe it, so a client
        # that sees ``done`` can rely on the full event stream being replayable.
        self.publish(event, {**data, "status": status}, notify=False)
        await self.flush()
        self._flush_stop.set()
        self._notify()
        self.finished.set()


_runs: dict[str, RunBroker] = {}
_session_locks: dict[str, asyncio.Lock] = {}
_tasks: set[asyncio.Task[Any]] = set()


def _spawn(coroutine: Any, name: str) -> asyncio.Task[Any]:
    task = asyncio.create_task(coroutine, name=name)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def start_run(service_cls: type, params: RunParams) -> PreparedRun:
    """Persist the turn, spawn its worker, and return immediately."""
    lock = None
    if params.session_id:
        lock = _session_locks.setdefault(params.session_id, asyncio.Lock())
        await lock.acquire()
    try:
        async with SessionLocal() as session:
            prepared = await service_cls(session).prepare(
                agent_id=params.agent_id,
                message=params.message,
                scenario_id=params.scenario_id,
                session_id=params.session_id,
                user_id=params.user_id,
                external_user_id=params.external_user_id,
                api_key_id=params.api_key_id,
                reasoning_level=params.reasoning_level,
                attachments=list(params.attachments),
                enterprise_id=params.enterprise_id,
                auto_enterprise_name=params.auto_enterprise_name,
                replace_user_message_id=params.replace_user_message_id,
            )
    finally:
        if lock is not None:
            lock.release()

    broker = RunBroker(prepared)
    _runs[prepared.run_public_id] = broker
    broker.publish(
        "run",
        {
            "run_id": prepared.run_public_id,
            "session_id": prepared.session_id,
            "user_id": prepared.user_id,
            "user_created": prepared.user_created,
            "status": "running",
        },
    )
    broker.task = _spawn(
        _run_worker(service_cls, broker), f"chat-run:{prepared.run_public_id}"
    )
    broker.task.add_done_callback(lambda _task: _runs.pop(prepared.run_public_id, None))
    broker.flush_task = _spawn(
        broker.flush_loop(), f"chat-run-flush:{prepared.run_public_id}"
    )
    return prepared


async def _run_worker(service_cls: type, broker: RunBroker) -> None:
    try:
        async with SessionLocal() as session:
            service = service_cls(session, emit=broker.emit, emit_sync=broker.emit_sync)
            result = await service.execute(broker.prepared)
        await broker.finalize(
            status="done",
            event="done",
            data=_done_payload(result),
            result=result,
        )
    except asyncio.CancelledError:
        await broker.finalize(
            status="aborted", event="done", data=_aborted_payload(broker)
        )
        raise
    except ServiceError as exc:
        await broker.finalize(
            status="error",
            event="error",
            data={"message": exc.message, "status": exc.status_code},
            status_code=exc.status_code,
        )
    except Exception as exc:  # noqa: BLE001 - surface a stable error to subscribers
        logger.exception("[chat-run] run {} failed", broker.run_id)
        await broker.finalize(
            status="error",
            event="error",
            data={"message": str(exc)[:300] or "internal error", "status": 500},
            status_code=500,
        )


def _done_payload(result: ChatResult) -> dict[str, Any]:
    return {
        "session_id": result.session_id,
        "user_id": result.user_id,
        "user_created": result.user_created,
        "message_ids": result.message_ids,
        "action": result.action,
        "duration_ms": result.duration_ms,
        "scenario_id": result.scenario_id,
        "pipeline": result.pipeline,
        "trace": result.trace,
        "request_id": result.request_id,
        "trace_id": result.trace_id,
        "usage": result.usage,
        "terminal": result.terminal,
    }


def _aborted_payload(broker: RunBroker) -> dict[str, Any]:
    return {
        "session_id": broker.session_id,
        "user_id": broker.prepared.user_id,
        "user_created": broker.prepared.user_created,
        "message_ids": [],
        "action": "",
        "duration_ms": 0,
        "scenario_id": broker.prepared.scenario_id,
        "pipeline": "",
        "trace": [],
        "request_id": broker.prepared.request_id,
        "trace_id": broker.prepared.trace_id,
        "usage": {},
    }


async def wait(run_id: str) -> RunOutcome:
    broker = _runs.get(run_id)
    if broker is None:
        return RunOutcome(status="unknown", error="run not found")
    await broker.finished.wait()
    return RunOutcome(
        status=broker.status,
        result=broker.result,
        error=broker.error,
        status_code=broker.status_code,
    )


async def cancel(run_id: str) -> dict[str, Any]:
    broker = _runs.get(run_id)
    if broker is not None and broker.task is not None and not broker.task.done():
        broker.task.cancel()
        await asyncio.gather(broker.task, return_exceptions=True)
        if not broker.finished.is_set():
            await broker.finalize(
                status="aborted", event="done", data=_aborted_payload(broker)
            )
        return await snapshot(run_id)

    async with SessionLocal() as session:
        repo = SessionRepository(session)
        run = await repo.get_run_by_public_id(run_id)
        if run is None:
            raise ServiceError("run not found", 404)
        if run.status == "running":
            run.status = "aborted"
            run.error = "本轮已取消"
            run.finished_at = utcnow()
            seq = await _max_seq(session, run.id) + 1
            session.add(
                ChatRunEvent(
                    run_id=run.id,
                    seq=seq,
                    event="done",
                    data={"run_id": run.public_id, "status": "aborted"},
                    created_at=utcnow(),
                )
            )
            await session.commit()
    return await snapshot(run_id)


async def snapshot(run_id: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        repo = SessionRepository(session)
        run = await repo.get_run_by_public_id(run_id)
        if run is None:
            raise ServiceError("run not found", 404)
        chat_session = await session.get(ChatSession, run.session_id)
        db_max = await _max_seq(session, run.id)
    broker = _runs.get(run_id)
    return {
        "run_id": run.public_id,
        "session_id": run.session_id,
        "agent_id": chat_session.agent_id if chat_session else "",
        "scenario_id": run.scenario_id or "",
        "status": run.status,
        "pipeline": run.pipeline,
        "action": run.action,
        "user_message_id": run.user_message_id,
        "message_id": run.message_id,
        "error": run.error,
        "terminal": run.terminal,
        "request_id": run.request_id,
        "trace_id": run.trace_id,
        "duration_ms": run.duration_ms,
        "last_seq": max(db_max, broker.seq if broker else 0),
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "created_at": run.created_at,
    }


async def subscribe(run_id: str, last_seq: int = 0) -> AsyncIterator[tuple[int, str, dict[str, Any]]]:
    """Replay persisted events after ``last_seq``, then follow the live broker.

    Subscribers pull by cursor from the broker ring (falling back to persisted rows
    when they lag further than the ring) instead of a bounded per-subscriber queue,
    so a slow or stalled client catches up on resume and is never evicted.
    """
    async with SessionLocal() as session:
        repo = SessionRepository(session)
        run = await repo.get_run_by_public_id(run_id)
        if run is None:
            raise ServiceError("run not found", 404)
        run_pk = run.id
        status = run.status

    broker = _runs.get(run_id)
    wakeup: asyncio.Event | None = None
    if broker is not None:
        wakeup = asyncio.Event()
        broker.wakeups.add(wakeup)

    seen = last_seq
    saw_terminal = False
    try:
        for seq, event, data in await _replay_events(run_pk, seen, broker):
            if seq <= seen:
                continue
            seen = seq
            saw_terminal = saw_terminal or event in TERMINAL_EVENTS
            yield seq, event, data

        while not saw_terminal:
            if broker is not None:
                if wakeup is not None:
                    wakeup.clear()
                batch = await _live_events_after(run_pk, seen, broker)
                if not batch:
                    if broker.finished.is_set():
                        status = await _run_status(run_pk)
                        break
                    await _wait_wake(wakeup)
                    continue
            else:
                if status in TERMINAL_STATUSES:
                    break
                await asyncio.sleep(0.5)
                batch = [item async for item in _read_events(run_pk, seen)]
                if not batch:
                    status = await _run_status(run_pk)
                    continue
            for seq, event, data in batch:
                if seq <= seen:
                    continue
                seen = seq
                saw_terminal = saw_terminal or event in TERMINAL_EVENTS
                yield seq, event, data

        if not saw_terminal and status in TERMINAL_STATUSES:
            seen += 1
            yield seen, _terminal_event(status), await _terminal_payload(run_id)
    finally:
        if broker is not None and wakeup is not None:
            broker.wakeups.discard(wakeup)


async def _wait_wake(wakeup: asyncio.Event | None) -> None:
    if wakeup is None:
        await asyncio.sleep(0.5)
        return
    try:
        await asyncio.wait_for(wakeup.wait(), timeout=0.5)
    except TimeoutError:
        pass


async def _live_events_after(
    run_pk: int, after_seq: int, broker: RunBroker
) -> list[tuple[int, str, dict[str, Any]]]:
    ring = broker.events
    if ring and ring[0].seq > after_seq + 1:
        return await _replay_events(run_pk, after_seq, broker)
    return [(item.seq, item.event, item.data) for item in _ring_after(ring, after_seq)]


def _ring_after(ring: deque[_Event], after_seq: int) -> list[_Event]:
    result: list[_Event] = []
    for item in reversed(ring):
        if item.seq <= after_seq:
            break
        result.append(item)
    result.reverse()
    return result


def _terminal_event(status: str) -> str:
    return "error" if status == "error" else "done"


async def _terminal_payload(run_id: str) -> dict[str, Any]:
    snap = await snapshot(run_id)
    return {
        "run_id": snap["run_id"],
        "session_id": snap["session_id"],
        "status": snap["status"],
        "message": snap["error"],
        "action": snap["action"],
        "duration_ms": snap["duration_ms"],
        "request_id": snap["request_id"],
        "trace_id": snap["trace_id"],
        "terminal": snap.get("terminal"),
    }


async def _mark_run_terminal(run_pk: int, status: str, error: str) -> None:
    try:
        async with SessionLocal() as session:
            run = await SessionRepository(session).get_run(run_pk)
            if run is None or run.status != "running":
                return
            run.status = status
            run.error = (error or "")[:500]
            run.finished_at = utcnow()
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - terminal state is best effort
        logger.warning(
            "[chat-run] mark run {} {} failed: {}", run_pk, status, str(exc)[:200]
        )


async def _replay_events(
    run_pk: int, after_seq: int, broker: RunBroker | None
) -> list[tuple[int, str, dict[str, Any]]]:
    """Merge persisted rows with the in-memory ring so unflushed events are not lost."""
    merged: dict[int, tuple[str, dict[str, Any]]] = {}
    async for seq, event, data in _read_events(run_pk, after_seq):
        merged[seq] = (event, data)
    if broker is not None:
        for item in [*broker.events, *list(broker.pending)]:
            if item.seq > after_seq:
                merged[item.seq] = (item.event, item.data)
    return [(seq, merged[seq][0], merged[seq][1]) for seq in sorted(merged)]


async def _read_events(
    run_pk: int, after_seq: int
) -> AsyncIterator[tuple[int, str, dict[str, Any]]]:
    while True:
        async with SessionLocal() as session:
            rows = (
                await session.execute(
                    select(ChatRunEvent)
                    .where(ChatRunEvent.run_id == run_pk, ChatRunEvent.seq > after_seq)
                    .order_by(ChatRunEvent.seq.asc())
                    .limit(200)
                )
            ).scalars().all()
        if not rows:
            return
        for row in rows:
            after_seq = row.seq
            yield row.seq, row.event, dict(row.data or {})
        if len(rows) < 200:
            return


async def _max_seq(session: Any, run_pk: int) -> int:
    value = (
        await session.execute(
            select(func.max(ChatRunEvent.seq)).where(ChatRunEvent.run_id == run_pk)
        )
    ).scalar()
    return int(value or 0)


async def _run_status(run_pk: int) -> str:
    async with SessionLocal() as session:
        run = await SessionRepository(session).get_run(run_pk)
        return run.status if run is not None else "error"


async def recover_interrupted_runs() -> int:
    """Abort runs that were still marked running when the process stopped.

    Runs owned by this process are skipped so a newly promoted slot never
    aborts the turns it is currently executing.
    """
    active = set(_runs.keys())
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(PipelineRun).where(PipelineRun.status == "running")
            )
        ).scalars().all()
        runs = [run for run in rows if run.public_id not in active]
        for run in runs:
            run.status = "aborted"
            run.error = _JOB_LOST_MESSAGE
            run.finished_at = utcnow()
            session.add(
                ChatRunEvent(
                    run_id=run.id,
                    seq=await _max_seq(session, run.id) + 1,
                    event="done",
                    data={
                        "run_id": run.public_id,
                        "status": "aborted",
                        "message": _JOB_LOST_MESSAGE,
                    },
                    created_at=utcnow(),
                )
            )
        if runs:
            await session.commit()
    return len(runs)


async def purge_old_run_events(days: int = EVENT_RETENTION_DAYS) -> int:
    cutoff = utcnow() - timedelta(days=days)
    async with SessionLocal() as session:
        result = await session.execute(
            delete(ChatRunEvent).where(ChatRunEvent.created_at < cutoff)
        )
        await session.commit()
        return int(result.rowcount or 0)


def active_count() -> int:
    """Number of brokers whose worker task has not finished yet."""
    return sum(
        1
        for broker in list(_runs.values())
        if broker.task is not None and not broker.task.done()
    )


async def drain() -> None:
    """Cancel in-flight runs and wait for every broker task (test teardown / shutdown)."""
    for broker in list(_runs.values()):
        if broker.task is not None and not broker.task.done():
            broker.task.cancel()
        broker._flush_stop.set()
    for _ in range(20):
        if not _tasks:
            break
        await asyncio.gather(*list(_tasks), return_exceptions=True)
        await asyncio.sleep(0)
    _runs.clear()