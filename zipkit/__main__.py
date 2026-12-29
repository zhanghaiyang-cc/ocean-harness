"""Entry point: ``python -m zipkit``.

Startup is fail-closed: a missing token / secret key / writable dir / uv binary
aborts with exit code 2 instead of serving a broken service.
"""

from __future__ import annotations

import asyncio

import uvicorn
from loguru import logger

from app.drain_server import DrainServer
from app.services import runtime
from zipkit import store
from zipkit.api import create_api, in_flight_ops
from zipkit.settings import get_settings
from zipkit.supervisor import Supervisor


async def _resume_enabled(supervisor: Supervisor, settings) -> None:
    base = store.packages_dir(settings.root)
    if not base.is_dir():
        return
    for child in sorted(base.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        state = store.read_state(settings.root, child.name)
        if not state.get("enabled") or not state.get("active_version"):
            continue
        try:
            await supervisor.start(child.name, state["active_version"])
            logger.info("[zipkit] resumed pkg={} version={}", child.name, state["active_version"])
        except Exception as exc:  # noqa: BLE001 - 单个包失败不阻塞启动
            logger.warning("[zipkit] resume failed pkg={} err={}", child.name, exc)


def _inflight() -> dict[str, int]:
    counts = runtime.inflight_counts()
    counts["ops"] = in_flight_ops()
    return counts


def _is_idle() -> bool:
    return runtime.is_idle() and in_flight_ops() == 0


def main() -> None:
    settings = get_settings()
    errors = settings.validate_startup()
    if errors:
        for message in errors:
            logger.error("[zipkit] {}", message)
        raise SystemExit(2)

    supervisor = Supervisor(settings)
    api = create_api(settings, supervisor)

    @api.on_event("startup")
    async def _startup_resume() -> None:
        asyncio.create_task(_resume_enabled(supervisor, settings))

    logger.info(
        "[zipkit] listening on {}:{} dir={}", settings.host, settings.admin_port, settings.root
    )
    config = uvicorn.Config(
        runtime.InflightMiddleware(api),
        host=settings.host,
        port=settings.admin_port,
        log_level=settings.log_level.lower(),
        timeout_graceful_shutdown=10,
    )
    DrainServer(
        config,
        is_idle=_is_idle,
        inflight=_inflight,
        graceful_seconds=settings.shutdown_drain_seconds,
    ).run()


if __name__ == "__main__":
    main()
