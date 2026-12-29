"""HTTP client for the zipkit management plane (harness → zipkit)."""

from __future__ import annotations

from typing import Any

import httpx

from app.core.config import get_settings
from app.core.errors import ServiceError


class ZipkitClient:
    def __init__(self, base_url: str, token: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def base_url_for(self, pkg_id: str, port: int) -> str:
        return f"http://127.0.0.1:{port}/mcp/{pkg_id}"

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.request(
                    method, f"{self.base_url}{path}", headers=self._headers(), **kwargs
                )
        except httpx.HTTPError as exc:
            raise ServiceError(f"工具包服务不可用：{str(exc)[:160]}", 502) from exc
        if response.status_code >= 400:
            message = _detail(response)
            raise ServiceError(message, response.status_code if response.status_code < 500 else 502)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise ServiceError("工具包服务返回了非法响应", 502) from exc

    async def list_packages(self) -> list[dict[str, Any]]:
        payload = await self._request("GET", "/internal/packages")
        return list(payload.get("items") or [])

    async def install(self, filename: str, content: bytes, remark: str = "") -> dict[str, Any]:
        files = {"file": (filename or "package.zip", content, "application/zip")}
        data = {"remark": remark} if remark else {}
        return await self._request("POST", "/internal/packages/install", files=files, data=data)

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/internal/tasks/{task_id}")

    async def activate(self, pkg_id: str, version: str) -> dict[str, Any]:
        return await self._request(
            "POST", f"/internal/packages/{pkg_id}/activate", json={"version": version}
        )

    async def toggle(self, pkg_id: str, enabled: bool) -> dict[str, Any]:
        return await self._request(
            "POST", f"/internal/packages/{pkg_id}/toggle", json={"enabled": enabled}
        )

    async def restart(self, pkg_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/internal/packages/{pkg_id}/restart")

    async def uninstall(self, pkg_id: str, *, purge: bool = False) -> dict[str, Any]:
        params = {"purge": "true"} if purge else {}
        return await self._request("DELETE", f"/internal/packages/{pkg_id}", params=params)

    async def logs(self, pkg_id: str, limit: int = 200) -> list[dict[str, Any]]:
        payload = await self._request(
            "GET", f"/internal/packages/{pkg_id}/logs", params={"limit": limit}
        )
        return list(payload.get("items") or [])

    async def export(self, pkg_id: str, version: str = "") -> bytes:
        path = f"/internal/packages/{pkg_id}/export" + (f"?version={version}" if version else "")
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(f"{self.base_url}{path}", headers=self._headers())
        except httpx.HTTPError as exc:
            raise ServiceError(f"工具包服务不可用：{str(exc)[:160]}", 502) from exc
        if response.status_code >= 400:
            raise ServiceError(_detail(response), response.status_code)
        return response.content


def _detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200] or f"HTTP {response.status_code}"
    if isinstance(payload, dict):
        return str(payload.get("detail") or payload.get("message") or payload)[:300]
    return str(payload)[:300]


def get_client() -> ZipkitClient | None:
    settings = get_settings()
    if not (settings.zipkit_token or "").strip() or not (settings.zipkit_admin_url or "").strip():
        return None
    return ZipkitClient(
        settings.zipkit_admin_url,
        settings.zipkit_token,
        settings.zipkit_install_timeout_seconds,
    )


def require_client() -> ZipkitClient:
    client = get_client()
    if client is None:
        raise ServiceError("工具包服务未启用", 503)
    return client


def base_url_for(pkg_id: str, port: int) -> str:
    return f"http://127.0.0.1:{port}/mcp/{pkg_id}"