"""OpenAI embeddings relay. Only server-side provider credentials reach upstream."""

from __future__ import annotations

import base64
import struct
import time
from typing import Any

import httpx

from app.api.v1.schemas import EmbeddingRequest
from app.core import embedding, llm_registry
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.usage import UsageDelta, record_call
from app.models.api_key import ApiKey
from app.services.model_proxy import RelayTarget, relay_scope, relay_usage_meta


def _batches(request: EmbeddingRequest, target: RelayTarget) -> list[tuple[dict[str, Any], int]]:
    raw = request.input
    native = target.embedding_protocol == llm_registry.EMBEDDING_PROTOCOL_DASHSCOPE
    if not isinstance(raw, str) and not isinstance(raw[0], str):
        if native:
            raise ServiceError("this embedding provider requires text input", 400)
        inputs = [raw] if isinstance(raw[0], int) else raw
    else:
        inputs = [raw] if isinstance(raw, str) else raw
    if len(inputs) > (16 if native else 128):
        raise ServiceError("too many embedding inputs (max 16 native DashScope, 128 OpenAI)", 400)
    if any(isinstance(item, str) and not item.strip() for item in inputs):
        raise ServiceError("input must not contain blank text", 400)

    # Native multimodal models may combine content into one vector. A separate
    # native request per text preserves OpenAI's one-vector-per-input contract.
    size = 1 if native else max(1, settings.kb_embed_batch_size)
    if target.vendor == "dashscope":
        size = min(size, 10)
    batches = []
    for start in range(0, len(inputs), size):
        batch = inputs[start : start + size]
        body = {**target.extra_body, "model": target.model_name}
        if native:
            body["input"] = {"contents": [{"text": batch[0]}]}
            if request.dimensions is not None:
                body["parameters"] = {**(body.get("parameters") or {}), "dimension": request.dimensions}
        else:
            body.pop("encoding_format", None)  # Encode floats locally for SDK base64 requests.
            body["input"] = raw if isinstance(raw, str) or isinstance(raw[0], int) else batch
            if request.dimensions is not None:
                body["dimensions"] = request.dimensions
            if request.user is not None:
                body["user"] = request.user
        batches.append((body, len(batch)))
    return batches


def _tokens(payload: dict[str, Any]) -> tuple[int, int]:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0, 0
    prompt = usage.get("prompt_tokens") or usage.get("input_tokens") or usage.get("text_tokens")
    total = usage.get("total_tokens") or prompt
    if type(total) is not int or not 0 < total < 2**31:
        return 0, 0
    return (prompt if type(prompt) is int and 0 < prompt <= total else total), total


async def invoke_embeddings(
    *, key: ApiKey, target: RelayTarget, request: EmbeddingRequest, remaining_tokens: int | None
) -> dict[str, Any]:
    batches = _batches(request, target)
    rows: list[dict[str, Any]] = []
    dimension = request.dimensions
    prompt_tokens = total_tokens = 0
    meta = relay_usage_meta(target, "embeddings")
    async with relay_scope(key, "embeddings"):
        for body, count in batches:
            if remaining_tokens is not None and total_tokens >= remaining_tokens:
                raise ServiceError("api key relay daily token limit exceeded", 429)
            started = time.monotonic()
            delta = UsageDelta(0, 0, 0, 0, 0, 0, usage_missing=True, status="error")
            try:
                response = await embedding.request_embeddings(
                    base_url=target.base_url,
                    api_key=target.api_key,
                    protocol=target.embedding_protocol,
                    body=body,
                    timeout=settings.llm_relay_timeout_seconds,
                )
                if not response.is_success:
                    # Do not expose raw upstream errors, request content or credentials.
                    status = response.status_code
                    raise ServiceError(
                        f"embedding upstream returned HTTP {status}",
                        status if status in (400, 413, 429) else 502,
                    )
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError("expected object")
                delta.input_tokens, delta.total_tokens = _tokens(payload)
                delta.usage_missing = not delta.total_tokens
                vectors = embedding.parse_embedding_payload(payload, protocol=target.embedding_protocol)
                if len(vectors) != count:
                    raise ValueError("vector count mismatch")
                dimension = dimension or len(vectors[0])
                for vector in vectors:
                    if len(vector) != dimension:
                        raise ValueError("vector width mismatch")
                    value = vector
                    if request.encoding_format == "base64":
                        value = base64.b64encode(struct.pack(f"<{dimension}f", *vector)).decode("ascii")
                    rows.append({"index": len(rows), "object": "embedding", "embedding": value})
                prompt_tokens += delta.input_tokens
                total_tokens += delta.total_tokens
                delta.status = "ok"
            except httpx.TimeoutException as exc:
                raise ServiceError("embedding upstream timed out", 504) from exc
            except httpx.HTTPError as exc:
                raise ServiceError("embedding upstream unavailable", 502) from exc
            except (ValueError, AttributeError, OverflowError, embedding.EmbeddingError) as exc:
                raise ServiceError("invalid embedding response from upstream", 502) from exc
            finally:
                delta.latency_ms = int((time.monotonic() - started) * 1000)
                if delta.status != "ok":
                    delta.error = "embedding upstream request failed"
                record_call(meta, delta)

    return {
        "object": "list",
        "model": target.provider_key,
        "data": rows,
        "usage": {"prompt_tokens": prompt_tokens, "total_tokens": total_tokens},
    }
