"""Config read for the management plane (DB + decrypt) and runner config client.

The management plane runs in the repo venv and can import ``app.*``; the runner
cannot, so it only calls ``GET /internal/packages/{pkg}/config`` over loopback.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.secret_codec import decrypt_secret
from app.models.tool_config import McpToolConfig

CONFIG_TTL_SECONDS = 30.0


@dataclass(frozen=True)
class _CacheEntry:
    expires_at: float
    values: dict[str, Any]


_engine = None
_session_factory: async_sessionmaker | None = None
_cache: dict[str, _CacheEntry] = {}


def configure(db_url: str) -> None:
    global _engine, _session_factory
    if _session_factory is not None:
        return
    if not (db_url or "").strip():
        return
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if "sqlite" not in db_url:
        kwargs.update(pool_size=1, max_overflow=1)
    _engine = create_async_engine(db_url, **kwargs)
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False)


async def get_config(pkg_id: str) -> dict[str, Any]:
    """Read + decrypt ``zipkit_<pkg_id>``. Never raises: failures degrade to {}."""
    key = f"zipkit_{pkg_id}"
    now = time.monotonic()
    hit = _cache.get(key)
    if hit is not None and hit.expires_at > now:
        return hit.values
    values: dict[str, Any] = {}
    try:
        if _session_factory is None:
            return {}
        async with _session_factory() as session:
            row = (
                await session.execute(
                    select(McpToolConfig).where(McpToolConfig.tool_id == key)
                )
            ).scalar_one_or_none()
        if row is not None and (row.values_cipher or "").strip():
            parsed = json.loads(decrypt_secret(row.values_cipher))
            if isinstance(parsed, dict):
                values = parsed
    except Exception as exc:  # noqa: BLE001 - config failures must not break tools
        logger.warning("[zipkit] config {} unavailable: {}", key, str(exc)[:160])
        return {}
    _cache[key] = _CacheEntry(now + CONFIG_TTL_SECONDS, values)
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