"""Uvicorn server subclass with drain-aware SIGTERM handling.

On SIGTERM the server keeps serving in-flight work until ``is_idle()`` returns
true or ``graceful_seconds`` elapses, then performs the normal uvicorn
shutdown. A second signal forces immediate exit. Used by the harness
(``app.server``) and the MCP hub (``mcp_hub.__main__``).
"""

from __future__ import annotations

import signal
import time
from collections.abc import Callable

import uvicorn
from loguru import logger


class DrainServer(uvicorn.Server):
    def __init__(
        self,
        config: uvicorn.Config,
        *,
        is_idle: Callable[[], bool],
        inflight: Callable[[], dict[str, int]],
        graceful_seconds: float,
        on_signal: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(config)
        self._is_idle = is_idle
        self._inflight = inflight
        self._graceful_seconds = max(1.0, float(graceful_seconds))
        self._on_signal = on_signal
        self._drain_started_at: float | None = None
        self._drain_done = False

    def handle_exit(self, sig: int, frame) -> None:  # type: ignore[override]
        self._captured_signals.append(sig)
        if self._drain_started_at is not None:
            logger.warning("[server] signal={} received during drain, forcing exit", sig)
            self.force_exit = True
            self.should_exit = True
            return
        if sig in (signal.SIGTERM, signal.SIGINT):
            self._drain_started_at = time.monotonic()
            logger.info(
                "[server] signal={} drain started; waiting up to {}s for in-flight work",
                sig,
                self._graceful_seconds,
            )
            if self._on_signal is not None:
                self._on_signal()
            return
        super().handle_exit(sig, frame)

    async def on_tick(self, counter: int) -> bool:
        if self._drain_started_at is not None and not self._drain_done:
            elapsed = time.monotonic() - self._drain_started_at
            idle = self._is_idle()
            if idle or elapsed >= self._graceful_seconds:
                self._drain_done = True
                self.should_exit = True
                logger.info(
                    "[server] drain finished idle={} elapsed={:.1f}s inflight={}",
                    idle,
                    elapsed,
                    self._inflight(),
                )
        return await super().on_tick(counter)
