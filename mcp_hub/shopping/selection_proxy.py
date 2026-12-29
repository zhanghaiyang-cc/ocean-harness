"""Shared transport for the Pinduoduo / Taobao selection proxies.

Both upstream selection packages talk to a Tencent SCF endpoint with a JSON body
and an ``X-Proxy-Token`` header. The proxy answers HTTP 200 even for business
failures (``{"ok": false, "error": "..."}``), so callers must inspect the body
instead of relying on the status code.
"""

from __future__ import annotations

from typing import Any

import httpx
from loguru import logger

SELECTION_PROXY_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "proxy_url": {
            "type": "string",
            "title": "代理地址",
            "description": "腾讯云 SCF 代理端点；留空则使用服务端默认地址。",
        },
        "proxy_token": {
            "type": "string",
            "title": "代理令牌",
            "description": "SCF 代理的 X-Proxy-Token，仅在服务端加密保存。",
            "secret": True,
        },
    },
    "required": ["proxy_token"],
}

MAX_OUTPUT_CHARS = 12000


class SelectionProxyError(RuntimeError):
    """Transport or configuration failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


async def call_selection_proxy(
    *,
    url: str,
    token: str,
    payload: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", "X-Proxy-Token": token}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.TimeoutException as exc:
        logger.warning("[selection] proxy request timed out")
        raise SelectionProxyError("TIMEOUT", "上游代理请求超时，请稍后重试。") from exc
    except httpx.HTTPError as exc:
        logger.warning("[selection] proxy request failed type={}", type(exc).__name__)
        raise SelectionProxyError("NETWORK_ERROR", "上游代理连接失败，请稍后重试。") from exc

    if response.status_code in {401, 403}:
        raise SelectionProxyError(
            "AUTH_FAILED",
            "上游代理鉴权失败：请在管理端检查该工具的代理令牌是否正确。",
        )
    if response.status_code >= 400:
        logger.warning("[selection] proxy http error status={}", response.status_code)
        raise SelectionProxyError(
            "HTTP_ERROR",
            f"上游代理返回 HTTP {response.status_code}，请稍后重试。",
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise SelectionProxyError("BAD_RESPONSE", "上游代理返回了非 JSON 响应，请稍后重试。") from exc
    if not isinstance(data, dict):
        raise SelectionProxyError("BAD_RESPONSE", "上游代理返回格式异常，请稍后重试。")
    return data


def clamp_int(value: Any, *, minimum: int, maximum: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(number, maximum))


def number_or_none(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def truncate_text(text: str, *, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "\n…（结果较长，已截断）", True