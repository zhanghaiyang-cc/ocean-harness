import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete

from app.core.database import SessionLocal
from app.main import app
from app.models.tool_binding import ScenarioTool
from app.services.auth import AuthService


@pytest.fixture
async def client(prepared_db):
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
    token = response.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def test_login_and_me(client: AsyncClient) -> None:
    headers = await _login(client)
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["username"] == "admin"


async def test_self_profile_and_password_update(client: AsyncClient) -> None:
    headers = await _login(client)

    renamed = await client.put(
        "/api/auth/profile", headers=headers, json={"display_name": "  新昵称  "}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["display_name"] == "新昵称"
    me = await client.get("/api/auth/me", headers=headers)
    assert me.json()["display_name"] == "新昵称"

    too_long = await client.put(
        "/api/auth/profile", headers=headers, json={"display_name": "长" * 65}
    )
    assert too_long.status_code == 400
    blank = await client.put(
        "/api/auth/profile", headers=headers, json={"display_name": "   "}
    )
    assert blank.status_code == 400

    wrong = await client.post(
        "/api/auth/change-password",
        headers=headers,
        json={"old_password": "wrong-pass", "new_password": "newpass123"},
    )
    assert wrong.status_code == 400
    changed = await client.post(
        "/api/auth/change-password",
        headers=headers,
        json={"old_password": "admin123", "new_password": "newpass123"},
    )
    assert changed.status_code == 200, changed.text
    relogin = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "newpass123"}
    )
    assert relogin.status_code == 200, relogin.text


async def test_health_endpoints_need_no_key(client: AsyncClient) -> None:
    for path in ("/health", "/open/v1/health"):
        response = await client.get(path)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "ok"


async def test_agent_scenario_binding_flow(client: AsyncClient) -> None:
    headers = await _login(client)
    agent = await client.post(
        "/api/agents",
        headers=headers,
        json={"name": "测试助手", "system_prompt": "你是测试助手"},
    )
    assert agent.status_code == 200, agent.text
    agent_id = agent.json()["id"]

    scenario = await client.post(
        "/api/scenarios",
        headers=headers,
        json={"agent_id": agent_id, "name": "默认场景"},
    )
    assert scenario.status_code == 200, scenario.text
    scenario_id = scenario.json()["id"]

    defaults = await client.post(
        f"/api/scenarios/{scenario_id}/tools/defaults", headers=headers
    )
    assert defaults.status_code == 200, defaults.text
    assert defaults.json()["total"] == 2

    bound = await client.post(
        f"/api/scenarios/{scenario_id}/tools",
        headers=headers,
        json={"tool_id": "web_fetch"},
    )
    assert bound.status_code == 200, bound.text

    tools = await client.get(f"/api/scenarios/{scenario_id}/tools", headers=headers)
    payload = tools.json()
    assert len(payload["items"]) == 3
    slots = {item["slot"] for item in payload["items"] if item["slot"]}
    assert slots == {"gatekeeper", "reply_finalizer"}

    detail = await client.get(f"/api/scenarios/{scenario_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["tool_count"] == 1
    assert detail.json()["plugin_count"] == 2

    catalog = await client.get("/api/tools", headers=headers)
    assert catalog.status_code == 200
    stage_rows = catalog.json()["slots"]
    assert [item["key"] for item in stage_rows] == [
        "gatekeeper",
        "candidate_selector",
        "planner",
        "executor",
        "reviewer",
        "reply_finalizer",
    ]
    assert [item["built_in"] for item in stage_rows] == [
        False,
        True,
        True,
        True,
        True,
        False,
    ]
    assert stage_rows[3]["implementation"] == "react_executor"
    assert {item["key"] for item in stage_rows if item["plugin_ids"]} == {
        "gatekeeper",
        "reply_finalizer",
    }


async def test_scenario_create_auto_installs_default_plugins(client: AsyncClient) -> None:
    headers = await _login(client)
    agent = await client.post("/api/agents", headers=headers, json={"name": "自动装配助手"})
    scenario = await client.post(
        "/api/scenarios",
        headers=headers,
        json={"agent_id": agent.json()["id"], "name": "自动装配"},
    )
    assert scenario.status_code == 200, scenario.text
    assert scenario.json()["pipeline_slots"] == {
        "gatekeeper": "pipeline_default_gatekeeper",
        "reply_finalizer": "pipeline_default_reply_finalizer_sse",
    }
    assert scenario.json()["tool_count"] == 0
    assert scenario.json()["plugin_count"] == 2


async def test_scenario_create_honours_selected_plugins(client: AsyncClient) -> None:
    headers = await _login(client)
    agent = await client.post("/api/agents", headers=headers, json={"name": "指定插件助手"})
    scenario = await client.post(
        "/api/scenarios",
        headers=headers,
        json={
            "agent_id": agent.json()["id"],
            "name": "指定插件",
            "pipeline_slots": {"gatekeeper": "pipeline_default_gatekeeper"},
        },
    )
    assert scenario.status_code == 200, scenario.text
    slots = scenario.json()["pipeline_slots"]
    assert slots == {
        "gatekeeper": "pipeline_default_gatekeeper",
        "reply_finalizer": "pipeline_default_reply_finalizer_sse",
    }


async def test_scenario_create_rejects_unknown_slot(client: AsyncClient) -> None:
    headers = await _login(client)
    agent = await client.post("/api/agents", headers=headers, json={"name": "非法槽位助手"})
    response = await client.post(
        "/api/scenarios",
        headers=headers,
        json={
            "agent_id": agent.json()["id"],
            "name": "非法槽位",
            "pipeline_slots": {"unknown": "pipeline_default_gatekeeper"},
        },
    )
    assert response.status_code == 400
    assert "unknown pipeline slot" in response.json()["detail"]


async def test_scenario_create_rejects_retired_slot(client: AsyncClient) -> None:
    headers = await _login(client)
    agent = await client.post("/api/agents", headers=headers, json={"name": "内置阶段助手"})
    response = await client.post(
        "/api/scenarios",
        headers=headers,
        json={
            "agent_id": agent.json()["id"],
            "name": "内置阶段",
            "pipeline_slots": {"planner": "pipeline_default_planner"},
        },
    )
    assert response.status_code == 400
    assert "unknown pipeline slot" in response.json()["detail"]


async def test_slot_binding_delete_is_rejected(client: AsyncClient) -> None:
    headers = await _login(client)
    agent = await client.post("/api/agents", headers=headers, json={"name": "槽位守卫助手"})
    scenario = await client.post(
        "/api/scenarios",
        headers=headers,
        json={"agent_id": agent.json()["id"], "name": "槽位守卫"},
    )
    scenario_id = scenario.json()["id"]

    bindings = await client.get(f"/api/scenarios/{scenario_id}/tools", headers=headers)
    slot_items = [item for item in bindings.json()["items"] if item["slot"]]
    assert slot_items
    for item in slot_items:
        removed = await client.delete(
            f"/api/scenarios/{scenario_id}/tools/{item['id']}", headers=headers
        )
        assert removed.status_code == 409, removed.text
        assert "必须保留一个实现" in removed.json()["detail"]


async def test_chat_rejects_scenario_without_pipeline_plugins(
    client: AsyncClient, session
) -> None:
    headers = await _login(client)
    agent = await client.post("/api/agents", headers=headers, json={"name": "空装配助手"})
    agent_id = agent.json()["id"]
    scenario = await client.post(
        "/api/scenarios", headers=headers, json={"agent_id": agent_id, "name": "空装配"}
    )
    scenario_id = scenario.json()["id"]

    await session.execute(delete(ScenarioTool).where(ScenarioTool.scenario_id == scenario_id))
    await session.commit()

    response = await client.post(
        "/api/chat",
        headers=headers,
        json={"agent_id": agent_id, "scenario_id": scenario_id, "message": "你好"},
    )
    assert response.status_code == 409, response.text
    assert "缺少管道插件" in response.json()["detail"]


async def test_mcp_jsonrpc_tools_list_and_call(client: AsyncClient) -> None:
    headers = await _login(client)
    listed = await client.post(
        "/api/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert listed.status_code == 200, listed.text
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert {"web_fetch"} <= names
    assert "knowledge_search" not in names

    called = await client.post(
        "/api/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "usage_summary", "arguments": {}},
        },
    )
    assert called.status_code == 200, called.text
    payload = called.json()["result"]
    assert payload["content"][0]["text"].startswith("统计区间：")
    assert payload["isError"] is False

    unauthorized = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
    )
    assert unauthorized.status_code == 401


async def test_knowledge_base_crud_without_meili(client: AsyncClient) -> None:
    headers = await _login(client)
    created = await client.post("/api/knowledge/bases", headers=headers, json={"name": "退款知识库"})
    assert created.status_code == 200, created.text
    kb = created.json()
    assert kb["tool_id"].startswith("kb_")
    listed = await client.get("/api/knowledge/bases", headers=headers)
    assert any(item["id"] == kb["id"] for item in listed.json()["items"])
    removed = await client.delete(f"/api/knowledge/bases/{kb['id']}", headers=headers)
    assert removed.status_code == 200, removed.text
