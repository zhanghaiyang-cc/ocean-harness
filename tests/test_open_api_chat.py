from __future__ import annotations

import json

from open_api_helpers import (
    StubChatService,
    api_client,
    create_agent_and_scenario,
    create_key,
    key_headers,
    login,
)
from sqlalchemy import func, select

from app.core.database import SessionLocal
from app.models.session import ChatSession, Message
from app.services.end_user_ids import external_user_id


def assert_camel(value) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            assert "_" not in key, key
            assert_camel(item)
    elif isinstance(value, list):
        for item in value:
            assert_camel(item)


async def _setup(client):
    headers = await login(client)
    agent_id, scenario_id = await create_agent_and_scenario(client, headers, "chat")
    created = await create_key(
        client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id]
    )
    return headers, agent_id, scenario_id, created


async def test_non_stream_chat_uses_key_scope(monkeypatch) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    async with api_client() as client:
        _headers, agent_id, scenario_id, created = await _setup(client)

        response = await client.post(
            "/open/v1/agent/chat",
            headers=key_headers(created["key"]),
            json={
                "agentId": agent_id,
                "roleId": scenario_id,
                "userId": "u1",
                "message": "你好",
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert set(data) == {
            "sessionId",
            "userId",
            "userCreated",
            "messageIds",
            "reply",
            "action",
            "segments",
            "durationMs",
            "requestId",
            "usage",
        }
        assert data["userId"] == "u1"
        assert data["reply"] == "你好"
        assert_camel(data)

        async with SessionLocal() as db:
            chat = await db.get(ChatSession, data["sessionId"])
            assert chat is not None
            assert chat.api_key_id == created["id"]
            assert chat.user_id == external_user_id(created["id"], "u1")


async def test_chat_continuation_and_cross_key_isolation(monkeypatch) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    async with api_client() as client:
        _headers, agent_id, scenario_id, created = await _setup(client)
        payload = {
            "agentId": agent_id,
            "roleId": scenario_id,
            "userId": "u1",
            "message": "你好",
        }

        first = await client.post(
            "/open/v1/agent/chat",
            headers=key_headers(created["key"]),
            json=payload,
        )
        assert first.status_code == 200, first.text
        session_id = first.json()["sessionId"]

        second = await client.post(
            "/open/v1/agent/chat",
            headers=key_headers(created["key"]),
            json={**payload, "sessionId": session_id},
        )
        assert second.status_code == 200, second.text
        assert second.json()["sessionId"] == session_id

        async with SessionLocal() as db:
            count = (
                await db.execute(
                    select(func.count(Message.id)).where(
                        Message.session_id == session_id
                    )
                )
            ).scalar_one()
            assert count == 4

        other = await create_key(
            client,
            await login(client),
            agent_ids=[agent_id],
            scenario_ids=[scenario_id],
            name="other-key",
        )
        denied = await client.post(
            "/open/v1/agent/chat",
            headers=key_headers(other["key"]),
            json={**payload, "sessionId": session_id},
        )
        assert denied.status_code == 404
        assert denied.json()["detail"] == "session not found"


async def test_message_over_limit_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    async with api_client() as client:
        _headers, agent_id, scenario_id, created = await _setup(client)
        response = await client.post(
            "/open/v1/agent/chat",
            headers=key_headers(created["key"]),
            json={
                "agentId": agent_id,
                "roleId": scenario_id,
                "userId": "u1",
                "message": "好" * 4001,
            },
        )
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert isinstance(detail, str)
        assert "4000" in detail


async def test_sse_events_are_ordered_and_camel_case(monkeypatch) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    async with api_client() as client:
        _headers, agent_id, scenario_id, created = await _setup(client)
        events: list[tuple[str, dict]] = []
        async with client.stream(
            "POST",
            "/open/v1/agent/chat/stream",
            headers=key_headers(created["key"]),
            json={
                "agentId": agent_id,
                "roleId": scenario_id,
                "userId": "u1",
                "message": "你好",
            },
        ) as response:
            assert response.status_code == 200
            current = ""
            async for line in response.aiter_lines():
                if line.startswith("event: "):
                    current = line[len("event: ") :]
                elif line.startswith("data: "):
                    events.append((current, json.loads(line[len("data: ") :])))

        names = [name for name, _ in events]
        assert names[0] == "run"
        assert "status" in names
        assert names[-1] == "done"
        assert "delta" in names
        assert "step" not in names
        for _name, data in events:
            assert_camel(data)
        assert events[0][1]["runId"]
        assert events[-1][1]["userId"] == "u1"
        assert events[-1][1]["sessionId"]


