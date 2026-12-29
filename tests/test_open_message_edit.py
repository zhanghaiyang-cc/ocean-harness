from __future__ import annotations

import asyncio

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
from app.models.end_user import EndUser
from app.models.session import Message
from app.services.chat import ChatService
from app.services.sessions import SessionRepository


async def _setup_key(client, headers, suffix: str):
    agent_id, scenario_id = await create_agent_and_scenario(client, headers, suffix)
    created = await create_key(
        client,
        headers,
        agent_ids=[agent_id],
        scenario_ids=[scenario_id],
        name=f"edit-{suffix}",
    )
    return agent_id, scenario_id, created


async def _seed_turn(
    agent_id: str,
    scenario_id: str,
    api_key_id: str,
    content: str,
    *,
    run_status: str = "aborted",
) -> tuple[str, int]:
    async with SessionLocal() as db:
        repo = SessionRepository(db)
        row = await repo.create(
            agent_id=agent_id,
            scenario_id=scenario_id,
            title=content[:50],
            api_key_id=api_key_id,
        )
        message = await repo.append_message(row.id, "user", content)
        await repo.create_run(
            session_id=row.id,
            user_message_id=message.id,
            scenario_id=scenario_id,
            request_id="req-aborted",
            status=run_status,
        )
        await db.commit()
        return row.id, message.id


async def _wait_run_done(client, headers, run_id: str) -> dict:
    snapshot: dict = {}
    for _ in range(80):
        response = await client.get(f"/open/v1/agent/runs/{run_id}", headers=headers)
        assert response.status_code == 200, response.text
        snapshot = response.json()
        if snapshot["status"] != "running":
            return snapshot
        await asyncio.sleep(0.05)
    return snapshot


async def test_replace_message_updates_in_place_and_reruns(monkeypatch) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "edit-ok")
        session_id, message_id = await _seed_turn(
            agent_id, scenario_id, created["id"], "旧内容"
        )
        response = await client.post(
            "/open/v1/agent/runs",
            headers=key_headers(created["key"]),
            json={
                "agentId": agent_id,
                "roleId": scenario_id,
                "userId": "u1",
                "message": "修改后的内容",
                "sessionId": session_id,
                "replaceMessageId": message_id,
            },
        )
        assert response.status_code == 200, response.text
        run_id = response.json()["runId"]
        assert response.json()["sessionId"] == session_id
        snapshot = await _wait_run_done(
            client, key_headers(created["key"]), run_id
        )
        assert snapshot["status"] == "done"

        listing = await client.get(
            f"/open/v1/sessions/{session_id}/messages",
            headers=key_headers(created["key"]),
        )
        assert listing.status_code == 200, listing.text
        items = listing.json()["items"]
        assert [item["role"] for item in items] == ["user", "assistant"]
        user = items[0]
        assert user["messageId"] == message_id
        assert user["content"] == "修改后的内容"
        assert user["runStatus"] == "done"
        assert items[1]["runStatus"] == ""

        async with SessionLocal() as db:
            count = (
                await db.execute(
                    select(func.count(Message.id)).where(
                        Message.session_id == session_id, Message.role == "user"
                    )
                )
            ).scalar_one()
            assert count == 1


async def test_replace_rejects_non_last_or_non_user_message(monkeypatch) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "edit-bad")
        session_id, user_message_id = await _seed_turn(
            agent_id, scenario_id, created["id"], "第一条"
        )
        async with SessionLocal() as db:
            repo = SessionRepository(db)
            assistant = await repo.append_message(session_id, "assistant", "已回复")
            await db.commit()
            assistant_id = assistant.id
        auth = key_headers(created["key"])
        base = {
            "agentId": agent_id,
            "roleId": scenario_id,
            "userId": "u1",
            "message": "改一下",
            "sessionId": session_id,
        }
        not_last = await client.post(
            "/open/v1/agent/runs", headers=auth, json={**base, "replaceMessageId": user_message_id}
        )
        assert not_last.status_code == 400
        assert "最后一条" in not_last.json()["detail"]

        not_user = await client.post(
            "/open/v1/agent/runs", headers=auth, json={**base, "replaceMessageId": assistant_id}
        )
        assert not_user.status_code == 400
        assert "用户消息" in not_user.json()["detail"]

        missing = await client.post(
            "/open/v1/agent/runs", headers=auth, json={**base, "replaceMessageId": 999999}
        )
        assert missing.status_code == 404

        no_session = await client.post(
            "/open/v1/agent/runs",
            headers=auth,
            json={**{k: v for k, v in base.items() if k != "sessionId"}, "replaceMessageId": user_message_id},
        )
        assert no_session.status_code == 400
        assert "replaceMessageId" in no_session.json()["detail"]


async def test_message_list_exposes_run_status(monkeypatch) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "edit-status")
        session_id, message_id = await _seed_turn(
            agent_id, scenario_id, created["id"], "被停止的消息"
        )
        listing = await client.get(
            f"/open/v1/sessions/{session_id}/messages",
            headers=key_headers(created["key"]),
        )
        assert listing.status_code == 200, listing.text
        items = listing.json()["items"]
        assert len(items) == 1
        assert items[0]["messageId"] == message_id
        assert items[0]["runStatus"] == "aborted"


async def test_chat_service_prepare_replaces_user_message_in_place(monkeypatch) -> None:
    async def fake_tokenize(_session, text, **_kwargs) -> str:
        return text

    monkeypatch.setattr("app.services.chat.vault_service.tokenize_text", fake_tokenize)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "edit-prep")
        session_id, message_id = await _seed_turn(
            agent_id, scenario_id, created["id"], "旧内容"
        )
        async with SessionLocal() as db:
            end_user = EndUser(id="eu-edit-prep")
            db.add(end_user)
            await db.flush()
            prepared = await ChatService(db).prepare(
                agent_id=agent_id,
                message="改好的内容",
                scenario_id=scenario_id,
                session_id=session_id,
                user_id=end_user.id,
                api_key_id=created["id"],
                replace_user_message_id=message_id,
            )
            await db.commit()
            assert prepared.user_message_id == message_id
            assert prepared.message == "改好的内容"
        async with SessionLocal() as db:
            message = await db.get(Message, message_id)
            assert message is not None
            assert message.content == "改好的内容"
            session_row = await SessionRepository(db).get(session_id)
            assert session_row.title == "改好的内容"
            user_count = (
                await db.execute(
                    select(func.count(Message.id)).where(
                        Message.session_id == session_id, Message.role == "user"
                    )
                )
            ).scalar_one()
            assert user_count == 1
