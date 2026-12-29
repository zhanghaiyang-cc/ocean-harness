from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.usage import local_buckets
from app.main import app
from app.mcp.registry import MCP_TOOLS
from app.models.agent import Agent, AgentScenario
from app.models.usage import LlmUsageEvent
from app.services.auth import AuthService


@pytest.fixture
async def client(prepared_db):
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _login(
    client: AsyncClient, username: str = "admin", password: str = "admin123"
) -> dict[str, str]:
    response = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _create_agent(session, name: str) -> Agent:
    agent = Agent(name=name, system_prompt="你是测试助手")
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


async def _create_scenario(session, agent_id: str, name: str) -> AgentScenario:
    scenario = AgentScenario(agent_id=agent_id, name=name, system_prompt="")
    session.add(scenario)
    await session.commit()
    await session.refresh(scenario)
    return scenario


async def _create_admin(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    username: str,
    permissions: list[str],
    agent_ids: list[str],
    is_superuser: bool = False,
    password: str = "pass123",
) -> dict:
    response = await client.post(
        "/api/admin-users",
        headers=headers,
        json={
            "username": username,
            "password": password,
            "display_name": username,
            "is_superuser": is_superuser,
            "permissions": permissions,
            "agent_ids": agent_ids,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _add_usage_event(
    session, request_id: str, agent_id: str, total_tokens: int
) -> None:
    occurred = datetime.now(UTC).replace(tzinfo=None)
    stat_date, week_start, stat_month = local_buckets(
        occurred, settings.usage_timezone
    )
    session.add(
        LlmUsageEvent(
            request_id=request_id,
            agent_id=agent_id,
            scenario_id="",
            session_id="",
            external_user_id="",
            call_point="reply_finalizer",
            provider_key="p",
            model_name="m",
            input_tokens=total_tokens,
            output_tokens=0,
            total_tokens=total_tokens,
            input_price_micro=0,
            output_price_micro=0,
            amount_micro=0,
            status="ok",
            occurred_at=occurred,
            stat_date=stat_date,
            week_start=week_start,
            stat_month=stat_month,
        )
    )
    await session.commit()


async def test_superuser_me_returns_all_permissions(client: AsyncClient) -> None:
    headers = await _login(client)
    me = (await client.get("/api/auth/me", headers=headers)).json()
    assert me["is_superuser"] is True
    assert me["agent_scope"] is None
    assert "agent:manage" in me["permissions"]
    assert "dashboard:view" in me["permissions"]
    assert "model:assign" in me["permissions"]


async def test_agent_and_module_scope(client: AsyncClient, session) -> None:
    headers = await _login(client)
    agent_x = await _create_agent(session, "scope-x")
    agent_y = await _create_agent(session, "scope-y")
    scenario_x = await _create_scenario(session, agent_x.id, "scenario-x")
    scenario_y = await _create_scenario(session, agent_y.id, "scenario-y")
    await _create_admin(
        client,
        headers,
        username="viewer",
        permissions=["agent:view", "mcp:view"],
        agent_ids=[agent_x.id],
    )
    viewer = await _login(client, "viewer", "pass123")

    agents = (await client.get("/api/agents", headers=viewer)).json()
    assert {item["id"] for item in agents["items"]} == {agent_x.id}
    scenarios = (await client.get("/api/scenarios", headers=viewer)).json()
    assert {item["id"] for item in scenarios["items"]} == {scenario_x.id}
    for scenario, status in [(scenario_x, 200), (scenario_y, 403)]:
        preview = await client.get(
            "/api/llm/routing", params={"scenario_id": scenario.id}, headers=viewer
        )
        assert preview.status_code == status
    assert (await client.get(f"/api/agents/{agent_y.id}", headers=viewer)).status_code == 403
    assert (
        await client.get(f"/api/scenarios/{scenario_y.id}", headers=viewer)
    ).status_code == 403
    assert (await client.get("/api/mcp-servers", headers=viewer)).status_code == 200
    assert (await client.get("/api/knowledge/bases", headers=viewer)).status_code == 403
    assert (await client.get("/api/usage/summary", headers=viewer)).status_code == 403


async def test_binding_permissions_are_partitioned(client: AsyncClient) -> None:
    headers = await _login(client)
    await _create_admin(
        client,
        headers,
        username="plugin-manager",
        permissions=["plugin:manage"],
        agent_ids=[],
    )
    await _create_admin(
        client,
        headers,
        username="model-assigner",
        permissions=["model:assign"],
        agent_ids=[],
    )
    plugin_headers = await _login(client, "plugin-manager", "pass123")
    model_headers = await _login(client, "model-assigner", "pass123")

    plugin = next((tool for tool in MCP_TOOLS.tools if tool.plugin_type), None)
    if plugin is not None:
        plugin_payload = {
            "call_point": f"plugin:{plugin.id}",
            "provider_key": "missing",
            "model_name": "",
        }
        assert (
            await client.post(
                "/api/llm/bindings", headers=plugin_headers, json=plugin_payload
            )
        ).status_code != 403
        assert (
            await client.post(
                "/api/llm/bindings", headers=model_headers, json=plugin_payload
            )
        ).status_code == 403

    global_payload = {
        "call_point": "default",
        "provider_key": "missing",
        "model_name": "",
    }
    assert (
        await client.post(
            "/api/llm/bindings", headers=model_headers, json=global_payload
        )
    ).status_code != 403
    assert (
        await client.post(
            "/api/llm/bindings", headers=plugin_headers, json=global_payload
        )
    ).status_code == 403


async def test_api_keys_require_superuser(client: AsyncClient) -> None:
    headers = await _login(client)
    await _create_admin(
        client,
        headers,
        username="key-user",
        permissions=["mcp:view"],
        agent_ids=[],
    )
    normal = await _login(client, "key-user", "pass123")
    assert (await client.get("/api/api-keys", headers=normal)).status_code == 403
    assert (await client.get("/api/api-keys", headers=headers)).status_code == 200
