from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qsl, urlparse

import httpx
import pytest

import app.mcp.ext_tools as ext_tools
import app.mcp.oauth as oauth_mod
from app.core.errors import ServiceError
from app.mcp.ext_client import McpExtClient, McpExtError, normalize_headers, validate_base_url
from app.mcp.registry import MCP_TOOLS
from app.models.mcp_server import McpServer, McpServerTool
from app.services.mcp_servers import McpServerService

REMOTE_TOOLS = [
    {
        "name": "weather.now",
        "title": "实时天气",
        "description": "查询城市当前天气。",
        "inputSchema": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "城市名"}},
            "required": ["city"],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {"name": "echo", "description": "回显输入。", "inputSchema": {"type": "object", "properties": {}}},
]


async def _ok_probe(base_url: str, headers=None, **_kwargs) -> list[dict]:
    return REMOTE_TOOLS


def _transport(seen: list[tuple[dict, dict]], *, sse: bool = False, fail_list: bool = False):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append((body, dict(request.headers)))
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"serverInfo": {"name": "remote"}}},
                headers={"mcp-session-id": "sess-1"},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            if fail_list:
                return httpx.Response(500, text="gateway exploded")
            result = {"tools": REMOTE_TOOLS}
            if sse:
                payload = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result})
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=f"event: message\ndata: {payload}\n\n",
                )
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": "晴 26℃"}], "isError": False},
            },
        )

    return httpx.MockTransport(handler)


class _QueueStream(httpx.AsyncByteStream):
    def __init__(self, queue: asyncio.Queue[bytes | None]) -> None:
        self._queue = queue

    async def __aiter__(self):
        while True:
            chunk = await self._queue.get()
            if chunk is None:
                return
            yield chunk

    async def aclose(self) -> None:
        return None


class _SseTransport(httpx.AsyncBaseTransport):
    """Legacy SSE mock: a reusable GET stream plus 202 message POSTs."""

    def __init__(
        self,
        endpoint: str = "/message?sessionId=s1",
        *,
        close_after_endpoint: bool = False,
        status: int = 200,
    ) -> None:
        self.endpoint = endpoint
        self.status = status
        self.close_after_endpoint = close_after_endpoint
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.posts: list[dict] = []
        self.requests: list[tuple[str, str, dict]] = []
        self.ping_replied = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, str(request.url), dict(request.headers)))
        if request.method == "GET":
            if self.status >= 400:
                return httpx.Response(self.status, text="bad")
            self.push_raw(
                f"event: endpoint\ndata: {self.endpoint}\n\n".encode()
            )
            if self.close_after_endpoint:
                self.queue.put_nowait(None)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_QueueStream(self.queue),
            )

        body = json.loads((await request.aread()).decode("utf-8"))
        self.posts.append(body)
        if "method" not in body:
            if body.get("result") == {}:
                self.ping_replied.set()
            return httpx.Response(202)
        method = body.get("method")
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "serverInfo": {"name": "remote"},
            }
        elif method == "tools/list":
            result = {"tools": REMOTE_TOOLS}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "晴 26℃"}], "isError": False}
        else:
            result = {}
        self.push({"jsonrpc": "2.0", "id": body["id"], "result": result})
        return httpx.Response(202)

    def push_raw(self, chunk: bytes) -> None:
        self.queue.put_nowait(chunk)

    def push(self, payload: dict) -> None:
        self.push_raw(
            f"event: message\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
        )


def _row(tool: McpServerTool, server: McpServer) -> ext_tools.ExtToolRow:
    return ext_tools.ExtToolRow(
        tool_id=tool.tool_id,
        server_id=server.id,
        server_name=server.name,
        remote_name=tool.remote_name,
        title=tool.title,
        description=tool.description,
        base_url=server.base_url,
        input_schema=dict(tool.input_schema or {}),
        annotations=dict(tool.annotations or {}),
    )


def _ext_row(**overrides) -> ext_tools.ExtToolRow:
    base = {
        "tool_id": "ext_ab12cd_weather_now",
        "server_id": "s1",
        "server_name": "天气服务",
        "remote_name": "weather.now",
        "title": "实时天气",
        "description": "查询城市当前天气。",
        "base_url": "http://remote.test/mcp",
        "input_schema": REMOTE_TOOLS[0]["inputSchema"],
        "annotations": REMOTE_TOOLS[0]["annotations"],
    }
    base.update(overrides)
    return ext_tools.ExtToolRow(**base)


async def _configure(rows: list[ext_tools.ExtToolRow]) -> None:
    async def loader() -> list[ext_tools.ExtToolRow]:
        return rows

    ext_tools.configure(loader)
    await ext_tools.refresh()


# ------------------------------------------------------------------ tool ids
def test_build_tool_id_is_stable_and_sanitized() -> None:
    first = ext_tools.build_tool_id("ab12cd", "Weather.Now")
    assert first == "ext_ab12cd_weather_now" == ext_tools.build_tool_id("ab12cd", "Weather.Now")
    long = ext_tools.build_tool_id("ab12cd", "x" * 120)
    assert len(long) <= 96
    assert long != ext_tools.build_tool_id("ab12cd", "y" * 120)


def test_header_guardrails() -> None:
    assert validate_base_url(" https://mcp.example.com/mcp ") == "https://mcp.example.com/mcp"
    with pytest.raises(McpExtError):
        validate_base_url("mcp.example.com")
    cleaned = normalize_headers({"Host": "evil", "Content-Type": "text/plain", "X-Key": " v "})
    assert cleaned == {"X-Key": "v"}


# --------------------------------------------------------------------- client
async def test_client_handshake_then_lists_and_calls() -> None:
    seen: list[tuple[dict, dict]] = []
    async with McpExtClient(
        "http://remote.test/mcp", {"Authorization": "Bearer tok"}, http_transport=_transport(seen)
    ) as client:
        tools = await client.list_tools()
        result = await client.call_tool("weather.now", {"city": "上海"})
    assert [tool["name"] for tool in tools] == ["weather.now", "echo"]
    assert result["content"][0]["text"] == "晴 26℃"
    assert [body["method"] for body, _ in seen] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    assert seen[0][1]["accept"] == "application/json, text/event-stream"
    assert "mcp-session-id" not in seen[0][1]
    assert seen[2][1]["mcp-session-id"] == "sess-1"
    assert seen[3][1]["authorization"] == "Bearer tok"
    assert seen[3][0]["params"]["arguments"] == {"city": "上海"}


# ---------------------------------------------------------------------- tools
async def test_definition_uses_reference_mode_and_external_origin() -> None:
    await _configure([_ext_row()])
    definition = MCP_TOOLS.get_definition("ext_ab12cd_weather_now")
    assert definition is not None
    assert definition.result_mode == "reference"
    assert definition.origin == "external_mcp"
    assert definition.origin_name == "天气服务"
    assert definition.input_schema["required"] == ["city"]
    assert definition.read_only is True
    spec = definition.to_mcp_spec()
    assert spec["annotations"]["readOnlyHint"] is True


# -------------------------------------------------------------------- service
async def test_create_requires_live_endpoint(session, monkeypatch) -> None:
    async def failing(base_url: str, headers=None, **_kwargs) -> list[dict]:
        raise McpExtError("连接失败：timeout")

    monkeypatch.setattr("app.services.mcp_servers.probe_tools", failing)
    with pytest.raises(ServiceError):
        await McpServerService(session).create(name="天气服务", base_url="http://remote.test/mcp")
    assert await McpServerService(session).list_servers() == []


COLLIDING_TOOLS = [
    {"name": "快递网点查询V2", "description": "网点查询", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "快递单号识别", "description": "单号识别", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "快递查询V2", "description": "轨迹查询", "inputSchema": {"type": "object", "properties": {}}},
]


# ----------------------------------------------------------------------- oauth
OAUTH_CHALLENGE = (
    'Bearer error="invalid_token", error_description="Missing Authorization header", '
    'resource_metadata="https://agent.qcc.test/mcp/.well-known/oauth-protected-resource/company/stream"'
)
OAUTH_REDIRECT = "https://admin.test/api/mcp-oauth/callback"
OAUTH_BASE = "https://agent.qcc.test/mcp/company/stream"
OAUTH_TOKEN_URL = "https://agent.qcc.test/oauth/token"


def _discovery() -> oauth_mod.OAuthDiscovery:
    return oauth_mod.OAuthDiscovery(
        authorization_endpoint="https://agent.qcc.test/oauth/authorize",
        token_endpoint=OAUTH_TOKEN_URL,
        registration_endpoint="https://agent.qcc.test/oauth/register",
        scope="mcp:tools",
        resource=OAUTH_BASE,
    )


def _challenge_probe(*_args, **_kwargs):
    raise McpExtError("HTTP 401：invalid_token", status_code=401, www_authenticate=OAUTH_CHALLENGE)


async def _seed_pending(service: McpServerService, monkeypatch):
    async def discovery(*_args, **_kwargs):
        return _discovery()

    async def register(*_args, **_kwargs):
        return "wb_dyn_test"

    monkeypatch.setattr("app.services.mcp_servers.probe_tools", _challenge_probe)
    monkeypatch.setattr("app.services.mcp_servers.oauth.discover", discovery)
    monkeypatch.setattr("app.services.mcp_servers.oauth.register_client", register)
    server = await service.create(
        name="企查查", base_url=OAUTH_BASE, redirect_uri=OAUTH_REDIRECT
    )
    await service.session.commit()
    query = dict(parse_qsl(urlparse(server.authorize_url).query))
    return server, query


def _token_bundle() -> oauth_mod.TokenBundle:
    return oauth_mod.TokenBundle(
        access_token="at-secret-1",
        refresh_token="rt-secret-1",
        token_type="Bearer",
        scope="mcp:tools",
        expires_at=time.time() + 3600,
        client_id="wb_dyn_test",
        token_endpoint=OAUTH_TOKEN_URL,
    )


