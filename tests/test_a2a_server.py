from __future__ import annotations

from open_api_helpers import (
    api_client,
    create_agent_and_scenario,
    create_key,
    login,
)


async def test_a2a_key_whitelist_roundtrip() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "a2aw")
        resp = await client.post(
            "/api/api-keys",
            headers=headers,
            json={
                "name": "a2a-key",
                "allowed_agent_ids": [agent_id],
                "allowed_scenario_ids": [scenario_id],
                "allowed_a2a_scenario_ids": [scenario_id],
            },
        )
        assert resp.status_code == 200, resp.text
        created = resp.json()
        assert created["allowed_a2a_scenario_ids"] == [scenario_id]

        # Persisted on the model.
        from app.core.database import SessionLocal
        from app.models.api_key import ApiKey

        async with SessionLocal() as db:
            row = await db.get(ApiKey, created["id"])
            assert row.allowed_a2a_scenario_ids == [scenario_id]

        # Update roundtrip.
        updated = await client.put(
            f"/api/api-keys/{created['id']}",
            headers=headers,
            json={"allowed_a2a_scenario_ids": []},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["allowed_a2a_scenario_ids"] == []
        listing = await client.get("/api/api-keys", headers=headers)
        assert listing.json()["items"][0]["allowed_a2a_scenario_ids"] == []


async def test_a2a_key_whitelist_empty_denies() -> None:
    # Empty / missing whitelist is a full deny; auth still works.
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "a2ad")
        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id]
        )
        assert created["allowed_a2a_scenario_ids"] == []


async def test_a2a_key_whitelist_invalid_scenario_400() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "a2ai")
        resp = await client.post(
            "/api/api-keys",
            headers=headers,
            json={
                "name": "bad-a2a-key",
                "allowed_agent_ids": [agent_id],
                "allowed_scenario_ids": [scenario_id],
                "allowed_a2a_scenario_ids": ["does-not-exist"],
            },
        )
        assert resp.status_code == 400, resp.text
        assert "只能授权存在的场景" in resp.text

        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id]
        )
        bad_update = await client.put(
            f"/api/api-keys/{created['id']}",
            headers=headers,
            json={"allowed_a2a_scenario_ids": ["nope"]},
        )
        assert bad_update.status_code == 400, bad_update.text


# ---------------------------------------------------------------- T8: server
import asyncio  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from open_api_helpers import key_headers  # noqa: E402

from app.mcp import a2a_tools  # noqa: E402
from app.services import a2a_bridge  # noqa: E402


def _msg_params(text="你好", *, context_id=None, task_id=None, metadata=None):
    message = {
        "messageId": f"m-{text}",
        "role": "user",
        "parts": [{"text": text}],
    }
    if context_id:
        message["contextId"] = context_id
    if task_id:
        message["taskId"] = task_id
    if metadata:
        message["metadata"] = metadata
    return {"message": message}


async def _exposed_setup(client, headers, monkeypatch, suffix="srv"):
    from app.api.routes import scenarios as scenarios_route

    async def fake_optimize(**kwargs):
        return "自动生成的 A2A 说明"

    monkeypatch.setattr(scenarios_route, "optimize_agent_tool_description", fake_optimize)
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
    a2a_tools.configure(a2a_tools.load_a2a_tool_rows)
    await a2a_tools.refresh()
    return agent_id, scenario_id, slug


def _patch_chat_runs(monkeypatch, *, events=None, hang=False, snapshots=None):
    state = {
        "params": [],
        "cancelled": [],
        "run": 0,
        "snapshots": snapshots or {},
        "snapshot_calls": [],
    }

    async def fake_start_run(service_cls, params):
        state["params"].append(params)
        state["run"] += 1
        rid = f"run-{state['run']}"
        state["snapshots"].setdefault(
            rid, {"status": "done", "session_id": params.session_id}
        )
        return SimpleNamespace(run_public_id=rid, session_id=params.session_id)

    default_events = [] if hang else [
        (1, "delta", {"text": "回复", "segment_id": "s", "intent_type": "chat", "index": 0}),
        (2, "done", {}),
    ]

    async def fake_subscribe(run_id, last_seq=0):
        try:
            for seq, event, data in (events if events is not None else default_events):
                yield seq, event, data
            if hang:
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            return

    async def fake_cancel(run_id):
        state["cancelled"].append(run_id)
        return {}

    async def fake_snapshot(run_id):
        state["snapshot_calls"].append(run_id)
        return state["snapshots"].get(run_id, {"status": "done", "session_id": ""})

    monkeypatch.setattr(a2a_bridge.chat_runs, "start_run", fake_start_run)
    monkeypatch.setattr(a2a_bridge.chat_runs, "subscribe", fake_subscribe)
    monkeypatch.setattr(a2a_bridge.chat_runs, "cancel", fake_cancel)
    monkeypatch.setattr(a2a_bridge.chat_runs, "snapshot", fake_snapshot)
    monkeypatch.setattr(
        a2a_bridge, "_final_reply", lambda session_id: _async_value("最终回复")
    )
    a2a_bridge.invalidate(None)
    return state


async def _async_value(value):
    return value


async def _setup_key(client, headers, *, agent_id, scenario_id, whitelist=None, can_reason=False):
    resp = await client.post(
        "/api/api-keys",
        headers=headers,
        json={
            "name": "a2a-srv-key",
            "allowed_agent_ids": [agent_id],
            "allowed_scenario_ids": [scenario_id],
            "allowed_a2a_scenario_ids": whitelist if whitelist is not None else [scenario_id],
            "can_control_reasoning": can_reason,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["key"]


async def test_a2a_card_anonymous_ok(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "card")
        resp = await client.get(f"/v1/a2a/{slug}/.well-known/agent-card.json")
        assert resp.status_code == 200, resp.text
        card = resp.json()
        assert card["name"] == "助手-card"
        assert card["description"] == "说明"
        assert card["capabilities"]["streaming"] is True
        assert card["skills"][0]["id"] == slug
        assert card["supportedInterfaces"][0]["url"].endswith(f"/v1/a2a/{slug}")
        assert card["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"

        missing = await client.get("/v1/a2a/nosuchslug/.well-known/agent-card.json")
        assert missing.status_code == 404


async def test_a2a_card_fields_camelcase(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "camel")
        resp = await client.get(f"/v1/a2a/{slug}/.well-known/agent-card.json")
        card = resp.json()
        assert "defaultInputModes" in card
        assert "defaultOutputModes" in card
        assert "securitySchemes" in card
        assert "supportedInterfaces" in card

        def assert_camel(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    assert "_" not in key, key
                    assert_camel(item)
            elif isinstance(value, list):
                for item in value:
                    assert_camel(item)

        assert_camel(card)


async def test_a2a_rpc_unauthorized_403(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "deny")
        # No token -> 401
        r1 = await client.post(
            f"/v1/a2a/{slug}",
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params()},
        )
        assert r1.status_code == 401, r1.text
        # Key without whitelist -> 403
        key = await _setup_key(
            client, headers, agent_id=agent_id, scenario_id=scenario_id, whitelist=[]
        )
        r2 = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params()},
        )
        assert r2.status_code == 403, r2.text


async def test_a2a_rpc_unknown_slug_404(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "unk")
        key = await _setup_key(
            client, headers, agent_id=agent_id, scenario_id=scenario_id
        )
        resp = await client.post(
            "/v1/a2a/doesnotexist",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params()},
        )
        assert resp.status_code == 404, resp.text


async def test_a2a_message_send_creates_task(monkeypatch) -> None:
    state = _patch_chat_runs(monkeypatch)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "send")
        key = await _setup_key(client, headers, agent_id=agent_id, scenario_id=scenario_id)
        resp = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params("查订单")},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "result" in body, body
        task = body["result"]
        assert task["status"]["state"] == "completed"
        assert task["id"]
        assert task["contextId"]
        assert task["metadata"].get("run_id") == "run-1"
        assert state["params"][0].message == "查订单"
        assert state["params"][0].reasoning_level is None

        from app.core.database import SessionLocal
        from app.models.a2a_task import A2aTask

        async with SessionLocal() as db:
            row = (
                await db.execute(
                    __import__("sqlalchemy").select(A2aTask).where(
                        A2aTask.task_id == task["id"]
                    )
                )
            ).scalar_one_or_none()
            assert row is not None
            assert row.run_id == "run-1"
            assert row.scenario_id == scenario_id


async def test_a2a_message_stream_events(monkeypatch) -> None:
    events = [
        (1, "step", {"summary": "正在处理"}),
        (2, "thinking", {"call_point": "planner", "stage": "planner", "text": "思考一下"}),
        (3, "delta", {"text": "你好", "segment_id": "s", "intent_type": "chat", "index": 0}),
        (4, "done", {}),
    ]
    _patch_chat_runs(monkeypatch, events=events)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "stream")
        key = await _setup_key(client, headers, agent_id=agent_id, scenario_id=scenario_id)
        resp = await client.post(
            f"/v1/a2a/{slug}",
            headers={**key_headers(key), "Accept": "text/event-stream"},
            json={"jsonrpc": "2.0", "id": "9", "method": "message/stream",
                  "params": _msg_params("流式")},
        )
        assert resp.status_code == 200, resp.text
        assert "text/event-stream" in resp.headers.get("content-type", "")
        text = resp.text
        assert "status-update" in text
        assert "artifact-update" in text
        assert "completed" in text
        assert "你好" in text


async def test_a2a_tasks_get_via_mapping(monkeypatch) -> None:
    state = _patch_chat_runs(monkeypatch)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "get")
        key = await _setup_key(client, headers, agent_id=agent_id, scenario_id=scenario_id)
        sent = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params("查询")},
        )
        task_id = sent.json()["result"]["id"]
        assert task_id != "run-1"
        got = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "2", "method": "tasks/get",
                  "params": {"id": task_id}},
        )
        assert got.status_code == 200, got.text
        result = got.json()["result"]
        assert result["id"] == task_id
        assert result["status"]["state"] == "completed"
        assert any(
            part.get("text") == "最终回复"
            for art in result.get("artifacts", [])
            for part in art.get("parts", [])
        )
        assert "run-1" in state["snapshot_calls"]


async def test_a2a_tasks_get_after_restart(monkeypatch) -> None:
    _patch_chat_runs(monkeypatch)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "restart")
        key = await _setup_key(client, headers, agent_id=agent_id, scenario_id=scenario_id)
        sent = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params("重启")},
        )
        task_id = sent.json()["result"]["id"]
        # Simulate a process restart: clear cached handlers, mapping stays in DB.
        a2a_bridge.invalidate(None)
        got = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "2", "method": "tasks/get",
                  "params": {"id": task_id}},
        )
        assert got.status_code == 200, got.text
        assert got.json()["result"]["id"] == task_id
        assert got.json()["result"]["status"]["state"] == "completed"


async def test_a2a_continuation_updates_mapping(monkeypatch) -> None:
    state = _patch_chat_runs(monkeypatch)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "cont")
        key = await _setup_key(client, headers, agent_id=agent_id, scenario_id=scenario_id)
        first = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params("第一轮")},
        )
        first_task = first.json()["result"]
        context_id = first_task["contextId"]

        second = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "2", "method": "message/send",
                  "params": _msg_params("第二轮", context_id=context_id)},
        )
        assert second.status_code == 200, second.text
        second_task = second.json()["result"]
        assert second_task["id"] != first_task["id"]
        assert second_task["contextId"] == context_id
        # Continuation runs on the same session, new run.
        assert state["params"][1].session_id == state["params"][0].session_id
        assert state["params"][1].message == "第二轮"

        from sqlalchemy import select

        from app.core.database import SessionLocal
        from app.models.a2a_task import A2aTask

        async with SessionLocal() as db:
            rows = (await db.execute(select(A2aTask))).scalars().all()
            by_task = {row.task_id: row.run_id for row in rows}
        assert by_task[first_task["id"]] == "run-1"
        assert by_task[second_task["id"]] == "run-2"

        got = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "3", "method": "tasks/get",
                  "params": {"id": second_task["id"]}},
        )
        assert got.status_code == 200
        assert "run-2" in state["snapshot_calls"]


async def test_a2a_tasks_cancel(monkeypatch) -> None:
    state = _patch_chat_runs(monkeypatch, hang=True)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "cancel")
        key = await _setup_key(client, headers, agent_id=agent_id, scenario_id=scenario_id)
        state["snapshots"]["run-1"] = {"status": "running", "session_id": ""}

        send_task = asyncio.create_task(
            client.post(
                f"/v1/a2a/{slug}",
                headers=key_headers(key),
                json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                      "params": _msg_params("取消我")},
            )
        )
        for _ in range(200):
            if state["params"]:
                break
            await asyncio.sleep(0.01)
        assert state["params"], "start_run not called"
        # Find task id created for this run via mapping table.
        from sqlalchemy import select

        from app.core.database import SessionLocal
        from app.models.a2a_task import A2aTask

        task_id = ""
        for _ in range(200):
            async with SessionLocal() as db:
                row = (await db.execute(select(A2aTask))).scalars().first()
            if row is not None:
                task_id = row.task_id
                break
            await asyncio.sleep(0.01)
        assert task_id

        cancel_resp = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "2", "method": "tasks/cancel",
                  "params": {"id": task_id}},
        )
        assert cancel_resp.status_code == 200, cancel_resp.text
        send_resp = await asyncio.wait_for(send_task, timeout=5)
        assert send_resp.status_code == 200, send_resp.text
        assert "run-1" in state["cancelled"]
        result = cancel_resp.json().get("result") or {}
        assert result.get("status", {}).get("state") == "canceled"


async def test_a2a_reasoning_gate(monkeypatch) -> None:
    state = _patch_chat_runs(monkeypatch)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "gate")
        key_no = await _setup_key(
            client, headers, agent_id=agent_id, scenario_id=scenario_id, can_reason=False
        )
        await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key_no),
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params("关闸", metadata={"reasoning_level": "high"})},
        )
        assert state["params"][-1].reasoning_level in (None, "")

        key_yes = await _setup_key(
            client, headers, agent_id=agent_id, scenario_id=scenario_id, can_reason=True
        )
        await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key_yes),
            json={"jsonrpc": "2.0", "id": "2", "method": "message/send",
                  "params": _msg_params("开闸", metadata={"reasoning_level": "high"})},
        )
        assert state["params"][-1].reasoning_level == "high"

        # Invalid level is ignored (falls back to scenario config).
        await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key_yes),
            json={"jsonrpc": "2.0", "id": "3", "method": "message/send",
                  "params": _msg_params("非法档位", metadata={"reasoning_level": "extreme"})},
        )
        assert state["params"][-1].reasoning_level in (None, "")


async def test_a2a_depth_rejects_third_hop(monkeypatch) -> None:
    state = _patch_chat_runs(monkeypatch)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, slug = await _exposed_setup(client, headers, monkeypatch, "depth")
        key = await _setup_key(client, headers, agent_id=agent_id, scenario_id=scenario_id)
        resp = await client.post(
            f"/v1/a2a/{slug}",
            headers=key_headers(key),
            json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                  "params": _msg_params("第三跳", metadata={"a2a_depth": "2"})},
        )
        assert resp.status_code == 200, resp.text
        result = resp.json()["result"]
        assert result["status"]["state"] == "rejected"
        assert not state["params"], "executor must not start a run when depth >= 2"
