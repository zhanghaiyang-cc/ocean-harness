"""Generic rerank client for Jina/Cohere-compatible ``POST /rerank`` endpoints."""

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
    timeout=settings.kb_rerank_timeout_seconds,
)


class RerankError(RuntimeError):
    pass


def _rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    candidates = payload.get("results")
    if candidates is None:
        candidates = payload.get("data")
    if candidates is None:
        output = payload.get("output")
        if isinstance(output, dict):
            candidates = output.get("results")
    if not isinstance(candidates, list):
        return []
    return [item for item in candidates if isinstance(item, dict)]


def _score(item: dict[str, Any]) -> float | None:
    value = item.get("relevance_score")
    if value is None:
        value = item.get("relevanceScore")
    if value is None:
        value = item.get("score")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _compatible_body(
    model: str, query: str, documents: list[str], top_n: int
) -> dict[str, Any]:
    return {
        "model": model,
        "query": query,
        "documents": documents,
        "top_n": top_n,
    }


def _native_body(
    model: str, query: str, documents: list[str], top_n: int
) -> dict[str, Any]:
    return {
        "model": model,
        "input": {"query": query, "documents": documents},
        "parameters": {"top_n": top_n, "return_documents": False},
    }


def _rerank_target(
    *,
    base_url: str,
    protocol: str,
    model: str,
    query: str,
    documents: list[str],
    top_n: int,
) -> tuple[str, dict[str, Any]]:
    normalized = base_url.rstrip("/")
    if protocol != llm_registry.RERANK_PROTOCOL_DASHSCOPE:
        return normalized + "/rerank", _compatible_body(model, query, documents, top_n)

    parsed = urlparse(normalized)
    path = parsed.path.rstrip("/")
    if "/services/rerank" in path:
        # The user supplied the full native endpoint; use it verbatim.
        return normalized, _native_body(model, query, documents, top_n)
    if path.endswith("/reranks"):
        return normalized, _compatible_body(model, query, documents, top_n)
    if "/compatible-api/" in path:
        return normalized + "/reranks", _compatible_body(model, query, documents, top_n)
    if path in ("", "/", "/api/v1") or path.endswith("/compatible-mode/v1"):
        # Root/chat endpoints map to the global DashScope native rerank path.
        return (
            f"{parsed.scheme}://{parsed.netloc}"
            "/api/v1/services/rerank/text-rerank/text-rerank",
            _native_body(model, query, documents, top_n),
        )
    return normalized + "/reranks", _compatible_body(model, query, documents, top_n)


async def rerank_chunks(
    *,
    base_url: str,
    api_key: str,
    model: str,
    query: str,
    documents: list[str],
    top_n: int,
    protocol: str = llm_registry.RERANK_PROTOCOL_GENERIC,
) -> list[dict[str, float | int]]:
    if not documents:
        return []
    effective_top_n = max(1, min(int(top_n), len(documents)))
    url, body = _rerank_target(
        base_url=base_url,
        protocol=protocol,
        model=model,
        query=query,
        documents=documents,
        top_n=effective_top_n,
    )
    try:
        resp = await _CLIENT.post(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
        )
    except httpx.HTTPError as exc:
        raise RerankError(redact_secret_text(str(exc))) from exc
    if resp.status_code >= 400:
        raise RerankError(redact_secret_text(f"HTTP {resp.status_code}: {resp.text[:300]}"))
    try:
        payload = resp.json()
    except ValueError as exc:
        raise RerankError("重排序服务返回的不是 JSON") from exc

    ranked: list[dict[str, float | int]] = []
    seen: set[int] = set()
    for item in _rows(payload):
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if index in seen or not 0 <= index < len(documents):
            continue
        score = _score(item)
        if score is None:
            continue
        seen.add(index)
        ranked.append({"index": index, "relevance_score": score})
    if not ranked:
        raise RerankError("重排序服务返回格式不正确（缺少 results[].index / relevance_score）")
    ranked.sort(key=lambda row: float(row["relevance_score"]), reverse=True)
    return ranked[:effective_top_n]


async def probe_rerank(
    *,
    base_url: str,
    api_key: str,
    model: str,
    protocol: str = llm_registry.RERANK_PROTOCOL_GENERIC,
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        await rerank_chunks(
            base_url=base_url,
            api_key=api_key,
            model=model,
            query="ping",
            documents=["ping", "pong"],
            top_n=1,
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
