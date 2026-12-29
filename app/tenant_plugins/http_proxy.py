"""ctx.http 宿主代理：插件取数唯一通道（仅 GET，限流/重试/缓存/预算）。"""

from __future__ import annotations

import asyncio
import copy
import time

import httpx

from app.core.config import settings
from app.tenant_plugins.sdk import PluginContext, PluginHttpError

_MAX_BODY_BYTES = 1024 * 1024

_client: httpx.AsyncClient | None = None
_semaphores: dict[str, asyncio.Semaphore] = {}
_cache: dict[tuple[str, str], tuple[float, object]] = {}


def _shared_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(follow_redirects=False, trust_env=False)
    return _client


async def close_shared_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _semaphore(plugin_id: str) -> asyncio.Semaphore:
    sem = _semaphores.get(plugin_id)
    if sem is None:
        sem = asyncio.Semaphore(settings.tenant_plugin_http_concurrency)
        _semaphores[plugin_id] = sem
    return sem


class HttpApi:
    """持本次调用 PluginContext 引用，每次请求实时读 ctx.deadline。"""

    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def get_json(self, url: str, *, timeout: float = 2.0, cache_ttl: float = 0.0) -> dict | list:
        if not isinstance(url, str) or not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError(f"url 必须是绝对 http(s) URL：{url}")
        ctx = self._ctx
        if cache_ttl > 0:
            hit = _cache.get((ctx.plugin_id, url))
            if hit is not None and hit[0] > time.monotonic():
                return copy.deepcopy(hit[1])
        async with _semaphore(ctx.plugin_id):
            data = await self._fetch(url, timeout)
        if cache_ttl > 0:
            _cache[(ctx.plugin_id, url)] = (time.monotonic() + cache_ttl, data)
        return data

    async def _fetch(self, url: str, timeout: float) -> dict | list:
        last_error: Exception | None = None
        for attempt in range(2):
            remaining = self._ctx.deadline - time.monotonic()
            budget = min(timeout, remaining)
            if budget <= 0:
                raise asyncio.TimeoutError("插件调用预算耗尽")
            try:
                response = await _shared_client().get(url, timeout=budget)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt == 0:
                    continue
                if isinstance(exc, httpx.TimeoutException):
                    raise asyncio.TimeoutError(str(exc)) from exc
                raise
            if response.status_code >= 500:
                last_error = PluginHttpError(
                    f"HTTP {response.status_code}: {url}", status=response.status_code
                )
                if attempt == 0:
                    continue
                raise last_error
            if not 200 <= response.status_code < 300:
                raise PluginHttpError(
                    f"HTTP {response.status_code}: {url}", status=response.status_code
                )
            body = response.content
            if len(body) > _MAX_BODY_BYTES:
                raise PluginHttpError(f"响应体超过 1MB 上限：{url}", status=response.status_code)
            try:
                data = response.json()
            except ValueError as exc:
                raise ValueError(f"响应不是合法 JSON：{url}") from exc
            if not isinstance(data, (dict, list)):
                raise ValueError(f"响应 JSON 必须是 object/array：{url}")
            return data
        raise last_error if last_error else asyncio.TimeoutError("请求失败")