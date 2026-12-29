"""Production entrypoint for the harness: drain-aware uvicorn server."""

from __future__ import annotations

import sys

import uvicorn
from loguru import logger

from app.core.config import settings
from app.drain_server import DrainServer
from app.services import runtime


def configure_logging() -> None:
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if settings.debug else "INFO")


def build_config() -> uvicorn.Config:
    return uvicorn.Config(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        timeout_graceful_shutdown=15,
        log_level="info",
    )


def main() -> None:
    configure_logging()
    DrainServer(
        build_config(),
        is_idle=runtime.is_idle,
        inflight=runtime.inflight_counts,
        graceful_seconds=settings.graceful_drain_seconds,
        on_signal=runtime.request_drain,
    ).run()


if __name__ == "__main__":
    main()
