from __future__ import annotations

import base64
import json
import struct
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, AIMessageChunk
from sqlalchemy import select

from app.core import embedding
from app.core.database import SessionLocal
from app.core.llm import MeteredChatModel
from app.main import app
from app.models.api_key import ApiKey
from app.models.usage import AgentRequestUsage, LlmUsageEvent
from app.services.auth import AuthService
from app.services.llm_config import LlmConfigService


@pytest.fixture(autouse=True)
def fake_connectivity(monkeypatch):
    async def _run(self, row, model_name=""):
        return {
            "ok": True,
            "latency_ms": 5,
            "model": model_name or row.model_name,
            "error": "",
        }

    monkeypatch.setattr(LlmConfigService, "_run_connectivity", _run)


@pytest.fixture
async def client():
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _login(client: AsyncClient) -> dict[str, str]:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _create_provider(
    client: AsyncClient,
    headers: dict[str, str],
    key: str,
    *,
    relay: bool = True,
    vision: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "provider_key": key,
        "display_name": f"Model {key}",
        "base_url": "https://llm.example.com/v1",
        "model_name": "gpt-4o-mini",
        "api_key": "sk-test-abcdefghijklmn",
        "relay_enabled": relay,
        "vision_supported": vision,
    }
    if extra:
        body.update(extra)
    response = await client.post(
        "/api/llm/providers",
        headers=headers,
        json=body,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _create_key(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    allowed: list[str],
    daily_limit: int = 0,
) -> tuple[str, str]:
    response = await client.post(
        "/api/api-keys",
        headers=headers,
        json={
            "name": "relay-key",
            "allowed_operations": [],
            "allowed_agent_ids": [],
            "allowed_scenario_ids": [],
            "allowed_provider_keys": allowed,
            "relay_daily_token_limit": daily_limit,
            "can_control_reasoning": False,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    return payload["key"], payload["id"]


class FakeChat:
    def __init__(self, reply: AIMessage, chunks: list[AIMessageChunk] | None = None):
        self.reply = reply
        self.chunks = chunks or []
        self.invoked_with: tuple[Any, ...] = ()
        self.tools: Any = None
        self.tool_choice: Any = None

    async def ainvoke(self, *args: Any, **kwargs: Any) -> AIMessage:
        self.invoked_with = args
        return self.reply

    def astream(self, *args: Any, **kwargs: Any):
        async def _gen():
            for chunk in self.chunks:
                yield chunk

        return _gen()

    def bind_tools(self, tools: Any, **kwargs: Any) -> FakeChat:
        self.tools = tools
        self.tool_choice = kwargs.get("tool_choice")
        return self


def _fake_reply(
    content: str = "你好", tool_calls: list[dict[str, Any]] | None = None
) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )


def _fake_chunks(text: str = "你好") -> list[AIMessageChunk]:
    middle = [AIMessageChunk(content=piece) for piece in text]
    middle.append(
        AIMessageChunk(
            content="",
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
    )
    return middle


def _use_fake_model(monkeypatch, fake: FakeChat) -> dict[str, Any]:
    captured: dict[str, Any] = {"fake": fake}

    def _fake_direct(**kwargs: Any):
        captured["kwargs"] = kwargs
        return MeteredChatModel(fake, kwargs.get("meta"))

    monkeypatch.setattr(
        "app.services.model_proxy.get_direct_chat_model", _fake_direct
    )
    return captured


async def _usage_rows() -> tuple[list[AgentRequestUsage], list[LlmUsageEvent]]:
    async with SessionLocal() as session:
        requests = (
            await session.execute(
                select(AgentRequestUsage).where(
                    AgentRequestUsage.pipeline == "model_proxy"
                )
            )
        ).scalars().all()
        events = (
            await session.execute(
                select(LlmUsageEvent).where(
                    LlmUsageEvent.call_point.like("relay_%")
                )
            )
        ).scalars().all()
        return list(requests), list(events)


async def _seed(
    client: AsyncClient,
    *,
    vision: bool = False,
    daily_limit: int = 0,
) -> tuple[dict[str, str], str, str]:
    headers = await _login(client)
    await _create_provider(client, headers, "relay-a", vision=vision)
    await _create_provider(client, headers, "relay-off", relay=False)
    key, key_id = await _create_key(
        client, headers, allowed=["relay-a"], daily_limit=daily_limit
    )
    return headers, key, key_id


async def test_models_listing_and_headers(client: AsyncClient) -> None:
    _, key, _ = await _seed(client)
    response = await client.get(
        "/v1/models", headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["object"] == "list"
    assert [item["id"] for item in payload["data"]] == ["relay-a"]
    # 工作站靠这个字段决定是否给模型声明图片输入；缺了它所有模型都会被当成纯文本。
    assert payload["data"][0]["vision_supported"] is False

    response = await client.get("/v1/models", headers={"x-api-key": key})
    assert response.status_code == 200, response.text

    response = await client.get(
        "/v1/models",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["data"][0]["type"] == "model"
    assert payload["data"][0]["id"] == "relay-a"
    assert payload["data"][0]["vision_supported"] is False


async def test_openai_non_stream_and_usage(
    client: AsyncClient, monkeypatch
) -> None:
    _, key, key_id = await _seed(client)
    fake = FakeChat(_fake_reply())
    captured = _use_fake_model(monkeypatch, fake)

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "relay-a",
            "messages": [{"role": "user", "content": "你好"}],
            "max_tokens": 64,
            "temperature": 0.3,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["model"] == "relay-a"
    assert payload["choices"][0]["message"]["content"] == "你好"
    assert payload["choices"][0]["finish_reason"] == "stop"
    assert payload["usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    }
    assert captured["kwargs"]["max_tokens"] == 64
    assert captured["kwargs"]["streaming"] is False
    assert captured["kwargs"]["timeout"] == pytest.approx(
        captured["kwargs"]["timeout"]
    )

    requests, events = await _usage_rows()
    assert len(requests) == 1
    assert requests[0].action == "openai_chat"
    assert requests[0].api_key_id == key_id
    assert requests[0].total_tokens == 15
    assert len(events) == 1
    assert events[0].call_point == "relay_openai"
    assert events[0].provider_key == "relay-a"
    assert events[0].stream is False

    async with SessionLocal() as session:
        stored = await session.get(ApiKey, key_id)
        assert stored is not None and stored.last_used_at is not None


async def test_openai_stream_and_usage(client: AsyncClient, monkeypatch) -> None:
    _, key, _ = await _seed(client)
    fake = FakeChat(_fake_reply(), _fake_chunks("你好"))
    captured = _use_fake_model(monkeypatch, fake)

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "relay-a",
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "你好"}],
        },
    )
    assert response.status_code == 200, response.text
    body = response.text
    assert "data: [DONE]" in body
    assert captured["kwargs"]["streaming"] is True
    frames = [
        line[len("data: "):]
        for line in body.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    parsed = [__import__("json").loads(item) for item in frames]
    assert parsed[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(
        item["choices"][0]["delta"].get("content") or ""
        for item in parsed
        if item["choices"]
    )
    assert text == "你好"
    assert any(item.get("usage") for item in parsed)
    assert any(
        item["choices"] and item["choices"][0]["finish_reason"] == "stop"
        for item in parsed
    )

    requests, events = await _usage_rows()
    assert len(requests) == 1 and requests[0].total_tokens == 15
    assert len(events) == 1 and events[0].stream is True


async def test_openai_stream_preserves_http_error_in_sse_body(client: AsyncClient, monkeypatch) -> None:
    from httpx import Request, Response
    from openai import BadRequestError

    _, key, _ = await _seed(client)
    message = "Input text data may contain inappropriate content."
    code = "data_inspection_failed"
    body = 'data: ' + json.dumps({"error": {"message": message, "code": code}}) + '\n\n'

    class FailedChat(FakeChat):
        async def astream(self, *args: Any, **kwargs: Any):
            raise BadRequestError(
                "Error code: 400",
                response=Response(400, request=Request("POST", "https://llm.example.com/v1")),
                body=body,
            )
            yield

    _use_fake_model(monkeypatch, FailedChat(_fake_reply()))
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "relay-a", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200, response.text
    [payload] = _sse_payloads(response.text.splitlines())
    assert payload["error"]["code"] == code
    assert payload["error"]["message"] == f"{message} [{code}]"


async def test_anthropic_non_stream_and_usage(
    client: AsyncClient, monkeypatch
) -> None:
    _, key, _ = await _seed(client)
    fake = FakeChat(_fake_reply())
    _use_fake_model(monkeypatch, fake)

    response = await client.post(
        "/v1/messages",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
        json={
            "model": "relay-a",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "你好"}],
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["type"] == "message"
    assert payload["content"][0] == {"type": "text", "text": "你好"}
    assert payload["stop_reason"] == "end_turn"
    assert payload["usage"] == {"input_tokens": 10, "output_tokens": 5}

    requests, events = await _usage_rows()
    assert requests[0].action == "anthropic_messages"
    assert events[0].call_point == "relay_anthropic"


async def test_openai_tool_calls(client: AsyncClient, monkeypatch) -> None:
    _, key, _ = await _seed(client)
    fake = FakeChat(
        _fake_reply(
            content="",
            tool_calls=[
                {"name": "get_weather", "args": {"city": "北京"}, "id": "call_1"}
            ],
        )
    )
    _use_fake_model(monkeypatch, fake)

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "relay-a",
            "messages": [{"role": "user", "content": "北京天气"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "查天气",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    message = response.json()["choices"][0]["message"]
    assert response.json()["choices"][0]["finish_reason"] == "tool_calls"
    assert message["tool_calls"][0]["function"]["name"] == "get_weather"
    assert __import__("json").loads(
        message["tool_calls"][0]["function"]["arguments"]
    ) == {"city": "北京"}
    assert fake.tools is not None


async def _create_workstation_key(client: AsyncClient, headers: dict[str, str]) -> tuple[str, str]:
    response = await client.post(
        "/api/api-keys",
        headers=headers,
        json={
            "name": "workstation-key",
            "allowed_operations": [],
            "allowed_agent_ids": [],
            "allowed_scenario_ids": [],
            "allowed_provider_keys": ["relay-a"],
            "workstation_enabled": True,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    return payload["key"], payload["id"]


# --- render: a truncated turn must never look like a complete tool call ---


async def _aiter(items):
    for item in items:
        yield item


def _sse_payloads(frames: list[str]) -> list[dict]:
    return [json.loads(frame[len("data: "):]) for frame in frames if frame.startswith("data: {")]


# --- reasoning passthrough, strict tool args, and reasoning control ---


def _relay_target(**overrides: Any):
    from app.services.model_proxy import RelayTarget

    values = dict(
        provider_key="relay-a",
        display_name="relay-a",
        provider_type="openai",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="k",
        model_name="qwen3",
        fixed_temperature=None,
        extra_body={},
        input_price_micro=0,
        output_price_micro=0,
        max_output_tokens=8192,
        vision_supported=False,
        vendor="dashscope",
        reasoning_level="medium",
        reasoning_style="qwen_thinking",
        can_control_reasoning=False,
    )
    values.update(overrides)
    return RelayTarget(**values)


# --- OpenAI Responses API relay (Codex) ---




async def _seed_embeddings(client, *, protocol="openai", limit=0):
    admin = await _login(client)
    await _create_provider(
        client,
        admin,
        "ocean-embed",
        extra={
            "model_type": "embedding",
            "embedding_protocol": protocol,
            "model_name": "actual-embed",
            "input_price": 1.0,
        },
    )
    key, key_id = await _create_key(client, admin, allowed=["ocean-embed"], daily_limit=limit)
    return {"Authorization": f"Bearer {key}"}, key_id


async def test_embeddings_relay_batch_and_quota(client, monkeypatch):
    headers, key_id = await _seed_embeddings(client, limit=6)

    def upstream(req):
        assert str(req.url) == "https://llm.example.com/v1/embeddings"
        assert req.headers["authorization"] == "Bearer sk-test-abcdefghijklmn"
        assert json.loads(req.content) == {
            "model": "actual-embed",
            "input": ["海洋", "记忆"],
            "dimensions": 2,
            "user": "ocean",
        }
        return httpx.Response(
            200,
            json={
                "data": [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}],
                "usage": {"prompt_tokens": 6, "total_tokens": 6},
            },
        )

    body = {"model": "ocean-embed", "input": ["海洋", "记忆"], "dimensions": 2, "user": "ocean"}
    async with AsyncClient(transport=httpx.MockTransport(upstream)) as remote:
        monkeypatch.setattr(embedding, "_CLIENT", remote)
        result = await client.post("/v1/embeddings", headers=headers, json=body)
        assert result.status_code == 200, result.text
        assert result.json() == {
            "object": "list",
            "model": "ocean-embed",
            "data": [
                {"index": 0, "object": "embedding", "embedding": [1, 0]},
                {"index": 1, "object": "embedding", "embedding": [0, 1]},
            ],
            "usage": {"prompt_tokens": 6, "total_tokens": 6},
        }
        blocked = await client.post("/v1/embeddings", headers=headers, json=body)
        assert blocked.status_code == 429, blocked.text
    requests, events = await _usage_rows()
    assert len(requests) == len(events) == 1
    assert requests[0].action == "openai_embeddings"
    assert requests[0].api_key_id == key_id
    assert requests[0].total_tokens == 6
    assert events[0].call_point == "relay_openai_embeddings"
    assert events[0].provider_key == "ocean-embed"
    assert events[0].amount_micro == 6
    assert events[0].status == "ok"


async def test_embeddings_permissions_catalog_and_input(client):
    admin, chat_key, _ = await _seed(client)
    headers, _ = await _seed_embeddings(client)
    models = await client.get("/v1/models", headers=headers)
    assert [(i["id"], i["model_type"]) for i in models.json()["data"]] == [("ocean-embed", "embedding")]
    anthropic = await client.get("/v1/models", headers={**headers, "anthropic-version": "2023-06-01"})
    assert anthropic.json()["data"] == []
    body = {"model": "ocean-embed", "input": "ocean"}
    assert (await client.post("/v1/embeddings", json=body)).status_code == 401
    chat = {"x-api-key": chat_key}
    denied = await client.post("/v1/embeddings", headers=chat, json=body)
    assert denied.status_code == 403
    wrong = await client.post("/v1/embeddings", headers=chat, json={**body, "model": "relay-a"})
    assert wrong.status_code == 404
    wrong = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "ocean-embed", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert wrong.status_code == 404
    for invalid in ([], "", ["   "], ["x", 1], [True], [[-1]], ["x"] * 129):
        result = await client.post("/v1/embeddings", headers=headers, json={**body, "input": invalid})
        assert result.status_code == 400, result.text
        assert "error" in result.json()
    mixed_key, _ = await _create_key(client, admin, allowed=["ocean-embed", "relay-a"])
    mixed = await client.get("/v1/models", headers={"x-api-key": mixed_key})
    assert {m["id"]: m["model_type"] for m in mixed.json()["data"]} == {
        "ocean-embed": "embedding",
        "relay-a": "task",
    }
    assert await _usage_rows() == ([], [])


async def test_embeddings_sdk_encoding_and_upstream_errors(client, monkeypatch):
    headers, _ = await _seed_embeddings(client)
    body = {"model": "ocean-embed", "encoding_format": "base64"}

    def upstream(req):
        value = json.loads(req.content)["input"]
        if value == "timeout":
            raise httpx.ReadTimeout("private info")
        if value == "bad":
            return httpx.Response(401, text="private info")
        if value == "malformed":
            return httpx.Response(200, json={"data": [{"embedding": ["oops"]}]})
        if value == ["one", "two"]:
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1]}] * 2})
        assert value in ("hello", [1, 2], [[1, 2]])
        return httpx.Response(200, json={"data": [{"embedding": [0.5, -0.25]}]})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as remote:
        monkeypatch.setattr(embedding, "_CLIENT", remote)
        for value in ("hello", [1, 2], [[1, 2]]):
            resp = await client.post("/v1/embeddings", headers=headers, json={**body, "input": value})
            assert resp.status_code == 200, resp.text
            raw = base64.b64decode(resp.json()["data"][0]["embedding"])
            assert struct.unpack("<2f", raw) == (0.5, -0.25)
        for value, status in (("timeout", 504), ("bad", 502), ("malformed", 502), (["one", "two"], 502)):
            resp = await client.post("/v1/embeddings", headers=headers, json={**body, "input": value})
            assert resp.status_code == status, resp.text
            assert "private info" not in resp.text
    _, events = await _usage_rows()
    assert sum(e.status == "error" for e in events) == 4


async def test_native_embeddings_batch_and_mid_batch_limit(client, monkeypatch):
    headers, _ = await _seed_embeddings(client, protocol="dashscope", limit=6)
    seen = []

    def upstream(req):
        assert req.url.path.endswith("/services/embeddings/multimodal-embedding/multimodal-embedding")
        text = json.loads(req.content)["input"]["contents"][0]["text"]
        seen.append(text)
        return httpx.Response(
            200,
            json={
                "output": {"embeddings": [{"embedding": [len(text), 1]}]},
                "usage": {"input_tokens": 2},
            },
        )

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as remote:
        monkeypatch.setattr(embedding, "_CLIENT", remote)
        body = {"model": "ocean-embed", "input": ["a", "bb"]}
        result = await client.post("/v1/embeddings", headers=headers, json=body)
        assert result.status_code == 200, result.text
        assert [r["index"] for r in result.json()["data"]] == [0, 1]
        assert result.json()["usage"]["total_tokens"] == 4
        blocked = await client.post("/v1/embeddings", headers=headers, json=body)
        assert blocked.status_code == 429
        assert seen == ["a", "bb", "a"]
    requests, events = await _usage_rows()
    assert len(requests) == 2 and len(events) == 3
    assert sum(r.total_tokens for r in requests) == 6
