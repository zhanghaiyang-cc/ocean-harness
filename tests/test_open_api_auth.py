from __future__ import annotations

from open_api_helpers import (
    api_client,
    create_agent_and_scenario,
    create_key,
    key_headers,
    login,
)

from app.core.database import SessionLocal
from app.models.api_key import ApiKey


async def test_missing_and_invalid_key_return_401() -> None:
    async with api_client() as client:
        missing = await client.get("/open/v1/users/u1/sessions")
        assert missing.status_code == 401
        assert missing.json()["detail"] == "missing api key"

        invalid = await client.get(
            "/open/v1/users/u1/sessions", headers=key_headers("oh_invalid")
        )
        assert invalid.status_code == 401
        assert invalid.json()["detail"] == "invalid api key"


async def test_revoked_key_returns_401_immediately() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "auth")
        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id]
        )

        ok = await client.get(
            "/open/v1/users/u1/sessions", headers=key_headers(created["key"])
        )
        assert ok.status_code == 200

        await client.post(f"/api/api-keys/{created['id']}/revoke", headers=headers)
        revoked = await client.get(
            "/open/v1/users/u1/sessions", headers=key_headers(created["key"])
        )
        assert revoked.status_code == 401
        assert revoked.json()["detail"] == "api key revoked"


async def test_operation_not_allowed_returns_403() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "ops")
        created = await create_key(
            client,
            headers,
            agent_ids=[agent_id],
            scenario_ids=[scenario_id],
            operations=["openCreateAgentReply"],
        )

        response = await client.get(
            "/open/v1/users/u1/sessions", headers=key_headers(created["key"])
        )
        assert response.status_code == 403
        assert "operation not allowed" in response.json()["detail"]


async def test_agent_not_allowed_returns_403() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_a, scenario_a = await create_agent_and_scenario(client, headers, "agent-a")
        agent_b, _ = await create_agent_and_scenario(client, headers, "agent-b")
        created = await create_key(
            client, headers, agent_ids=[agent_a], scenario_ids=[scenario_a]
        )

        response = await client.post(
            "/open/v1/agent/chat",
            headers=key_headers(created["key"]),
            json={
                "agentId": agent_b,
                "roleId": scenario_a,
                "userId": "u1",
                "message": "你好",
            },
        )
        assert response.status_code == 403
        assert response.json()["detail"] == "agent not allowed for this api key"


async def test_role_not_allowed_returns_403() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_a = await create_agent_and_scenario(client, headers, "role-a")
        extra = await client.post(
            "/api/scenarios",
            headers=headers,
            json={"agent_id": agent_id, "name": "open-role-b"},
        )
        assert extra.status_code == 200, extra.text
        scenario_b = extra.json()["id"]
        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_a]
        )

        response = await client.post(
            "/open/v1/agent/chat",
            headers=key_headers(created["key"]),
            json={
                "agentId": agent_id,
                "roleId": scenario_b,
                "userId": "u1",
                "message": "你好",
            },
        )
        assert response.status_code == 403
        assert response.json()["detail"] == "role not allowed for this api key"


async def test_successful_call_records_last_used_at() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "touch")
        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id]
        )

        response = await client.get(
            "/open/v1/users/u1/sessions", headers=key_headers(created["key"])
        )
        assert response.status_code == 200

        async with SessionLocal() as db:
            row = await db.get(ApiKey, created["id"])
            assert row is not None
            assert row.last_used_at is not None