from __future__ import annotations

from app.mcp import a2a_tools
from app.mcp.a2a_tools import A2aToolRow


def _row(slug: str = "a1b2c3d4", **overrides) -> A2aToolRow:
    data = {
        "id": "scn-1",
        "agent_id": "agent-1",
        "agent_name": "测试 Agent",
        "scenario_name": "订单查询助手",
        "title": "订单查询助手",
        "description": "查询订单状态",
        "agent_slug": slug,
        "tool_id": f"a2a_{slug}",
    }
    data.update(overrides)
    return A2aToolRow(**data)


async def test_a2a_definition_id_and_schema() -> None:
    a2a_tools.reset_state_for_tests()

    async def loader():
        return [_row()]

    a2a_tools.configure(loader)
    assert await a2a_tools.refresh() is True
    defs = a2a_tools.definitions()
    # a2a tool + global ag_task_status (registered by a2a_tools when tools exist)
    ids = {d.id for d in defs}
    assert "a2a_a1b2c3d4" in ids
    definition = next(d for d in defs if d.id == "a2a_a1b2c3d4")
    assert definition.title == "订单查询助手"
    assert definition.description == "查询订单状态"
    assert definition.remark == "A2A 远程 Agent：测试 Agent/订单查询助手"
    assert definition.origin == "a2a_agent"
    assert definition.output_schema == {}
    assert definition.cross_scenario is True
    schema = definition.input_schema
    assert schema["required"] == ["message"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"message", "session_id", "reasoning_level"}
    assert schema["properties"]["reasoning_level"]["enum"] == [
        "off",
        "low",
        "medium",
        "high",
    ]


async def test_a2a_refresh_appears_on_enable() -> None:
    a2a_tools.reset_state_for_tests()
    rows: list[A2aToolRow] = []

    async def loader():
        return list(rows)

    a2a_tools.configure(loader)
    assert await a2a_tools.refresh() is True
    assert a2a_tools.definitions() == ()

    rows.append(_row("deadbeef"))
    assert await a2a_tools.refresh() is True
    ids = {d.id for d in a2a_tools.definitions()}
    assert "a2a_deadbeef" in ids


async def test_a2a_refresh_disappears_on_disable() -> None:
    a2a_tools.reset_state_for_tests()
    rows: list[A2aToolRow] = [_row("deadbeef")]

    async def loader():
        return list(rows)

    a2a_tools.configure(loader)
    await a2a_tools.refresh()
    assert "a2a_deadbeef" in {d.id for d in a2a_tools.definitions()}

    rows.clear()
    assert await a2a_tools.refresh() is True
    assert a2a_tools.definitions() == ()


async def test_ag_task_status_present_with_only_a2a() -> None:
    from app.mcp.registry import MCP_TOOLS

    a2a_tools.reset_state_for_tests()
    rows = [_row("cafebabe")]

    async def loader():
        return list(rows)

    a2a_tools.configure(loader)
    await a2a_tools.refresh()
    # Registry merges the dynamic a2a definitions (and dedups ag_task_status).
    ids = set(MCP_TOOLS.ids)
    assert "a2a_cafebabe" in ids
    assert "ag_task_status" in ids


# ---------------------------------------------------------------- T4: binding & candidates
from open_api_helpers import api_client, create_agent_and_scenario, login  # noqa: E402


async def _bind_your_exposed(client, headers, monkeypatch, suffix="x") -> tuple[str, str, str]:
    """Create a scenario with a2a exposure, refresh tools, return ids."""
    from app.api.routes import scenarios as scenarios_route

    async def fake_optimize(**kwargs):
        return "自动生成的 A2A 说明"

    monkeypatch.setattr(
        scenarios_route, "optimize_agent_tool_description", fake_optimize
    )
    agent_id, scenario_id = await create_agent_and_scenario(client, headers, suffix)
    resp = await client.put(
        f"/api/scenarios/{scenario_id}",
        headers=headers,
        json={
            "a2a_expose": {
                "enabled": True,
                "title": f"助手-{suffix}",
                "description": "说明",
            }
        },
    )
    assert resp.status_code == 200, resp.text
    slug = resp.json()["a2a_expose"]["agent_slug"]

    from app.mcp import a2a_tools

    a2a_tools.configure(a2a_tools.load_a2a_tool_rows)
    await a2a_tools.refresh()
    return agent_id, scenario_id, slug


async def test_a2a_candidates_exclude_self_and_unexposed(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, exposure_id, slug = await _bind_your_exposed(
            client, headers, monkeypatch, "cand"
        )
        # Un-exposed scenario (plain) must not appear.
        plain_agent, plain_scenario = await create_agent_and_scenario(
            client, headers, "plain"
        )

        # Without scenario_id: full list includes self.
        full = await client.get("/api/a2a/agents", headers=headers)
        assert full.status_code == 200, full.text
        full_ids = {item["scenario_id"] for item in full.json()}
        assert exposure_id in full_ids
        assert plain_scenario not in full_ids

        # With scenario_id: self is excluded.
        scoped = await client.get(
            f"/api/a2a/agents?scenario_id={exposure_id}", headers=headers
        )
        assert scoped.status_code == 200, scoped.text
        assert exposure_id not in {item["scenario_id"] for item in scoped.json()}
        entry = next(
            item for item in full.json() if item["scenario_id"] == exposure_id
        )
        assert entry["agent_slug"] == slug
        assert entry["tool_id"] == f"a2a_{slug}"
        assert entry["title"] == "助手-cand"
        assert entry["agent_name"]


async def test_binding_a2a_bind_self_rejected(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, exposure_id, slug = await _bind_your_exposed(
            client, headers, monkeypatch, "self"
        )
        resp = await client.post(
            f"/api/scenarios/{exposure_id}/tools",
            headers=headers,
            json={"tool_id": f"a2a_{slug}"},
        )
        assert resp.status_code == 400, resp.text
        assert "不能把工具绑定回生成它的场景" in resp.text


async def test_a2a_binding_config_upsert(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        # Exposed target + caller scenario that binds it.
        target_agent, target_id, slug = await _bind_your_exposed(
            client, headers, monkeypatch, "target"
        )
        caller_agent, caller_id = await create_agent_and_scenario(
            client, headers, "caller"
        )
        bind_resp = await client.post(
            f"/api/scenarios/{caller_id}/tools",
            headers=headers,
            json={"tool_id": f"a2a_{slug}"},
        )
        assert bind_resp.status_code == 200, bind_resp.text

        tool_id = f"a2a_{slug}"
        empty = await client.get(
            f"/api/scenarios/{caller_id}/a2a-tools/{tool_id}/config", headers=headers
        )
        assert empty.status_code == 200, empty.text
        assert empty.json()["default_reasoning_level"] == ""

        put1 = await client.put(
            f"/api/scenarios/{caller_id}/a2a-tools/{tool_id}/config",
            headers=headers,
            json={"default_reasoning_level": "low"},
        )
        assert put1.status_code == 200, put1.text
        assert put1.json()["default_reasoning_level"] == "low"

        put2 = await client.put(
            f"/api/scenarios/{caller_id}/a2a-tools/{tool_id}/config",
            headers=headers,
            json={"default_reasoning_level": "high"},
        )
        assert put2.status_code == 200, put2.text
        assert put2.json()["default_reasoning_level"] == "high"

        got = await client.get(
            f"/api/scenarios/{caller_id}/a2a-tools/{tool_id}/config", headers=headers
        )
        assert got.json()["default_reasoning_level"] == "high"


async def test_a2a_binding_config_invalid_level_400(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        target_agent, target_id, slug = await _bind_your_exposed(
            client, headers, monkeypatch, "badlevel"
        )
        caller_agent, caller_id = await create_agent_and_scenario(
            client, headers, "badcaller"
        )
        await client.post(
            f"/api/scenarios/{caller_id}/tools",
            headers=headers,
            json={"tool_id": f"a2a_{slug}"},
        )
        resp = await client.put(
            f"/api/scenarios/{caller_id}/a2a-tools/a2a_{slug}/config",
            headers=headers,
            json={"default_reasoning_level": "extreme"},
        )
        assert resp.status_code == 400, resp.text
        assert "思考强度仅支持 off/low/medium/high" in resp.text

        # Unbound tool -> 404.
        other_agent, other_id = await create_agent_and_scenario(
            client, headers, "unbound"
        )
        resp2 = await client.get(
            f"/api/scenarios/{other_id}/a2a-tools/a2a_{slug}/config", headers=headers
        )
        assert resp2.status_code == 200  # GET returns "" for missing row
        resp3 = await client.put(
            f"/api/scenarios/{other_id}/a2a-tools/a2a_{slug}/config",
            headers=headers,
            json={"default_reasoning_level": "low"},
        )
        assert resp3.status_code == 404, resp3.text


async def test_binding_a2a_unbind_removes_config(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        target_agent, target_id, slug = await _bind_your_exposed(
            client, headers, monkeypatch, "unbind"
        )
        caller_agent, caller_id = await create_agent_and_scenario(
            client, headers, "unbindcaller"
        )
        tool_id = f"a2a_{slug}"
        bind_resp = await client.post(
            f"/api/scenarios/{caller_id}/tools",
            headers=headers,
            json={"tool_id": tool_id},
        )
        assert bind_resp.status_code == 200, bind_resp.text
        binding_id = bind_resp.json()["id"]
        await client.put(
            f"/api/scenarios/{caller_id}/a2a-tools/{tool_id}/config",
            headers=headers,
            json={"default_reasoning_level": "medium"},
        )
        from sqlalchemy import select

        from app.core.database import SessionLocal
        from app.models.a2a_binding_config import A2aBindingConfig

        async with SessionLocal() as db:
            rows = (
                await db.execute(select(A2aBindingConfig).where(
                    A2aBindingConfig.scenario_id == caller_id,
                    A2aBindingConfig.tool_id == tool_id,
                ))
            ).scalars().all()
            assert len(rows) == 1

        del_resp = await client.delete(
            f"/api/scenarios/{caller_id}/tools/{binding_id}", headers=headers
        )
        assert del_resp.status_code == 200, del_resp.text
        async with SessionLocal() as db:
            rows = (
                await db.execute(select(A2aBindingConfig).where(
                    A2aBindingConfig.scenario_id == caller_id,
                    A2aBindingConfig.tool_id == tool_id,
                ))
            ).scalars().all()
            assert rows == []


# ---------------------------------------------------------------- T6: handler
import asyncio  # noqa: E402
from typing import Any  # noqa: E402

from app.mcp.runtime import RequestActor, use_actor  # noqa: E402
from app.models.agent import Agent, AgentScenario  # noqa: E402
from app.services import chat_runs  # noqa: E402
from app.services.agents import AgentService  # noqa: E402
from app.services.scenarios import ScenarioService  # noqa: E402


async def _make_target(session, name="目标场景") -> tuple[AgentScenario, Agent]:
    agent = await AgentService(session).create({"name": f"agent-{name}"})
    scenario = await ScenarioService(session).create(
        {"agent_id": agent.id, "name": name}
    )
    await session.commit()
    return scenario, agent


def _row_from(scenario: AgentScenario, agent: Agent, slug="abcd1234") -> A2aToolRow:
    return A2aToolRow(
        id=scenario.id,
        agent_id=scenario.agent_id,
        agent_name=agent.name,
        scenario_name=scenario.name,
        title=scenario.name,
        description="说明",
        agent_slug=slug,
        tool_id=f"a2a_{slug}",
    )


class _StubPrepared:
    def __init__(self, run_public_id: str, session_id: str) -> None:
        self.run_public_id = run_public_id
        self.session_id = session_id


def _stub_start_run(monkeypatch, *, reply_parts=("你好",), events=None, hang=False):
    """Patch chat_runs.start_run/subscribe/snapshot used by a2a handler."""
    recorded: dict[str, Any] = {"params": None, "started": 0}

    async def fake_start_run(service_cls, params):
        recorded["params"] = params
        recorded["started"] += 1
        return _StubPrepared("run-1", "sess-1")

    default_events = [
        (1, "delta", {"text": "".join(reply_parts), "segment_id": "s", "intent_type": "chat", "index": 0}),
        (2, "done", {}),
    ]

    async def fake_subscribe(run_id):
        try:
            for seq, event, data in (events if events is not None else default_events):
                yield seq, event, data
            if hang:
                await asyncio.sleep(3600)
        finally:
            pass

    async def fake_register(task_id, scenario_id):
        return None

    async def fake_consume(task_id, user_id):
        return True

    monkeypatch.setattr(chat_runs, "start_run", fake_start_run)
    monkeypatch.setattr(chat_runs, "subscribe", fake_subscribe)
    monkeypatch.setattr(a2a_tools, "_register_task", fake_register)
    monkeypatch.setattr(a2a_tools, "_consume_task", fake_consume)
    return recorded


async def test_a2a_handler_self_call_rejected() -> None:
    handler = a2a_tools._handler(
        A2aToolRow(
            id="scn-self",
            agent_id="a1",
            agent_name="A",
            scenario_name="S",
            title="S",
            description="d",
            agent_slug="11112222",
            tool_id="a2a_11112222",
        )
    )
    with use_actor(RequestActor(user_id="u1", scenario_id="scn-self")):
        result = await handler({"message": "hi"})
    assert result["isError"] is True
    assert result["content"][0]["text"] == "场景不能调用自身暴露的 Agent"


async def test_a2a_handler_depth_limit() -> None:
    from app.mcp.runtime import use_nested_depth

    handler = a2a_tools._handler(
        A2aToolRow(
            id="scn-x",
            agent_id="a1",
            agent_name="A",
            scenario_name="S",
            title="S",
            description="d",
            agent_slug="33334444",
            tool_id="a2a_33334444",
        )
    )
    with use_actor(RequestActor(user_id="u1", scenario_id="caller")), use_nested_depth(2):
        result = await handler({"message": "hi"})
    assert result["isError"] is True
    assert "嵌套层数超过上限" in result["content"][0]["text"]


async def test_a2a_handler_reasoning_precedence(session, monkeypatch) -> None:
    target, agent = await _make_target(session, "推理")
    row = _row_from(target, agent)
    caller, _caller_agent = await _make_target(session, "调用方")

    from app.models.a2a_binding_config import A2aBindingConfig

    session.add(
        A2aBindingConfig(
            scenario_id=caller.id,
            tool_id=row.tool_id,
            default_reasoning_level="medium",
        )
    )
    await session.commit()

    recorded = _stub_start_run(monkeypatch)
    handler = a2a_tools._handler(row)

    # 1) Explicit argument wins over binding default.
    with use_actor(RequestActor(user_id="u1", scenario_id=caller.id)):
        result = await handler({"message": "hi", "reasoning_level": "high"})
    assert result["isError"] is False
    assert recorded["params"].reasoning_level == "high"

    # 2) No argument -> binding default.
    with use_actor(RequestActor(user_id="u1", scenario_id=caller.id)):
        result = await handler({"message": "hi"})
    assert result["isError"] is False
    assert recorded["params"].reasoning_level == "medium"

    # 3) No caller scenario -> no default; None passed.
    with use_actor(RequestActor(user_id="u1", scenario_id="")):
        result = await handler({"message": "hi"})
    assert result["isError"] is False
    assert recorded["params"].reasoning_level is None

    # Invalid level rejected.
    with use_actor(RequestActor(user_id="u1", scenario_id=caller.id)):
        bad = await handler({"message": "hi", "reasoning_level": "extreme"})
    assert bad["isError"] is True
    assert "仅支持 off/low/medium/high" in bad["content"][0]["text"]


async def test_a2a_handler_timeout_returns_handle(monkeypatch) -> None:
    from app.core.config import settings

    target = A2aToolRow(
        id="scn-timeout",
        agent_id="a1",
        agent_name="A",
        scenario_name="S",
        title="S",
        description="d",
        agent_slug="55556666",
        tool_id="a2a_55556666",
    )
    monkeypatch.setattr(settings, "a2a_sync_timeout_seconds", 0.05)

    async def fake_start_run(service_cls, params):
        return _StubPrepared("run-timeout", "sess-timeout")

    async def fake_subscribe(run_id):
        await asyncio.sleep(3600)
        yield 1, "done", {}

    monkeypatch.setattr(chat_runs, "start_run", fake_start_run)
    monkeypatch.setattr(chat_runs, "subscribe", fake_subscribe)
    # Skip DB-backed task registration.
    async def fake_register(task_id, scenario_id):
        return None

    # _register_task was imported into a2a_tools at import time; patch there.
    monkeypatch.setattr(a2a_tools, "_register_task", fake_register)

    handler = a2a_tools._handler(target)
    with use_actor(RequestActor(user_id="u1", scenario_id="caller")):
        result = await handler({"message": "hi"})
    assert result["isError"] is False
    assert result["structuredContent"]["task_id"] == "run-timeout"
    assert result["structuredContent"]["status"] == "running"
    assert "ag_task_status" in result["content"][0]["text"]


async def test_a2a_handler_done_consumes_once(monkeypatch) -> None:
    events = [
        (1, "delta", {"text": "结果", "segment_id": "s", "intent_type": "chat", "index": 0}),
        (2, "done", {}),
    ]
    target = A2aToolRow(
        id="scn-done",
        agent_id="a1",
        agent_name="A",
        scenario_name="S",
        title="S",
        description="d",
        agent_slug="77778888",
        tool_id="a2a_77778888",
    )
    consumed: list[str] = []

    async def fake_start_run(service_cls, params):
        return _StubPrepared("run-done", "sess-done")

    async def fake_subscribe(run_id):
        for seq, event, data in events:
            yield seq, event, data

    async def fake_register(task_id, scenario_id):
        return None

    async def fake_consume(task_id, user_id):
        consumed.append(task_id)
        return True

    monkeypatch.setattr(chat_runs, "start_run", fake_start_run)
    monkeypatch.setattr(chat_runs, "subscribe", fake_subscribe)
    monkeypatch.setattr(a2a_tools, "_register_task", fake_register)
    monkeypatch.setattr(a2a_tools, "_consume_task", fake_consume)

    handler = a2a_tools._handler(target)
    with use_actor(RequestActor(user_id="u1", scenario_id="caller")):
        result = await handler({"message": "hi"})
    assert result["isError"] is False
    assert result["content"][0]["text"] == "结果"
    assert result["structuredContent"]["status"] == "done"
    assert consumed == ["run-done"]


async def test_a2a_handler_projects_step_and_thinking(monkeypatch) -> None:
    events = [
        (1, "step", {"summary": "正在检索订单"}),
        (2, "thinking", {"call_point": "planner", "stage": "planner", "text": "先查订单"}),
        (3, "delta", {"text": "完成", "segment_id": "s", "intent_type": "chat", "index": 0}),
        (4, "done", {}),
    ]
    target = A2aToolRow(
        id="scn-proj",
        agent_id="a1",
        agent_name="A",
        scenario_name="S",
        title="远程助手",
        description="d",
        agent_slug="9999aaaa",
        tool_id="a2a_9999aaaa",
    )

    async def fake_start_run(service_cls, params):
        return _StubPrepared("run-proj", "sess-proj")

    async def fake_subscribe(run_id):
        for seq, event, data in events:
            yield seq, event, data

    async def fake_register(task_id, scenario_id):
        return None

    async def fake_consume(task_id, user_id):
        return True

    monkeypatch.setattr(chat_runs, "start_run", fake_start_run)
    monkeypatch.setattr(chat_runs, "subscribe", fake_subscribe)
    monkeypatch.setattr(a2a_tools, "_register_task", fake_register)
    monkeypatch.setattr(a2a_tools, "_consume_task", fake_consume)

    captured: list[dict[str, Any]] = []
    from app.mcp.runtime import use_a2a_projection

    handler = a2a_tools._handler(target)
    with use_actor(RequestActor(user_id="u1", scenario_id="caller")), use_a2a_projection(
        captured.append
    ):
        result = await handler({"message": "查订单"})
    assert result["isError"] is False
    stages = [entry["stage"] for entry in captured]
    assert "a2a" in stages and "a2a_thinking" in stages
    a2a_entries = [e for e in captured if e["stage"] == "a2a"]
    assert any(e.get("running") is True and e.get("tool") == "远程助手" for e in a2a_entries)
    assert any("summary" in e and e["summary"] == "正在检索订单" for e in a2a_entries)
    final = [e for e in a2a_entries if e.get("status") == "ok"]
    assert final and final[0]["summary"] == "远程 Agent 执行完成"
    think_entries = [e for e in captured if e["stage"] == "a2a_thinking"]
    assert think_entries and think_entries[0]["summary"] == "先查订单"
