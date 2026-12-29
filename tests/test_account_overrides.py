from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, AIMessageChunk

from open_api_helpers import (
    ALL_OPERATIONS,
    StubChatService,
    api_client,
    create_agent_and_scenario,
    key_headers,
    login,
)

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.llm import MeteredChatModel
from app.core.security import hash_password
from app.main import app
from app.models.base import utcnow
from app.models.end_user import EndUser
from app.models.end_user_account import EndUserAccount
from app.services import end_user_accounts as accounts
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


async def _seed_account(client: str) -> tuple[str, str]:
    async with SessionLocal() as db:
        user = EndUser(id=accounts.new_internal_id())
        db.add(user)
        await db.flush()
        now = utcnow()
        db.add(
            EndUserAccount(
                user_id=user.id,
                nickname="tester",
                email=f"{user.id}@test.local",
                email_verified_at=now,
                password_hash=hash_password("pw-123456"),
                password_changed_at=now,
                last_login_at=now,
            )
        )
        plain, _token = await accounts.issue_token(db, user_id=user.id, client=client)
        await db.commit()
        return user.id, plain


async def _create_provider(
    client: AsyncClient, headers: dict[str, str], key: str, *, relay: bool = True
) -> dict[str, Any]:
    response = await client.post(
        "/api/llm/providers",
        headers=headers,
        json={
            "provider_key": key,
            "display_name": f"Model {key}",
            "base_url": "https://llm.example.com/v1",
            "model_name": "gpt-4o-mini",
            "api_key": "sk-test-abcdefghijklmn",
            "relay_enabled": relay,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _create_default_key(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    agent_ids: list[str] | None = None,
    scenario_ids: list[str] | None = None,
    provider_keys: list[str] | None = None,
    operations: list[str] | None = None,
    workstation_enabled: bool = True,
) -> dict[str, Any]:
    response = await client.post(
        "/api/api-keys",
        headers=headers,
        json={
            "name": "account-default-key",
            "allowed_operations": operations or [],
            "allowed_agent_ids": agent_ids or [],
            "allowed_scenario_ids": scenario_ids or [],
            "allowed_provider_keys": provider_keys or [],
            "workstation_enabled": workstation_enabled,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _set_scope(
    client: AsyncClient,
    headers: dict[str, str],
    user_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    response = await client.put(
        f"/api/users/{user_id}", headers=headers, json=payload
    )
    assert response.status_code == 200, response.text
    return response.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class FakeChat:
    def __init__(self, reply: AIMessage):
        self.reply = reply

    async def ainvoke(self, *args: Any, **kwargs: Any) -> AIMessage:
        return self.reply

    def astream(self, *args: Any, **kwargs: Any):
        async def _gen():
            yield AIMessageChunk(
                content=self.reply.content,
                usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            )

        return _gen()

    def bind_tools(self, tools: Any, **kwargs: Any) -> "FakeChat":
        return self


def _use_fake_model(monkeypatch) -> None:
    reply = AIMessage(
        content="你好",
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )
    fake = FakeChat(reply)

    def _fake_direct(**kwargs: Any):
        return MeteredChatModel(fake, kwargs.get("meta"))

    monkeypatch.setattr(
        "app.services.model_proxy.get_direct_chat_model", _fake_direct
    )


async def test_admin_account_scope_update_and_validation(client: AsyncClient) -> None:
    headers = await login(client)
    agent_a, scenario_a = await create_agent_and_scenario(client, headers, "scope-a")
    agent_b, scenario_b = await create_agent_and_scenario(client, headers, "scope-b")
    await _create_provider(client, headers, "scope-model-a")
    await _create_provider(client, headers, "scope-model-b")
    await _create_provider(client, headers, "scope-model-off", relay=False)
    user_id, _ = await _seed_account("app")

    body = await _set_scope(
        client,
        headers,
        user_id,
        {
            "allowed_agent_ids": [agent_b],
            "allowed_scenario_ids": [scenario_b],
            "allowed_provider_keys": ["scope-model-b"],
        },
    )
    account = body["account"]
    assert account["allowed_agent_ids"] == [agent_b]
    assert account["allowed_scenario_ids"] == [scenario_b]
    assert account["allowed_provider_keys"] == ["scope-model-b"]

    fetched = await client.get(f"/api/users/{user_id}", headers=headers)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["account"]["allowed_agent_ids"] == [agent_b]

    # explicit null clears back to inherit only for that field
    cleared = await _set_scope(
        client,
        headers,
        user_id,
        {"allowed_agent_ids": None, "allowed_provider_keys": []},
    )
    account = cleared["account"]
    assert account["allowed_agent_ids"] is None
    assert account["allowed_provider_keys"] == []
    assert account["allowed_scenario_ids"] == [scenario_b]

    for invalid in (
        {"allowed_agent_ids": ["missing-agent"]},
        {"allowed_scenario_ids": ["missing-scenario"]},
        {"allowed_provider_keys": ["missing-model"]},
        {"allowed_provider_keys": ["scope-model-off"]},
    ):
        response = await client.put(
            f"/api/users/{user_id}", headers=headers, json=invalid
        )
        assert response.status_code == 400, response.text

    created = await client.post(
        "/api/users", headers=headers, json={"basic_info": {"name": "no-account"}}
    )
    assert created.status_code == 200, created.text
    no_account_id = created.json()["id"]
    rejected = await client.put(
        f"/api/users/{no_account_id}",
        headers=headers,
        json={"allowed_agent_ids": [agent_a]},
    )
    assert rejected.status_code == 400
    assert "登录账号" in rejected.json()["detail"]


async def test_admin_user_detail_exposes_inherited_agent_ids(
    client: AsyncClient,
) -> None:
    headers = await login(client)
    agent_a, _ = await create_agent_and_scenario(client, headers, "inherit-a")
    user_id, _ = await _seed_account("app")
    ensured = await client.post("/api/account-default-key/ensure", headers=headers)
    assert ensured.status_code == 200, ensured.text
    key_id = ensured.json()["id"]
    updated = await client.put(
        f"/api/api-keys/{key_id}",
        headers=headers,
        json={"allowed_agent_ids": [agent_a]},
    )
    assert updated.status_code == 200, updated.text

    fetched = await client.get(f"/api/users/{user_id}", headers=headers)
    assert fetched.status_code == 200, fetched.text
    account = fetched.json()["account"]
    assert account["allowed_agent_ids"] is None
    assert account["inherited_agent_ids"] == [agent_a]

    custom = await _set_scope(
        client, headers, user_id, {"allowed_agent_ids": [agent_a]}
    )
    assert custom["account"]["inherited_agent_ids"] == [agent_a]

    no_account = await client.post(
        "/api/users", headers=headers, json={"basic_info": {"name": "no-account"}}
    )
    assert no_account.status_code == 200, no_account.text
    assert no_account.json()["account"] is None


async def test_open_api_account_override_agents_and_scenarios(
    client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    headers = await login(client)
    agent_a, scenario_a = await create_agent_and_scenario(client, headers, "ov-a")
    agent_b, scenario_b = await create_agent_and_scenario(client, headers, "ov-b")
    key = await _create_default_key(
        client,
        headers,
        agent_ids=[agent_a],
        scenario_ids=[scenario_a],
        operations=ALL_OPERATIONS,
    )
    monkeypatch.setattr(settings, "account_default_api_key", key["key"])
    user_id, token = await _seed_account("app")
    auth = _auth(token)

    listing = await client.get("/open/v1/agents", headers=auth)
    assert listing.status_code == 200, listing.text
    assert [item["agentId"] for item in listing.json()["items"]] == [agent_a]
    blocked_agent = await client.get(
        f"/open/v1/agents/{agent_b}/roles", headers=auth
    )
    assert blocked_agent.status_code == 403

    await _set_scope(
        client,
        headers,
        user_id,
        {
            "allowed_agent_ids": [agent_b],
            "allowed_scenario_ids": [scenario_b],
        },
    )
    listing = await client.get("/open/v1/agents", headers=auth)
    assert [item["agentId"] for item in listing.json()["items"]] == [agent_b]
    roles = await client.get(f"/open/v1/agents/{agent_b}/roles", headers=auth)
    assert roles.status_code == 200, roles.text
    assert [item["roleId"] for item in roles.json()["items"]] == [scenario_b]
    # raw key calls never inherit account overrides
    key_listing = await client.get(
        "/open/v1/agents", headers=key_headers(key["key"])
    )
    assert [item["agentId"] for item in key_listing.json()["items"]] == [agent_a]

    chat_ok = await client.post(
        "/open/v1/agent/chat",
        headers=auth,
        json={
            "agentId": agent_b,
            "roleId": scenario_b,
            "userId": user_id,
            "message": "你好",
        },
    )
    assert chat_ok.status_code == 200, chat_ok.text

    await _set_scope(client, headers, user_id, {"allowed_scenario_ids": []})
    roles = await client.get(f"/open/v1/agents/{agent_b}/roles", headers=auth)
    assert roles.status_code == 200
    assert roles.json()["items"] == []
    chat_denied = await client.post(
        "/open/v1/agent/chat",
        headers=auth,
        json={
            "agentId": agent_b,
            "roleId": scenario_b,
            "userId": user_id,
            "message": "你好",
        },
    )
    assert chat_denied.status_code == 403

    await _set_scope(client, headers, user_id, {"allowed_agent_ids": []})
    listing = await client.get("/open/v1/agents", headers=auth)
    assert listing.status_code == 200
    assert listing.json()["items"] == []

    await _set_scope(
        client,
        headers,
        user_id,
        {"allowed_agent_ids": None, "allowed_scenario_ids": None},
    )
    listing = await client.get("/open/v1/agents", headers=auth)
    assert [item["agentId"] for item in listing.json()["items"]] == [agent_a]
    chat_fallback = await client.post(
        "/open/v1/agent/chat",
        headers=auth,
        json={
            "agentId": agent_a,
            "roleId": scenario_a,
            "userId": user_id,
            "message": "你好",
        },
    )
    assert chat_fallback.status_code == 200, chat_fallback.text


async def test_relay_account_override_models(
    client: AsyncClient, monkeypatch
) -> None:
    headers = await login(client)
    await _create_provider(client, headers, "acc-relay-a")
    await _create_provider(client, headers, "acc-relay-b")
    key = await _create_default_key(
        client,
        headers,
        provider_keys=["acc-relay-a"],
        workstation_enabled=True,
    )
    monkeypatch.setattr(settings, "account_default_api_key", key["key"])
    _use_fake_model(monkeypatch)
    user_id, token = await _seed_account("workstation")
    auth = _auth(token)

    models = await client.get("/v1/models", headers=auth)
    assert models.status_code == 200, models.text
    assert [item["id"] for item in models.json()["data"]] == ["acc-relay-a"]

    await _set_scope(client, headers, user_id, {"allowed_provider_keys": ["acc-relay-b"]})
    models = await client.get("/v1/models", headers=auth)
    assert [item["id"] for item in models.json()["data"]] == ["acc-relay-b"]

    chat = await client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"model": "acc-relay-b", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert chat.status_code == 200, chat.text
    denied = await client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"model": "acc-relay-a", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert denied.status_code == 403

    raw_models = await client.get("/v1/models", headers=key_headers(key["key"]))
    assert [item["id"] for item in raw_models.json()["data"]] == ["acc-relay-a"]

    await _set_scope(client, headers, user_id, {"allowed_provider_keys": []})
    models = await client.get("/v1/models", headers=auth)
    assert models.status_code == 403
    chat_denied = await client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"model": "acc-relay-b", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert chat_denied.status_code == 403

    await _set_scope(client, headers, user_id, {"allowed_provider_keys": None})
    models = await client.get("/v1/models", headers=auth)
    assert [item["id"] for item in models.json()["data"]] == ["acc-relay-a"]
    me = await client.get("/v1/me", headers=auth)
    assert me.status_code == 200, me.text
    assert me.json()["userId"] == user_id


async def test_provider_rename_and_delete_update_account_override(
    client: AsyncClient,
) -> None:
    headers = await login(client)
    provider_a = await _create_provider(client, headers, "rename-acc-a")
    provider_b = await _create_provider(client, headers, "rename-acc-b")
    user_id, _ = await _seed_account("app")
    await _set_scope(
        client,
        headers,
        user_id,
        {"allowed_provider_keys": ["rename-acc-a", "rename-acc-b"]},
    )

    renamed = await client.put(
        f"/api/llm/providers/{provider_a['id']}",
        headers=headers,
        json={"provider_key": "rename-acc-a2"},
    )
    assert renamed.status_code == 200, renamed.text
    fetched = await client.get(f"/api/users/{user_id}", headers=headers)
    assert fetched.json()["account"]["allowed_provider_keys"] == [
        "rename-acc-a2",
        "rename-acc-b",
    ]

    stopped = await client.post(
        f"/api/llm/providers/{provider_a['id']}/toggle",
        headers=headers,
        json={"is_active": False},
    )
    assert stopped.status_code == 200, stopped.text
    deleted = await client.delete(
        f"/api/llm/providers/{provider_a['id']}", headers=headers
    )
    assert deleted.status_code == 200, deleted.text
    fetched = await client.get(f"/api/users/{user_id}", headers=headers)
    assert fetched.json()["account"]["allowed_provider_keys"] == ["rename-acc-b"]

    stopped_b = await client.post(
        f"/api/llm/providers/{provider_b['id']}/toggle",
        headers=headers,
        json={"is_active": False},
    )
    assert stopped_b.status_code == 200, stopped_b.text
    await client.delete(f"/api/llm/providers/{provider_b['id']}", headers=headers)
    fetched = await client.get(f"/api/users/{user_id}", headers=headers)
    # an explicit list must stay [] (deny all) instead of flipping to inherit
    assert fetched.json()["account"]["allowed_provider_keys"] == []


async def test_ban_account_blocks_all_access_with_message(
    client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr("app.api.open.routes_chat.ChatService", StubChatService)
    headers = await login(client)
    agent, scenario = await create_agent_and_scenario(client, headers, "ban-a")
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
    auth = _auth(token)
    before = await client.get("/open/v1/agents", headers=auth)
    assert before.status_code == 200, before.text

    banned = await client.post(f"/api/users/{user_id}/ban", headers=headers)
    assert banned.status_code == 200, banned.text
    fetched = await client.get(f"/api/users/{user_id}", headers=headers)
    assert fetched.json()["account"]["status"] == "disabled"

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
        await client.post(
            "/account/v1/auth/login",
            json={
                "account": f"{user_id}@test.local",
                "password": "pw-123456",
                "client": "web",
            },
        ),
    ]
    for response in responses:
        assert response.status_code == 403, response.text
        assert "当前账号已封禁" in response.text

    unbanned = await client.post(f"/api/users/{user_id}/unban", headers=headers)
    assert unbanned.status_code == 200, unbanned.text
    old_token = await client.get("/open/v1/agents", headers=auth)
    assert old_token.status_code == 401
    relogin = await client.post(
        "/account/v1/auth/login",
        json={
            "account": f"{user_id}@test.local",
            "password": "pw-123456",
            "client": "web",
        },
    )
    assert relogin.status_code == 200, relogin.text

    created = await client.post(
        "/api/users", headers=headers, json={"basic_info": {"name": "no-account"}}
    )
    assert created.status_code == 200, created.text
    no_account = await client.post(
        f"/api/users/{created.json()['id']}/ban", headers=headers
    )
    assert no_account.status_code == 400
    assert "登录账号" in no_account.text
