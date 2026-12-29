"""Minimal client for external MCP servers over Streamable HTTP or legacy SSE.

Hand-rolled JSON-RPC over httpx, mirroring the in-process server in
``app.api.routes.mcp``: the harness only ever needs ``initialize``,
``tools/list`` and ``tools/call``. Transports that need a resident process
(stdio) are deliberately out of scope.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import httpx
from loguru import logger

from app.core.config import settings
from app.core.secret_codec import redact_secret_text

PROTOCOL_VERSION = "2025-03-26"
SSE_PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "ocean-harness", "version": "0.1.0"}
# Servers may answer either with plain JSON or with a single SSE event.
ACCEPT_HEADER = "application/json, text/event-stream"
SSE_ACCEPT_HEADER = "text/event-stream"

Transport = Literal["streamable_http", "sse"]
TRANSPORTS = {"streamable_http", "sse"}


class McpExtError(RuntimeError):
    """Connection or protocol failure while talking to a remote MCP server.

    ``status_code`` / ``www_authenticate`` are filled for HTTP-level failures so
    callers can tell an OAuth challenge (401 + resource_metadata) apart from a
    generic transport error.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        www_authenticate: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.www_authenticate = www_authenticate


def is_oauth_challenge(exc: McpExtError) -> bool:
    return exc.status_code == 401 and "resource_metadata" in (exc.www_authenticate or "")


def validate_base_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise McpExtError("服务地址必须是完整的 http/https 端点")
    return cleaned


def normalize_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep header names/values as strings and drop anything unusable."""
    cleaned: dict[str, str] = {}
    for key, value in (headers or {}).items():
        name = str(key).strip()
        if not name or name.lower() in {"host", "content-type", "accept"}:
            continue
        cleaned[name] = str(value).strip()
    return cleaned


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parsed = urlparse(url)
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80 if parsed.scheme == "http" else None
    return parsed.scheme, parsed.hostname, port


def _iter_sse_payloads(text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        data = "".join(
            line[len("data:") :].strip()
            for line in block.splitlines()
            if line.startswith("data:")
        )
        if not data:
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if isinstance(payload, dict):
            items.append(payload)
    return items


class _SseDecoder:
    """Incremental parser for one server-sent-events stream."""

    def __init__(self) -> None:
        self._event = ""
        self._data: list[str] = []

    def feed_line(self, line: str) -> tuple[str, str] | None:
        if line == "":
            if not self._data and not self._event:
                return None
            event = self._event or "message"
            data = "\n".join(self._data)
            self._event = ""
            self._data = []
            return (event, data) if data else None
        if line.startswith(":"):
            return None
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._event = value
        elif field == "data":
            self._data.append(value)
        return None


class _SseSession:
    """One short-lived legacy HTTP+SSE session.

    The SSE GET stays open while JSON-RPC requests are POSTed to the endpoint
    announced by the server; responses are correlated by JSON-RPC id.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        sse_url: str,
        *,
        connect_timeout: float,
        read_timeout: float,
        request_timeout: float,
        post_timeout: float,
    ) -> None:
        self._client = client
        self._sse_url = sse_url
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._request_timeout = request_timeout
        self._post_timeout = post_timeout
        self.message_url = ""
        self._endpoint: asyncio.Future[str] | None = None
        self._reader: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._early: dict[str, dict[str, Any]] = {}
        self._error: McpExtError | None = None

    async def start(self) -> None:
        self._endpoint = asyncio.get_running_loop().create_future()
        self._reader = asyncio.create_task(self._read_loop())
        try:
            self.message_url = await asyncio.wait_for(
                asyncio.shield(self._endpoint), self._connect_timeout
            )
        except TimeoutError as exc:
            await self.close()
            raise McpExtError("等待 SSE endpoint 超时") from exc
        except McpExtError:
            await self.close()
            raise
        except Exception as exc:  # noqa: BLE001 - transport errors are data
            await self.close()
            raise McpExtError(redact_secret_text(str(exc), 200)) from exc

    async def close(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None and not reader.done():
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader
        tasks = list(self._bg_tasks)
        self._bg_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def request(
        self, body: dict[str, Any], request_id: int | None
    ) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        if request_id is None:
            await self._post(body)
            return {}

        key = str(request_id)
        future = asyncio.get_running_loop().create_future()
        early = self._early.pop(key, None)
        if early is not None:
            future.set_result(early)
        else:
            self._pending[key] = future
        try:
            await self._post(body)
            if not future.done():
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(future), self._request_timeout
                    )
                except TimeoutError as exc:
                    raise McpExtError(
                        f"等待 SSE 响应超时（{self._request_timeout:g}s）"
                    ) from exc
            return await future
        finally:
            self._pending.pop(key, None)

    async def _post(self, body: dict[str, Any]) -> None:
        if not self.message_url:
            raise McpExtError("SSE message 地址尚未就绪")
        try:
            response = await self._client.post(
                self.message_url, json=body, timeout=self._post_timeout
            )
        except httpx.HTTPError as exc:
            raise McpExtError(f"连接失败：{redact_secret_text(str(exc), 160)}") from exc
        if response.status_code >= 400:
            raise McpExtError(
                f"HTTP {response.status_code}：{redact_secret_text(response.text, 160)}",
                status_code=response.status_code,
                www_authenticate=response.headers.get("www-authenticate", ""),
            )

    async def _read_loop(self) -> None:
        try:
            timeout = httpx.Timeout(self._read_timeout, connect=self._connect_timeout)
            async with self._client.stream(
                "GET",
                self._sse_url,
                headers={"Accept": SSE_ACCEPT_HEADER},
                timeout=timeout,
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise McpExtError(
                        f"HTTP {response.status_code}：{redact_secret_text(body, 160)}",
                        status_code=response.status_code,
                        www_authenticate=response.headers.get("www-authenticate", ""),
                    )
                content_type = response.headers.get("content-type", "").lower()
                if "text/event-stream" not in content_type:
                    raise McpExtError("SSE 端点未返回 text/event-stream")
                decoder = _SseDecoder()
                async for raw_line in response.aiter_lines():
                    event = decoder.feed_line(raw_line.rstrip("\r"))
                    if event is not None:
                        self._handle_event(*event)
        except asyncio.CancelledError:
            raise
        except McpExtError as exc:
            self._fail_all(exc)
        except Exception as exc:  # noqa: BLE001 - remote failures are data
            self._fail_all(
                McpExtError(f"SSE 读取失败：{redact_secret_text(str(exc), 160)}")
            )
        else:
            self._fail_all(McpExtError("SSE 连接已断开"))

    def _handle_event(self, event: str, data: str) -> None:
        if event == "endpoint":
            endpoint = data.strip()
            if not endpoint or self._endpoint is None or self._endpoint.done():
                return
            resolved = urljoin(self._sse_url, endpoint)
            if _origin(resolved) != _origin(self._sse_url):
                self._fail_all(McpExtError("SSE endpoint 跨源，已拒绝"))
                return
            self._endpoint.set_result(resolved)
            return
        if event != "message":
            return
        try:
            payload = json.loads(data)
        except ValueError:
            logger.warning("[ext_client] ignore non-JSON SSE message")
            return
        if isinstance(payload, dict):
            self._dispatch(payload)

    def _dispatch(self, payload: dict[str, Any]) -> None:
        method = payload.get("method")
        if isinstance(method, str):
            request_id = payload.get("id")
            if request_id is not None:
                self._spawn(self._reply_server_request(request_id, method))
            return
        if "id" not in payload:
            return
        key = str(payload["id"])
        future = self._pending.pop(key, None)
        if future is None:
            self._early[key] = payload
        elif not future.done():
            future.set_result(payload)

    def _spawn(self, coro: Any) -> None:
        task: asyncio.Task[None] = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _reply_server_request(self, request_id: Any, method: str) -> None:
        if method == "ping":
            body = {"jsonrpc": "2.0", "id": request_id, "result": {}}
        else:
            body = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": "Method not found"},
            }
        try:
            await self._post(body)
        except McpExtError as exc:
            logger.warning(
                "[ext_client] reply to server request failed method={} err={}",
                method,
                redact_secret_text(str(exc), 160),
            )

    def _fail_all(self, error: McpExtError) -> None:
        self._error = error
        if self._endpoint is not None and not self._endpoint.done():
            self._endpoint.set_exception(error)
        for key, future in list(self._pending.items()):
            self._pending.pop(key, None)
            if not future.done():
                future.set_exception(error)


class McpExtClient:
    """One short-lived connection: initialize on open, close on exit."""

    def __init__(
        self,
        base_url: str,
        headers: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        transport: Transport = "streamable_http",
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if transport not in TRANSPORTS:
            raise McpExtError(f"不支持的 MCP 传输协议：{transport}")
        self.transport = transport
        self.base_url = validate_base_url(base_url)
        self._timeout = timeout if timeout is not None else settings.mcp_ext_timeout_seconds
        self.protocol_version = (
            SSE_PROTOCOL_VERSION if transport == "sse" else PROTOCOL_VERSION
        )
        request_headers = {"Accept": ACCEPT_HEADER}
        request_headers.update(normalize_headers(headers))
        client_timeout: Any = self._timeout
        if transport == "sse":
            client_timeout = httpx.Timeout(
                self._timeout, read=settings.mcp_ext_sse_read_timeout_seconds
            )
        self._client = httpx.AsyncClient(
            headers=request_headers,
            timeout=client_timeout,
            trust_env=settings.llm_trust_env,
            transport=http_transport,
        )
        self._session_id = ""
        self._next_id = 1
        self._sse_session: _SseSession | None = None

    async def __aenter__(self) -> McpExtClient:
        try:
            if self.transport == "sse":
                self._sse_session = _SseSession(
                    self._client,
                    self.base_url,
                    connect_timeout=self._timeout,
                    read_timeout=settings.mcp_ext_sse_read_timeout_seconds,
                    request_timeout=settings.mcp_ext_sse_request_timeout_seconds,
                    post_timeout=self._timeout,
                )
                await self._sse_session.start()
            await self.initialize()
        except BaseException:
            await self.aclose()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        session, self._sse_session = self._sse_session, None
        if session is not None:
            await session.close()
        await self._client.aclose()

    def _session_headers(self) -> dict[str, str]:
        return {"Mcp-Session-Id": self._session_id} if self._session_id else {}

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        notification: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        request_id = 0
        if not notification:
            request_id = self._next_id
            self._next_id += 1
            body["id"] = request_id

        if self.transport == "sse":
            if self._sse_session is None:
                raise McpExtError("SSE 会话尚未建立")
            payload = await self._sse_session.request(
                body, None if notification else request_id
            )
            if notification:
                return {}
        else:
            try:
                response = await self._client.post(
                    self.base_url, json=body, headers=self._session_headers()
                )
            except httpx.HTTPError as exc:
                raise McpExtError(
                    f"连接失败：{redact_secret_text(str(exc), 160)}"
                ) from exc
            if response.status_code >= 400:
                raise McpExtError(
                    f"HTTP {response.status_code}：{redact_secret_text(response.text, 160)}",
                    status_code=response.status_code,
                    www_authenticate=response.headers.get("www-authenticate", ""),
                )
            session_id = response.headers.get("mcp-session-id", "")
            if session_id:
                self._session_id = session_id
            if notification:
                return {}
            payload = self._decode(response, request_id)

        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "远端返回错误")
            raise McpExtError(redact_secret_text(message, 200))
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    def _decode(self, response: httpx.Response, request_id: int) -> dict[str, Any]:
        text = response.text
        if "text/event-stream" in response.headers.get("content-type", ""):
            for payload in _iter_sse_payloads(text):
                if payload.get("id") == request_id:
                    return payload
            raise McpExtError("远端 SSE 响应中没有匹配的 JSON-RPC 结果")
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise McpExtError(f"远端响应不是合法 JSON：{redact_secret_text(text, 120)}") from exc
        if not isinstance(payload, dict):
            raise McpExtError("远端响应不是 JSON-RPC 对象")
        return payload

    async def initialize(self) -> dict[str, Any]:
        result = await self._request(
            "initialize",
            {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        await self._request("notifications/initialized", notification=True)
        return result

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._request("tools/list", {})
        tools = result.get("tools")
        if not isinstance(tools, list):
            return []
        return [dict(tool) for tool in tools if isinstance(tool, dict)]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name, "arguments": arguments or {}}
        if meta:
            params["_meta"] = meta
        return await self._request("tools/call", params)


async def probe_tools(
    base_url: str,
    headers: Mapping[str, Any] | None = None,
    *,
    transport: Transport = "streamable_http",
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Connect once and return the advertised tool specs, or raise McpExtError."""
    async with McpExtClient(
        base_url, headers, transport=transport, http_transport=http_transport
    ) as client:
        return await client.list_tools()