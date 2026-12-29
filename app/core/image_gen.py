"""Text-to-image client for OpenAI-compatible and DashScope multimodal endpoints."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core import llm_registry
from app.core.config import settings
from app.core.secret_codec import redact_secret_text

_CLIENT = httpx.AsyncClient(
    trust_env=settings.llm_trust_env,
    timeout=settings.llm_timeout_seconds,
)

_DASHSCOPE_IMAGE_PATH = "/api/v1/services/aigc/multimodal-generation/generation"


class ImageGenError(RuntimeError):
    pass


def _endpoint(base_url: str, protocol: str) -> str:
    base = base_url.rstrip("/")
    if protocol != llm_registry.IMAGE_GEN_PROTOCOL_DASHSCOPE:
        return base if base.endswith("/images/generations") else base + "/images/generations"
    parsed = urlparse(base)
    if base.endswith(_DASHSCOPE_IMAGE_PATH):
        return base
    if parsed.path in ("", "/", "/api/v1") or "/compatible" in parsed.path:
        return f"{parsed.scheme}://{parsed.netloc}{_DASHSCOPE_IMAGE_PATH}"
    return base + "/multimodal-generation/generation"


def _request_body(protocol: str, model: str, prompt: str) -> dict[str, Any]:
    if protocol == llm_registry.IMAGE_GEN_PROTOCOL_DASHSCOPE:
        return {
            "model": model,
            "input": {
                "messages": [
                    {"role": "user", "content": [{"text": prompt}]},
                ]
            },
            "parameters": {"size": "1024*1024", "n": 1, "watermark": False},
        }
    return {
        "model": model,
        "prompt": prompt,
        "n": 1,
        "size": "1024x1024",
    }


def _image_count(payload: Any, protocol: str) -> int:
    if not isinstance(payload, dict):
        return 0
    if protocol == llm_registry.IMAGE_GEN_PROTOCOL_DASHSCOPE:
        output = payload.get("output") or {}
        if not isinstance(output, dict):
            return 0
        if output.get("task_id"):
            return 1
        count = 0
        for choice in output.get("choices") or []:
            message = choice.get("message") if isinstance(choice, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            for part in content or []:
                if isinstance(part, dict) and part.get("image"):
                    count += 1
        for item in output.get("results") or []:
            if isinstance(item, dict) and (item.get("url") or item.get("image_url")):
                count += 1
        if count:
            return count
        return 1 if output.get("image_url") or output.get("url") else 0
    data = payload.get("data")
    if not isinstance(data, list):
        return 0
    return sum(
        1
        for item in data
        if isinstance(item, dict) and (item.get("url") or item.get("b64_json"))
    )


async def generate_image(
    *,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    protocol: str = llm_registry.IMAGE_GEN_PROTOCOL_OPENAI,
) -> dict[str, Any]:
    if (protocol or "").strip() not in llm_registry.IMAGE_GEN_PROTOCOLS:
        raise ImageGenError("生图协议无效")
    try:
        resp = await _CLIENT.post(
            _endpoint(base_url, protocol),
            headers={"Authorization": f"Bearer {api_key}"},
            json=_request_body(protocol, model, prompt),
        )
    except httpx.HTTPError as exc:
        raise ImageGenError(redact_secret_text(str(exc))) from exc
    if resp.status_code >= 400:
        raise ImageGenError(redact_secret_text(f"HTTP {resp.status_code}: {resp.text[:300]}"))
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ImageGenError("生图服务返回的不是 JSON") from exc
    if _image_count(payload, protocol) <= 0:
        raise ImageGenError("生图服务返回格式不正确（缺少图片）")
    return payload if isinstance(payload, dict) else {}


async def probe_text_to_image(
    *,
    base_url: str,
    api_key: str,
    model: str,
    protocol: str = llm_registry.IMAGE_GEN_PROTOCOL_OPENAI,
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        await generate_image(
            base_url=base_url,
            api_key=api_key,
            model=model,
            prompt="ping",
            protocol=protocol,
        )
    except Exception as exc:  # noqa: BLE001 - 探活失败是数据，不是崩溃
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "error": redact_secret_text(str(exc)),
        }
    return {
        "ok": True,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "error": "",
    }
