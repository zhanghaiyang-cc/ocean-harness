from __future__ import annotations

import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessageChunk

from app.core.database import SessionLocal
from app.main import app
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
    base_url: str = "https://llm.example.com/v1",
    model_name: str = "gpt-4o-mini",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "provider_key": key,
        "base_url": base_url,
        "model_name": model_name,
        "api_key": "sk-test-abcdefghijklmn",
        "relay_enabled": True,
    }
    if extra:
        body.update(extra)
    response = await client.post("/api/llm/providers", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def test_toggle_status_and_relay_rules(client: AsyncClient) -> None:
    headers = await _login(client)
    provider = await _create_provider(client, headers, "main")
    assert provider["is_active"] is True
    assert provider["relay_enabled"] is True

    disabled = await client.post(
        f"/api/llm/providers/{provider['id']}/toggle",
        headers=headers,
        json={"is_active": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["is_active"] is False
    assert disabled.json()["relay_enabled"] is False

    relay_on = await client.post(
        f"/api/llm/providers/{provider['id']}/toggle",
        headers=headers,
        json={"relay_enabled": True},
    )
    assert relay_on.status_code == 200, relay_on.text
    assert relay_on.json()["is_active"] is True
    assert relay_on.json()["relay_enabled"] is True

    relay_off = await client.post(
        f"/api/llm/providers/{provider['id']}/toggle",
        headers=headers,
        json={"relay_enabled": False},
    )
    assert relay_off.status_code == 200, relay_off.text
    assert relay_off.json()["is_active"] is True
    assert relay_off.json()["relay_enabled"] is False

    embedding = await _create_provider(
        client,
        headers,
        "embedder",
        extra={
            "model_type": "embedding",
            "embedding_modality": "text",
            "embedding_protocol": "openai",
            "relay_enabled": False,
        },
    )
    enabled = await client.post(
        f"/api/llm/providers/{embedding['id']}/toggle",
        headers=headers,
        json={"relay_enabled": True},
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["relay_enabled"] is True

    specialized = await _create_provider(
        client,
        headers,
        "reranker",
        extra={"model_type": "specialized", "model_task": "rerank", "relay_enabled": False},
    )
    rejected = await client.post(
        f"/api/llm/providers/{specialized['id']}/toggle",
        headers=headers,
        json={"relay_enabled": True},
    )
    assert rejected.status_code == 400, rejected.text
    assert "仅文本模型和向量模型支持转发" in rejected.text


async def test_delete_requires_inactive(client: AsyncClient) -> None:
    headers = await _login(client)
    provider = await _create_provider(client, headers, "main")

    blocked = await client.delete(
        f"/api/llm/providers/{provider['id']}", headers=headers
    )
    assert blocked.status_code == 409, blocked.text
    assert "当前模型使用中" in blocked.text

    await client.post(
        f"/api/llm/providers/{provider['id']}/toggle",
        headers=headers,
        json={"is_active": False},
    )
    removed = await client.delete(
        f"/api/llm/providers/{provider['id']}", headers=headers
    )
    assert removed.status_code == 200, removed.text


async def test_debug_chat_streams_thinking_and_overrides(
    client: AsyncClient, monkeypatch
) -> None:
    headers = await _login(client)
    provider = await _create_provider(
        client,
        headers,
        "deepseek",
        base_url="https://api.deepseek.com/v1",
        model_name="deepseek-chat",
    )
    captured: dict[str, Any] = {}

    class FakeStream:
        def astream(self, messages):
            captured["messages"] = messages

            async def _gen():
                yield AIMessageChunk(
                    content="", additional_kwargs={"reasoning_content": "先想一下"}
                )
                yield AIMessageChunk(content="你好")
                yield AIMessageChunk(
                    content="！",
                    usage_metadata={
                        "input_tokens": 3,
                        "output_tokens": 2,
                        "total_tokens": 5,
                    },
                )

            return _gen()

    def _fake_direct(**kwargs: Any):
        captured["kwargs"] = kwargs
        return FakeStream()

    monkeypatch.setattr("app.services.llm_debug.get_direct_chat_model", _fake_direct)

    raw = ""
    async with client.stream(
        "POST",
        f"/api/llm/providers/{provider['id']}/debug-chat",
        headers=headers,
        json={
            "messages": [
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "你好"},
            ],
            "model_name": "deepseek-reasoner",
            "temperature": 0.7,
            "max_tokens": 128,
            "reasoning_level": "high",
        },
    ) as response:
        assert response.status_code == 200, response.text
        async for chunk in response.aiter_text():
            raw += chunk

    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw.strip().split("\n\n"):
        event = ""
        data = ""
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        if event and data:
            events.append((event, json.loads(data)))
    names = [name for name, _ in events]
    assert "thinking" in names and "delta" in names and "done" in names
    thinking = next(data for name, data in events if name == "thinking")
    assert thinking["text"] == "先想一下"
    deltas = [data["text"] for name, data in events if name == "delta"]
    assert "".join(deltas) == "你好！"
    done = next(data for name, data in events if name == "done")
    assert done["content"] == "你好！"
    assert done["thinking"] == "先想一下"
    assert done["input_tokens"] == 3
    assert done["output_tokens"] == 2
    assert done["model"] == "deepseek-reasoner"

    kwargs = captured["kwargs"]
    assert kwargs["model"] == "deepseek-reasoner"
    assert kwargs["fixed_temperature"] == 0.7
    assert kwargs["max_tokens"] == 128
    assert kwargs["streaming"] is True
    assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}
    roles = [type(message).__name__ for message in captured["messages"]]
    assert roles == ["SystemMessage", "HumanMessage"]


async def test_debug_chat_rejects_non_task_and_empty_messages(
    client: AsyncClient,
) -> None:
    headers = await _login(client)
    embedding = await _create_provider(
        client,
        headers,
        "embedder",
        extra={
            "model_type": "embedding",
            "embedding_modality": "text",
            "embedding_protocol": "openai",
            "relay_enabled": False,
        },
    )
    rejected = await client.post(
        f"/api/llm/providers/{embedding['id']}/debug-chat",
        headers=headers,
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert rejected.status_code == 400, rejected.text
    assert "仅文本模型支持对话调试" in rejected.text

    provider = await _create_provider(client, headers, "main")
    empty = await client.post(
        f"/api/llm/providers/{provider['id']}/debug-chat",
        headers=headers,
        json={"messages": [{"role": "user", "content": "   "}]},
    )
    assert empty.status_code == 400, empty.text
    bad_level = await client.post(
        f"/api/llm/providers/{provider['id']}/debug-chat",
        headers=headers,
        json={
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_level": "extreme",
        },
    )
    assert bad_level.status_code == 400, bad_level.text
