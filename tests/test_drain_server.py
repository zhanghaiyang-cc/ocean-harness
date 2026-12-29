from __future__ import annotations

import asyncio
import signal

import uvicorn

from app.drain_server import DrainServer
from app.services import runtime


async def _noop_app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return


def test_drain_server_waits_for_inflight_until_idle() -> None:
    runtime.reset_for_tests()
    signals: list[int] = []
    config = uvicorn.Config(_noop_app, host="127.0.0.1", port=0, log_level="critical")
    server = DrainServer(
        config,
        is_idle=runtime.is_idle,
        inflight=runtime.inflight_counts,
        graceful_seconds=5.0,
        on_signal=lambda: (runtime.request_drain(), signals.append(1)),
    )
    runtime.request_enter()
    server.handle_exit(signal.SIGTERM, None)
    assert runtime.is_draining()
    assert signals == [1]
    assert not server.should_exit

    async def tick(counter: int) -> None:
        await server.on_tick(counter)

    # Still busy: tick must not ask uvicorn to exit yet.
    asyncio.run(tick(1))
    assert not server.should_exit
    runtime.request_exit()
    asyncio.run(tick(2))
    assert server.should_exit
    runtime.reset_for_tests()


def test_second_signal_forces_exit() -> None:
    runtime.reset_for_tests()
    config = uvicorn.Config(_noop_app, host="127.0.0.1", port=0, log_level="critical")
    server = DrainServer(
        config,
        is_idle=runtime.is_idle,
        inflight=runtime.inflight_counts,
        graceful_seconds=5.0,
    )
    runtime.request_enter()
    server.handle_exit(signal.SIGTERM, None)
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit
    assert server.force_exit
    runtime.reset_for_tests()
