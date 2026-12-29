import uvicorn
from loguru import logger

from app.drain_server import DrainServer
from app.services import runtime
from mcp_hub.server import create_app
from mcp_hub.settings import get_settings


def main() -> None:
    settings = get_settings()
    if not settings.hub_token.strip():
        logger.error("[mcp_hub] OH_HUB_TOKEN 未配置，拒绝启动")
        raise SystemExit(2)
    if "CHANGE_ME" in settings.hub_db_url:
        logger.error("[mcp_hub] OH_HUB_DB_URL 仍为占位口令，拒绝启动")
        raise SystemExit(2)
    if not settings.secret_key.strip():
        logger.error("[mcp_hub] OH_SECRET_KEY 未配置，无法解密工具配置")
        raise SystemExit(2)
    logger.info(
        "[mcp_hub] listening on {}:{} (built-in services, multi-endpoint)",
        settings.hub_host,
        settings.hub_port,
    )
    app = runtime.InflightMiddleware(create_app())
    config = uvicorn.Config(
        app,
        host=settings.hub_host,
        port=settings.hub_port,
        timeout_graceful_shutdown=10,
        log_level="info",
    )
    DrainServer(
        config,
        is_idle=runtime.is_idle,
        inflight=runtime.inflight_counts,
        graceful_seconds=settings.hub_drain_seconds,
    ).run()


if __name__ == "__main__":
    main()
