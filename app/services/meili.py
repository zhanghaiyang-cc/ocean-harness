"""Minimal Meilisearch REST client (no official SDK).

Only the calls the knowledge base needs: create/configure an index, write or
delete chunks, wait for async tasks, and run hybrid search.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.secret_codec import redact_secret_text

_DOCUMENT_BATCH = 200
_TASK_POLL_SECONDS = 0.2


class MeiliClient:
    def __init__(self, url: str | None = None, api_key: str | None = None) -> None:
        self.url = (url or settings.meili_url).rstrip("/")
        self.api_key = settings.meili_api_key if api_key is None else api_key
        self._configured: dict[str, tuple[tuple[str, int], ...]] = {}

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | list[Any] | None = None,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        try:
            async with httpx.AsyncClient(timeout=settings.meili_timeout_seconds) as client:
                resp = await client.request(
                    method, self.url + path, headers=self._headers(), json=payload, params=params
                )
        except httpx.HTTPError as exc:
            raise ServiceError(
                f"Meilisearch 不可用：{redact_secret_text(str(exc))}", 502
            ) from exc
        if resp.status_code == 404 and allow_404:
            return None
        if resp.status_code >= 400:
            raise ServiceError(
                f"Meilisearch 请求失败（HTTP {resp.status_code}）：{resp.text[:300]}", 502
            )
        return resp.json() if resp.content else {}

    async def wait_task(self, task_uid: int) -> dict[str, Any]:
        deadline = time.monotonic() + max(1.0, settings.meili_task_timeout_seconds)
        while True:
            task = await self._request("GET", f"/tasks/{task_uid}")
            status = str(task.get("status") or "")
            if status == "succeeded":
                return task
            if status in {"failed", "canceled"}:
                error = task.get("error") or {}
                message = error.get("message") if isinstance(error, dict) else str(error)
                raise ServiceError(
                    f"Meilisearch 任务失败（{status}）：{str(message or '')[:300]}", 502
                )
            if time.monotonic() >= deadline:
                raise ServiceError("Meilisearch 任务超时", 502)
            await asyncio.sleep(_TASK_POLL_SECONDS)

    async def ensure_index(
        self, index_uid: str, embedders: dict[str, int] | int
    ) -> None:
        if isinstance(embedders, int):
            embedders = {"default": embedders}
        signature = tuple(sorted((name, int(dim)) for name, dim in embedders.items()))
        if self._configured.get(index_uid) == signature:
            return
        existing = await self._request("GET", f"/indexes/{index_uid}", allow_404=True)
        if existing is None:
            created = await self._request(
                "POST", "/indexes", payload={"uid": index_uid, "primaryKey": "chunk_id"}
            )
            await self.wait_task(int(created["taskUid"]))
        # filterable-attributes has its own endpoint that 405s on 1.13; one PATCH wins.
        # Sending the full embedder map keeps userProvided dimensions explicit and
        # lets a text-only index gain an image embedder without reindexing.
        patched = await self._request(
            "PATCH",
            f"/indexes/{index_uid}/settings",
            payload={
                "embedders": {
                    name: {"source": "userProvided", "dimensions": int(dimensions)}
                    for name, dimensions in embedders.items()
                },
                "filterableAttributes": ["file_id", "modality"],
                "searchableAttributes": ["content", "file_name"],
                "displayedAttributes": [
                    "chunk_id",
                    "file_id",
                    "file_name",
                    "chunk_index",
                    "content",
                    "modality",
                    "image_id",
                    "image_ext",
                    "page",
                    "seq",
                    "source",
                ],
            },
        )
        await self.wait_task(int(patched["taskUid"]))
        self._configured[index_uid] = signature

    async def add_documents(self, index_uid: str, documents: list[dict[str, Any]]) -> None:
        for start in range(0, len(documents), _DOCUMENT_BATCH):
            batch = documents[start : start + _DOCUMENT_BATCH]
            task = await self._request(
                "POST", f"/indexes/{index_uid}/documents", payload=batch
            )
            await self.wait_task(int(task["taskUid"]))

    async def list_documents(
        self, index_uid: str, *, filter_expr: str, max_documents: int = 2000
    ) -> list[dict[str, Any]]:
        # Meili cannot order this listing by chunk_index, so callers sort in memory.
        documents: list[dict[str, Any]] = []
        offset = 0
        while offset < max_documents:
            page = await self._request(
                "GET",
                f"/indexes/{index_uid}/documents",
                params={
                    "filter": filter_expr,
                    "offset": offset,
                    "limit": min(500, max_documents - offset),
                },
                allow_404=True,
            )
            if page is None:
                return []
            results = [item for item in (page.get("results") or []) if isinstance(item, dict)]
            documents.extend(results)
            offset += len(results)
            if not results or offset >= int(page.get("total") or 0):
                break
        return documents

    async def delete_documents_by_filter(self, index_uid: str, filter_expr: str) -> None:
        task = await self._request(
            "POST",
            f"/indexes/{index_uid}/documents/delete",
            payload={"filter": filter_expr},
            allow_404=True,
        )
        if task is None:
            return
        await self.wait_task(int(task["taskUid"]))

    async def delete_index(self, index_uid: str) -> None:
        self._configured.pop(index_uid, None)
        task = await self._request(
            "DELETE", f"/indexes/{index_uid}", allow_404=True
        )
        if task is None:
            return
        await self.wait_task(int(task["taskUid"]))

    async def search(
        self,
        index_uid: str,
        *,
        query: str,
        vector: list[float],
        limit: int,
        semantic_ratio: float,
        embedder: str = "default",
        filter_expr: str = "",
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "q": query,
            "vector": vector,
            "hybrid": {"embedder": embedder, "semanticRatio": semantic_ratio},
            "limit": limit,
            "showRankingScore": True,
        }
        if filter_expr:
            body["filter"] = filter_expr
        payload = await self._request(
            "POST",
            f"/indexes/{index_uid}/search",
            payload=body,
            allow_404=True,
        )
        if payload is None:
            return []
        hits = payload.get("hits") or []
        return [hit for hit in hits if isinstance(hit, dict)]