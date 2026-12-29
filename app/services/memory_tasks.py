"""Background task registry for user-memory extraction.

Kept separate from ``chat_runs`` so the memory module never imports the chat
broker (avoids a circular import and unrelated run semantics).
"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

_tasks: set[asyncio.Task[Any]] = set()
_user_locks: dict[str, asyncio.Lock] = {}
_LOCK_CLEANUP_THRESHOLD = 10_000
_DRAIN_ROUNDS = 2
_DRAIN_TIMEOUT_SECONDS = 30


def user_lock(user_id: str) -> asyncio.Lock:
    if len(_user_locks) > _LOCK_CLEANUP_THRESHOLD:
        for key in [key for key, lock in _user_locks.items() if not lock.locked()]:
            _user_locks.pop(key, None)
    return _user_locks.setdefault(user_id, asyncio.Lock())


def spawn(coroutine: Any, *, name: str) -> asyncio.Task[Any] | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("memory task skipped: no running loop ({})", name)
        close = getattr(coroutine, "close", None)
        if callable(close):
            close()
        return None
    task = loop.create_task(coroutine, name=name)
    _tasks.add(task)

    def _done(finished: asyncio.Task[Any]) -> None:
        _tasks.discard(finished)
        if finished.cancelled():
            return
        error = finished.exception()
        if error is not None:
            logger.warning("memory task failed: {}", str(error)[:200])

    task.add_done_callback(_done)
    return task


def pending_count() -> int:
    return sum(1 for task in list(_tasks) if not task.done())


async def drain() -> None:
    """Wait up to 30s per round for in-flight tasks; cancel stragglers."""
    for _ in range(_DRAIN_ROUNDS):
        pending = [task for task in list(_tasks) if not task.done()]
        if not pending:
            break
        _done, still = await asyncio.wait(pending, timeout=_DRAIN_TIMEOUT_SECONDS)
        if still:
            for task in still:
                task.cancel()
            await asyncio.gather(*still, return_exceptions=True)
    remaining = list(_tasks)
    if remaining:
        await asyncio.gather(*remaining, return_exceptions=True)