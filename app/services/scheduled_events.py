"""In-process fanout for committed scheduled-task events; the database is the replay log."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.models.scheduled_task import ScheduledTaskEvent

_subscribers: dict[str, set[asyncio.Queue[ScheduledTaskEvent]]] = defaultdict(set)


@asynccontextmanager
async def subscribe(end_user_id: str) -> AsyncIterator[asyncio.Queue[ScheduledTaskEvent]]:
    queue: asyncio.Queue[ScheduledTaskEvent] = asyncio.Queue(maxsize=256)
    subscribers = _subscribers[end_user_id]
    subscribers.add(queue)
    try:
        yield queue
    finally:
        subscribers.discard(queue)
        if not subscribers:
            _subscribers.pop(end_user_id, None)


def publish(event: ScheduledTaskEvent) -> None:
    for queue in tuple(_subscribers.get(event.end_user_id, ())):
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            # Slow clients recover from the durable `after` cursor on reconnect.
            try:
                queue.get_nowait()
                queue.put_nowait(event)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass
