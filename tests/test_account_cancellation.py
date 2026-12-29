from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from open_api_helpers import (
    ALL_OPERATIONS,
    create_agent_and_scenario,
    login,
)
from sqlalchemy import select
from test_account_overrides import (
    StubChatService,
    _auth,
    _create_default_key,
    _seed_account,
    _set_scope,
)

from app.core.config import settings
from app.core.database import SessionLocal
from app.main import app
from app.models.base import utcnow
from app.models.end_user import EndUser, EndUserMemory
from app.models.end_user_account import EndUserAccount
from app.models.end_user_cancellation import EndUserCancellation
from app.models.scheduled_task import ScheduledTask, ScheduledTaskDraft
from app.models.session import ChatSession
from app.services import end_user_accounts as accounts
from app.services.account_cancellation import shanghai_date


@pytest.fixture
async def client(monkeypatch):
    from app.services.auth import AuthService

    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    monkeypatch.setattr(settings, "account_email_code_cooldown_seconds", 0)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


@pytest.fixture
def captured_codes(monkeypatch):
    codes: dict[str, str] = {}

    async def fake_deliver(email, scene, code, audit_hint):
        codes[scene] = code

    monkeypatch.setattr(accounts, "_deliver_code", fake_deliver)
    return codes


async def _seed_user_data(user_id: str, agent_id: str, scenario_id: str) -> None:
    async with SessionLocal() as db:
        session = ChatSession(
            id="sess-cancel-1",
            agent_id=agent_id,
            scenario_id=scenario_id,
            user_id=user_id,
            title="old session",
        )
        db.add(session)
        db.add(
            EndUserMemory(
                user_id=user_id,
                content="old memory",
                status="active",
                scope="app",
            )
        )
        db.add(
            ScheduledTask(
                id="task-cancel-1",
                end_user_id=user_id,
                api_key_id="",
                creator_end_user_id=user_id,
                agent_id=agent_id,
                scenario_id=scenario_id,
                name="old task",
                task_type="agent",
                instruction="hello",
                repeat_type="once",
                repeat_params_json={},
                status="enabled",
            )
        )
        db.add(
            ScheduledTaskDraft(
                end_user_id=user_id,
                api_key_id="",
                agent_id=agent_id,
                scenario_id=scenario_id,
                source_session_id="sess-cancel-1",
                payload_json={},
                payload_hash="h",
                status="pending",
                expires_at=utcnow(),
            )
        )
        await db.commit()


async def test_cancel_account_flow_and_isolation(
    client: AsyncClient, captured_codes, monkeypatch
) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    headers = await login(client)
    agent, scenario = await create_agent_and_scenario(client, headers, "cancel-a")
    key = await _create_default_key(
        client,
        headers,
        agent_ids=[agent],
        scenario_ids=[scenario],
        operations=ALL_OPERATIONS,
        workstation_enabled=True,
    )
    monkeypatch.setattr(settings, "account_default_api_key", key["key"])
    user_id, token = await _seed_account("app")
    email = f"{user_id}@test.local"
    auth = _auth(token)
    await _seed_user_data(user_id, agent, scenario)
    await _set_scope(
        client,
        headers,
        user_id,
        {
            "allowed_agent_ids": [agent],
            "allowed_scenario_ids": [scenario],
        },
    )
    ok = await client.get("/open/v1/agents", headers=auth)
    assert ok.status_code == 200, ok.text

    # scene must be authenticated and cannot be triggered anonymously
    anon = await client.post(
        "/account/v1/auth/code", json={"email": email, "scene": "cancel_account"}
    )
    assert anon.status_code == 400
    sent = await client.post("/account/v1/auth/cancel/code", headers=auth)
    assert sent.status_code == 200, sent.text
    assert captured_codes.get("cancel_account")

    wrong = await client.post(
        "/account/v1/auth/cancel", headers=auth, json={"code": "000000"}
    )
    assert wrong.status_code == 400
    cancelled = await client.post(
        "/account/v1/auth/cancel",
        headers=auth,
        json={"code": captured_codes["cancel_account"]},
    )
    assert cancelled.status_code == 200, cancelled.text

    async with SessionLocal() as db:
        account = await db.get(EndUserAccount, user_id)
        user = await db.get(EndUser, user_id)
        record = (
            await db.execute(
                select(EndUserCancellation).where(
                    EndUserCancellation.user_id == user_id
                )
            )
        ).scalar_one()
        session = await db.get(ChatSession, "sess-cancel-1")
        memory = (
            await db.execute(
                select(EndUserMemory).where(EndUserMemory.user_id == user_id)
            )
        ).scalars().first()
        task = await db.get(ScheduledTask, "task-cancel-1")
        draft = (
            await db.execute(
                select(ScheduledTaskDraft).where(
                    ScheduledTaskDraft.end_user_id == user_id
                )
            )
        ).scalars().first()
        assert account.status == "cancelled"
        assert account.cancelled_at is not None
        assert account.email is None and account.phone is None
        assert account.password_hash == ""
        assert account.allowed_agent_ids == []
        assert account.allowed_scenario_ids == []
        assert account.allowed_provider_keys == []
        assert user is not None and user.deleted_at is not None
        assert user.basic_info is None and user.profile == ""
        assert record.original_email == email
        assert record.cancel_date == shanghai_date(utcnow())
        assert session.status == "deleted"
        assert memory.status == "deleted"
        assert task.status == "cancelled"
        assert draft.status == "cancelled"

    responses = [
        await client.get("/open/v1/agents", headers=auth),
        await client.get(f"/open/v1/agents/{agent}/roles", headers=auth),
        await client.post(
            "/open/v1/agent/chat",
            headers=auth,
            json={
                "agentId": agent,
                "roleId": scenario,
                "userId": user_id,
                "message": "你好",
            },
        ),
        await client.get("/v1/models", headers=auth),
        await client.get("/account/v1/auth/me", headers=auth),
        await client.post("/account/v1/auth/cancel/code", headers=auth),
        await client.post(
            "/account/v1/auth/login",
            json={"account": email, "password": "pw-123456", "client": "web"},
        ),
        await client.post(
            "/account/v1/device/login",
            json={"account": email, "password": "pw-123456", "client": "app"},
        ),
    ]
    for response in responses:
        assert response.status_code == 403, response.text
        assert "当前账号不存在" in response.text

    fetched = await client.get(f"/api/users/{user_id}", headers=headers)
    assert fetched.status_code == 200, fetched.text
    account_out = fetched.json()["account"]
    assert account_out["status"] == "cancelled"
    assert account_out["original_email"] == email
    assert account_out["cancelled_at"]
    assert (await client.post(f"/api/users/{user_id}/ban", headers=headers)).status_code == 409
    assert (await client.post(f"/api/users/{user_id}/unban", headers=headers)).status_code == 409

    # re-register same email -> brand new user id, isolated old data
    re_sent = await client.post(
        "/account/v1/auth/code", json={"email": email, "scene": "register"}
    )
    assert re_sent.status_code == 200, re_sent.text
    registered = await client.post(
        "/account/v1/auth/register",
        json={
            "email": email,
            "code": captured_codes["register"],
            "password": "NewPassw0rd",
            "nickname": "newbie",
            "client": "web",
        },
    )
    assert registered.status_code == 200, registered.text
    new_user_id = registered.json()["user"]["userId"]
    assert new_user_id != user_id
    new_auth = _auth(registered.json()["accessToken"])
    assert (
        await client.get("/account/v1/auth/me", headers=new_auth)
    ).status_code == 200

    async with SessionLocal() as db:
        old_sessions = (
            await db.execute(
                select(ChatSession).where(ChatSession.user_id == user_id)
            )
        ).scalars().all()
        new_sessions = (
            await db.execute(
                select(ChatSession).where(ChatSession.user_id == new_user_id)
            )
        ).scalars().all()
        assert len(old_sessions) == 1 and old_sessions[0].status == "deleted"
        assert new_sessions == []

    # same-day second cancel is blocked
    sent2 = await client.post("/account/v1/auth/cancel/code", headers=new_auth)
    assert sent2.status_code == 200, sent2.text
    second = await client.post(
        "/account/v1/auth/cancel",
        headers=new_auth,
        json={"code": captured_codes["cancel_account"]},
    )
    assert second.status_code == 409
    assert "一天内不能重复注销账户，请次日再尝试" in second.text

    # simulate next day: allow a second cancellation, then block registration
    async with SessionLocal() as db:
        record = (
            await db.execute(
                select(EndUserCancellation).where(
                    EndUserCancellation.user_id == user_id
                )
            )
        ).scalar_one()
        record.cancel_date = "20000101"
        await db.commit()
    sent3 = await client.post("/account/v1/auth/cancel/code", headers=new_auth)
    assert sent3.status_code == 200, sent3.text
    third = await client.post(
        "/account/v1/auth/cancel",
        headers=new_auth,
        json={"code": captured_codes["cancel_account"]},
    )
    assert third.status_code == 200, third.text
    blocked_code = await client.post(
        "/account/v1/auth/code", json={"email": email, "scene": "register"}
    )
    assert blocked_code.status_code == 409
    assert "该邮箱已注销多个账号" in blocked_code.text
    blocked_register = await client.post(
        "/account/v1/auth/register",
        json={
            "email": email,
            "code": "123456",
            "password": "AnotherPass1",
            "client": "web",
        },
    )
    assert blocked_register.status_code == 409
    assert "该邮箱已注销多个账号" in blocked_register.text


async def test_disabled_account_message_stays_banned(
    client: AsyncClient, monkeypatch
) -> None:
    headers = await login(client)
    agent, scenario = await create_agent_and_scenario(client, headers, "ban-msg")
    key = await _create_default_key(
        client,
        headers,
        agent_ids=[agent],
        scenario_ids=[scenario],
        operations=ALL_OPERATIONS,
    )
    monkeypatch.setattr(settings, "account_default_api_key", key["key"])
    user_id, token = await _seed_account("app")
    banned = await client.post(f"/api/users/{user_id}/ban", headers=headers)
    assert banned.status_code == 200, banned.text
    response = await client.get("/open/v1/agents", headers=_auth(token))
    assert response.status_code == 403
    assert "当前账号已封禁" in response.text
