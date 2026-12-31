from __future__ import annotations

import base64
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.core.config import settings
from app.core.llm_registry import (
    EMBEDDING_PROTOCOL_DASHSCOPE,
    EMBEDDING_PROTOCOL_OPENAI,
)
from app.core.secret_codec import redact_secret_text

_CLIENT = httpx.AsyncClient(
    trust_env=settings.llm_trust_env,
    timeout=settings.llm_timeout_seconds,
)

# 64x64 solid-color PNG used by the image-embedding connectivity probe. Kept as
# a constant so probing never depends on Pillow being installed.
_PROBE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAT0lEQVR42u3PQQkAAAgEsItjRCMaywi"
    "+hcEKLNXzWgQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQELgv"
    "/q4FLyDX8mgAAAABJRU5ErkJggg=="
)

_DASHSCOPE_MULTIMODAL_PATH = (
    "/services/embeddings/multimodal-embedding/multimodal-embedding"
)


class EmbeddingError(RuntimeError):
    pass


ProgressCallback = Callable[[int, int], Awaitable[None]]


def image_data_url(data: bytes, mime: str) -> str:
    return f"data:{mime or 'image/png'};base64,{base64.b64encode(data).decode()}"


def _protocol(value: str) -> str:
    protocol = (value or "").strip()
    if protocol in {EMBEDDING_PROTOCOL_OPENAI, EMBEDDING_PROTOCOL_DASHSCOPE}:
        return protocol
    return EMBEDDING_PROTOCOL_OPENAI


def _item(kind: str, value: str) -> tuple[str, str]:
    return (kind, value)


def _request_body(
    protocol: str, model: str, items: list[tuple[str, str]]
) -> dict[str, Any]:
    if protocol == EMBEDDING_PROTOCOL_DASHSCOPE:
        contents: list[dict[str, Any]] = []
        for kind, value in items:
            contents.append({"text": value} if kind == "text" else {"image": value})
        return {"model": model, "input": {"contents": contents}}
    inputs: list[Any] = []
    for kind, value in items:
        if kind == "text":
            inputs.append(value)
        else:
            inputs.append({"type": "image_url", "image_url": {"url": value}})
    return {"model": model, "input": inputs}


def _endpoint(base_url: str, protocol: str) -> str:
    base = base_url.rstrip("/")
    if protocol != EMBEDDING_PROTOCOL_DASHSCOPE:
        return base if base.endswith("/embeddings") else base + "/embeddings"
    if base.endswith(_DASHSCOPE_MULTIMODAL_PATH):
        return base
    return base + _DASHSCOPE_MULTIMODAL_PATH


async def request_embeddings(
    *, base_url: str, api_key: str, protocol: str, body: dict[str, Any], timeout: float | None = None
) -> httpx.Response:
    return await _CLIENT.post(
        _endpoint(base_url, protocol),
        headers={"Authorization": f"Bearer {api_key}"},
        json=body,
        **({"timeout": timeout} if timeout is not None else {}),
    )


def parse_embedding_payload(payload: dict[str, Any], *, protocol: str) -> list[list[float]]:
    if protocol == EMBEDDING_PROTOCOL_DASHSCOPE:
        rows = (payload.get("output") or {}).get("embeddings") or []
    else:
        rows = payload.get("data") or []
    if not isinstance(rows, list):
        raise EmbeddingError("向量服务返回格式不正确（缺少向量数组）")
    indexed: dict[int, list[float]] = {}
    for position, item in enumerate(rows):
        if not isinstance(item, dict):
            raise EmbeddingError("向量服务返回格式不正确")
        index = item.get("index", position)
        if type(index) is not int or not 0 <= index < len(rows) or index in indexed:
            raise EmbeddingError("向量服务返回索引不正确")
        vector = item.get("embedding")
        if not isinstance(vector, list) or not vector:
            raise EmbeddingError("向量服务返回格式不正确（缺少 embedding）")
        if any(type(x) not in (int, float) or not math.isfinite(x) for x in vector):
            raise EmbeddingError("向量包含无效数值")
        indexed[index] = [float(x) for x in vector]
    if len({len(vec) for vec in indexed.values()}) != 1:
        raise EmbeddingError("同一批次向量维度不一致")
    return [indexed[i] for i in range(len(rows))]


async def _embed_items(
    *,
    base_url: str,
    api_key: str,
    model: str,
    items: list[tuple[str, str]],
    protocol: str,
    batch_size: int,
    on_progress: ProgressCallback | None = None,
) -> list[list[float]]:
    if not items:
        return []
    protocol = _protocol(protocol)
    vectors: list[list[float]] = []
    batch_size = max(1, batch_size)
    for start in range(0, len(items), batch_size):
        batch = items[start : start + batch_size]
        try:
            resp = await request_embeddings(
                base_url=base_url,
                api_key=api_key,
                protocol=protocol,
                body=_request_body(protocol, model, batch),
            )
        except httpx.HTTPError as exc:
            raise EmbeddingError(redact_secret_text(str(exc))) from exc
        if resp.status_code >= 400:
            raise EmbeddingError(redact_secret_text(f"HTTP {resp.status_code}: {resp.text[:300]}"))
        try:
            payload: dict[str, Any] = resp.json()
        except ValueError as exc:
            raise EmbeddingError("向量服务返回内容不是 JSON") from exc
        batch_vectors = parse_embedding_payload(payload, protocol=protocol)
        if len(batch_vectors) != len(batch):
            raise EmbeddingError("向量服务返回条数与请求不一致")
        vectors.extend(batch_vectors)
        if on_progress is not None:
            await on_progress(len(vectors), len(items))
    return vectors


async def embed_texts(
    *,
    base_url: str,
    api_key: str,
    model: str,
    texts: list[str],
    batch_size: int = 16,
    on_progress: ProgressCallback | None = None,
    protocol: str = EMBEDDING_PROTOCOL_OPENAI,
) -> list[list[float]]:
    return await _embed_items(
        base_url=base_url,
        api_key=api_key,
        model=model,
        items=[_item("text", text) for text in texts],
        protocol=protocol,
        batch_size=batch_size,
        on_progress=on_progress,
    )


async def embed_images(
    *,
    base_url: str,
    api_key: str,
    model: str,
    images: list[tuple[bytes, str]],
    batch_size: int = 1,
    on_progress: ProgressCallback | None = None,
    protocol: str = EMBEDDING_PROTOCOL_OPENAI,
) -> list[list[float]]:
    """Embed images one modality at a time; callers keep bytes -> index mapping."""

    return await _embed_items(
        base_url=base_url,
        api_key=api_key,
        model=model,
        items=[_item("image", image_data_url(data, mime)) for data, mime in images],
        protocol=protocol,
        batch_size=batch_size,
        on_progress=on_progress,
    )


async def embed_image_urls(
    *,
    base_url: str,
    api_key: str,
    model: str,
    urls: list[str],
    batch_size: int = 1,
    on_progress: ProgressCallback | None = None,
    protocol: str = EMBEDDING_PROTOCOL_OPENAI,
) -> list[list[float]]:
    """Embed images referenced by absolute URLs (DashScope native expects URLs)."""

    return await _embed_items(
        base_url=base_url,
        api_key=api_key,
        model=model,
        items=[_item("image", url) for url in urls],
        protocol=protocol,
        batch_size=batch_size,
        on_progress=on_progress,
    )


async def probe_embedding(
    *, base_url: str, api_key: str, model: str, protocol: str = EMBEDDING_PROTOCOL_OPENAI
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        vectors = await embed_texts(
            base_url=base_url,
            api_key=api_key,
            model=model,
            texts=["ping"],
            batch_size=1,
            protocol=protocol,
        )
    except Exception as exc:  # noqa: BLE001 - 探活失败是数据，不是崩溃
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "dim": 0,
            "error": redact_secret_text(str(exc)),
        }
    return {
        "ok": True,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "dim": len(vectors[0]),
        "error": "",
    }


async def probe_image_embedding(
    *, base_url: str, api_key: str, model: str, protocol: str = EMBEDDING_PROTOCOL_OPENAI
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        vectors = await embed_images(
            base_url=base_url,
            api_key=api_key,
            model=model,
            images=[(_PROBE_PNG, "image/png")],
            batch_size=1,
            protocol=protocol,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "dim": 0,
            "error": redact_secret_text(str(exc)),
        }
    return {
        "ok": True,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "dim": len(vectors[0]),
        "error": "",
    }