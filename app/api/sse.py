"""SSE keep-alive helpers shared by the admin and open chat streams."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

HEARTBEAT_FRAME = ": keep-alive\n\n"


class _Heartbeat:
    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<heartbeat>"


HEARTBEAT = _Heartbeat()


async def with_heartbeat(
    source: AsyncIterator[Any], interval: float
) -> AsyncIterator[Any]:
    """Interleave heartbeat markers while ``source`` stays silent for ``interval`` seconds.

    Long pipeline stages can go minutes without emitting an event; idle mobile
    connections are often dropped by carriers or the OS in that window. A
    comment-only SSE frame keeps the connection warm without adding protocol
    events the client has to understand.
    """
    if interval <= 0:
        async for item in source:
            yield item
        return

    iterator = source.__aiter__()
    pending: asyncio.Task[Any] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(iterator.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                # Keep the in-flight read alive; cancelling it would close the generator.
                yield HEARTBEAT
                continue
            try:
                item = pending.result()
            except StopAsyncIteration:
                return
            finally:
                pending = None
            yield item
    finally:
        if pending is not None and not pending.done():
            pending.cancel()