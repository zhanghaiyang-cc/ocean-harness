"""Direct transport for the Pinduoduo 多多进宝 (ddk) affiliate gateway.

PDD tools call the official ddk gateway with the operator's own client_id /
client_secret / pid (no SCF proxy). Requests are form-urlencoded and signed with
MD5; the gateway answers HTTP 200 even for business failures
(``{"error_response": {...}}``), so callers must inspect the body. Monetary
fields in the response are in cents (分).
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

import httpx
from loguru import logger

PDD_DDK_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "client_id": {
            "type": "string",
            "title": "Client ID",
            "description": "拼多多开放平台应用的 client_id。",
        },
        "client_secret": {
            "type": "string",
            "title": "Client Secret",
            "description": "开放平台应用的 client_secret，仅在服务端加密保存。",
            "secret": True,
        },
        "pid": {
            "type": "string",
            "title": "推广位 PID",
            "description": "已完成媒体备案并授权的推广位 pid，形如 44976274_319203481。",
        },
    },
    "required": ["client_id", "client_secret", "pid"],
}


class PddDdkError(RuntimeError):
    """Transport or configuration failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def sign_params(params: dict[str, Any], client_secret: str) -> str:
    raw = client_secret + "".join(k + str(params[k]) for k in sorted(params)) + client_secret
    return hashlib.md5(raw.encode("utf-8")).hexdigest().upper()


async def call_ddk(
    *,
    client_id: str,
    client_secret: str,
    api_type: str,
    params: dict[str, Any],
    timeout: float,
    gateway_url: str,
) -> dict[str, Any]:
    form: dict[str, str] = {
        "type": api_type,
        "client_id": client_id,
        "timestamp": str(int(time.time())),
        "data_type": "JSON",
    }
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, str):
            form[key] = value
        elif isinstance(value, (dict, list)):
            form[key] = json.dumps(value, ensure_ascii=False)
        else:
            form[key] = str(value)
    form["sign"] = sign_params(form, client_secret)

    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(gateway_url, data=form)
    except httpx.TimeoutException as exc:
        logger.warning("[pdd_ddk] gateway request timed out api={}", api_type)
        raise PddDdkError("TIMEOUT", "拼多多网关请求超时，请稍后重试。") from exc
    except httpx.HTTPError as exc:
        logger.warning("[pdd_ddk] gateway request failed type={}", type(exc).__name__)
        raise PddDdkError("NETWORK_ERROR", "拼多多网关连接失败，请稍后重试。") from exc

    if response.status_code >= 400:
        logger.warning("[pdd_ddk] gateway http error status={}", response.status_code)
        raise PddDdkError(
            "HTTP_ERROR", f"拼多多网关返回 HTTP {response.status_code}，请稍后重试。"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise PddDdkError("BAD_RESPONSE", "拼多多网关返回了非 JSON 响应，请稍后重试。") from exc
    if not isinstance(data, dict):
        raise PddDdkError("BAD_RESPONSE", "拼多多网关返回格式异常，请稍后重试。")
    return data