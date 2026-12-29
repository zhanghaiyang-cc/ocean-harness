from __future__ import annotations

import asyncio

from app.services import runtime


def test_inflight_and_idle_lifecycle() -> None:
    runtime.reset_for_tests()
    assert runtime.is_idle()
    runtime.request_enter()
    assert not runtime.is_idle()
    runtime.request_exit()
    assert runtime.is_idle()

    # WebSockets are closed by uvicorn itself; they must not block drain.
    runtime.websocket_enter()
    assert runtime.is_idle()
    runtime.websocket_exit()

    runtime.register_idle_probe("jobs", lambda: 2)
    assert not runtime.is_idle()
    assert runtime.inflight_counts()["jobs"] == 2
    runtime.reset_for_tests()
    assert runtime.is_idle()


def test_failing_probe_counts_as_busy() -> None:
    runtime.reset_for_tests()

    def boom() -> int:
        raise RuntimeError("db down")

    runtime.register_idle_probe("boom", boom)
    assert not runtime.is_idle()
    runtime.reset_for_tests()


def test_inflight_middleware_tracks_http_and_websocket() -> None:
    runtime.reset_for_tests()
    seen: list[tuple[int, int]] = []

    async def inner(scope, receive, send):
        counts = runtime.inflight_counts()
        seen.append((counts["requests"], counts["websockets"]))

    app = runtime.InflightMiddleware(inner)

    async def run() -> None:
        await app({"type": "lifespan"}, None, None)
        await app({"type": "http"}, None, None)
        await app({"type": "websocket"}, None, None)

    asyncio.run(run())
    assert seen == [(0, 0), (1, 0), (0, 1)]
    assert runtime.inflight_counts()["requests"] == 0
    assert runtime.inflight_counts()["websockets"] == 0


def test_drain_flag_is_sticky() -> None:
    runtime.reset_for_tests()
    assert not runtime.is_draining()
    runtime.request_drain()
    assert runtime.is_draining()
    runtime.request_drain()
    assert runtime.is_draining()
    runtime.reset_for_tests()
    assert not runtime.is_draining()


async def test_leader_promotes_immediately_on_non_mysql() -> None:
    promoted: list[str] = []

    async def on_promote() -> None:
        promoted.append("promote")

    async def on_demote() -> None:
        promoted.append("demote")

    leader = runtime.Leader()
    await leader.start(on_promote=on_promote, on_demote=on_demote)
    assert leader.is_leader
    assert promoted == ["promote"]
    await leader.stop()
    assert not leader.is_leader
