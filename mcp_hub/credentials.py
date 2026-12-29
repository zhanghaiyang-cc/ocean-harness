import json
import time
from dataclasses import dataclass

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.secret_codec import decrypt_secret
from app.models.tool_config import McpToolConfig
from mcp_hub.settings import get_settings


@dataclass(frozen=True)
class _CacheEntry:
    expires_at: float
    values: dict


_engine = None
_session_factory: async_sessionmaker | None = None
_cache: dict[str, _CacheEntry] = {}


def _factory() -> async_sessionmaker:
    global _engine, _session_factory
    if _session_factory is None:
        url = get_settings().hub_db_url
        kwargs: dict = {"pool_pre_ping": True}
        if "sqlite" not in url:  # sqlite 不支持 pool_size/max_overflow
            kwargs.update(pool_size=2, max_overflow=2)
        _engine = create_async_engine(url, **kwargs)
        _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
    return _session_factory


async def get_config(config_key: str) -> dict:
    """Read + decrypt one config row. Never raises: failures degrade to {}."""
    ttl = max(1, int(get_settings().hub_config_ttl_seconds))
    now = time.monotonic()
    hit = _cache.get(config_key)
    if hit is not None and hit.expires_at > now:
        return hit.values
    try:
        async with _factory()() as session:
            row = (
                await session.execute(select(McpToolConfig).where(McpToolConfig.tool_id == config_key))
            ).scalar_one_or_none()
        values = {}
        if row is not None and (row.values_cipher or "").strip():
            parsed = json.loads(decrypt_secret(row.values_cipher))
            if isinstance(parsed, dict):
                values = parsed
    except Exception as exc:  # noqa: BLE001 - config failures must not break tools
        logger.warning("[mcp_hub] config {} unavailable: {}", config_key, str(exc)[:160])
        return {}  # 失败不入缓存，恢复后立即生效
    _cache[config_key] = _CacheEntry(now + ttl, values)
    return values


def reset_cache() -> None:
    _cache.clear()


async def dispose() -> None:
    global _engine, _session_factory
    reset_cache()
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None