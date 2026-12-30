from __future__ import annotations

from open_api_helpers import StubChatService, api_client, create_agent_and_scenario, login

from app.mcp import agent_scenario_tools
from app.mcp.registry import MCP_TOOLS


async def _expose_scenario(client, headers, monkeypatch, suffix: str = "cyber"):
    from app.api.routes import scenarios as scenarios_route

    async def fake_optimize(**kwargs):
        return "自动生成的场景工具说明"

    monkeypatch.setattr(scenarios_route, "optimize_agent_tool_description", fake_optimize)
    agent_id, scenario_id = await create_agent_and_scenario(client, headers, suffix)
    resp = await client.put(
        f"/api/scenarios/{scenario_id}",
        headers=headers,
        json={
            "mcp_expose": {
                "enabled": True,
                "title": f"赛博分身-{suffix}",
                "description": "场景暴露工具说明",
            }
        },
    )
    assert resp.status_code == 200, resp.text
    slug = resp.json()["mcp_expose"]["tool_slug"]
    agent_scenario_tools.configure(agent_scenario_tools.load_scenario_tool_rows)
    await agent_scenario_tools.refresh()
    return agent_id, scenario_id, slug


async def test_group_pool_includes_exposed_scenario_tools(monkeypatch) -> None:
    async with api_client() as client:
        admin = await login(client)
        _agent_id, _scenario_id, slug = await _expose_scenario(client, admin, monkeypatch, "pool")
        run_id = f"ag_{slug}_run"
        data = (await client.get("/api/mcp-groups", headers=admin)).json()
        ids = {tool["id"] for tool in data["tools"]}
        assert run_id in ids
        assert f"ag_{slug}_submit" in ids
        assert "ag_task_status" in ids
        assert MCP_TOOLS.get_definition(run_id) is not None


async def test_group_save_and_external_call_scenario_tool(monkeypatch) -> None:
    async with api_client() as client:
        admin = await login(client)
        _agent_id, _scenario_id, slug = await _expose_scenario(client, admin, monkeypatch, "call")
        run_id = f"ag_{slug}_run"

        created = await client.post(
            "/api/mcp-groups",
            headers=admin,
            json={"name": "场景发布组", "enabled": True, "tool_ids": [run_id]},
        )
        assert created.status_code == 200, created.text
        group_id = created.json()["id"]

        key_resp = await client.post(
            "/api/api-keys",
            headers=admin,
            json={
                "name": "场景调用 Key",
                "workstation_enabled": True,
                "allowed_mcp_tool_ids": [run_id],
            },
        )
        assert key_resp.status_code == 200, key_resp.text
        key = key_resp.json()
        auth = {"Authorization": "Bearer " + key["key"]}
        path = f"/v1/mcp/{group_id}"

        async def rpc(method, **params):
            return await client.post(
                path,
                headers=auth,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )

        listed = await rpc("tools/list")
        assert listed.status_code == 200, listed.text
        assert [t["name"] for t in listed.json()["result"]["tools"]] == [run_id]

        monkeypatch.setattr(agent_scenario_tools, "_chat_service_cls", lambda: StubChatService)
        called = await rpc("tools/call", name=run_id, arguments={"message": "你好"})
        assert called.status_code == 200, called.text
        result = called.json()["result"]
        assert result["isError"] is False, result
        assert result["content"][0]["text"] == "你好"

        # 新会话归属到调用 Key，用量按该 Key 的 Agent 口径统计。
        from app.core.database import SessionLocal
        from app.models.session import ChatSession

        session_id = result["structuredContent"]["session_id"]
        async with SessionLocal() as db:
            chat_session = await db.get(ChatSession, session_id)
            assert chat_session is not None
            assert chat_session.api_key_id == key["id"]

        # 未授权该工具的 Key 调用返回 403。
        other = await client.post(
            "/api/api-keys",
            headers=admin,
            json={"name": "未授权 Key", "workstation_enabled": True, "allowed_mcp_tool_ids": []},
        )
        other_auth = {"Authorization": "Bearer " + other.json()["key"]}
        denied = await client.post(
            path,
            headers=other_auth,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert denied.status_code == 403


async def test_group_pool_drops_scenario_tool_when_scenario_disabled(monkeypatch) -> None:
    async with api_client() as client:
        admin = await login(client)
        _agent_id, scenario_id, slug = await _expose_scenario(client, admin, monkeypatch, "off")
        run_id = f"ag_{slug}_run"
        assert run_id in {
            tool["id"] for tool in (await client.get("/api/mcp-groups", headers=admin)).json()["tools"]
        }

        await client.put(
            f"/api/scenarios/{scenario_id}",
            headers=admin,
            json={"is_active": False},
        )
        await agent_scenario_tools.refresh()
        assert run_id not in {
            tool["id"] for tool in (await client.get("/api/mcp-groups", headers=admin)).json()["tools"]
        }

        # 未暴露场景的工具不能新加入发布组。
        created = await client.post(
            "/api/mcp-groups",
            headers=admin,
            json={"name": "非法组", "enabled": False, "tool_ids": [run_id]},
        )
        assert created.status_code == 400, created.text
        assert "工具不可发布" in created.text
