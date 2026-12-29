"""Workstation collaboration: identity isolation, switches, command lifecycle."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.database import SessionLocal
from app.main import app
from app.models.base import utcnow
from app.models.collaboration import CollabCommand, CollabDevice, CollabEvent
from app.services import collaboration as collab
from app.services.auth import AuthService
from tests.open_api_helpers import key_headers, login

DEVICE_ID = "dev-collab-1"
COLLAB_OPERATIONS = [
    "openCollabListDevices",
    "openCollabGetState",
    "openCollabCreateSession",
    "openCollabSendMessage",
    "openCollabGetSessionHistory",
    "openCollabDeleteSession",
    "openCollabRenameSession",
    "openCollabPinSession",
    "openCollabArchiveSession",
    "openCollabMarkSessionRead",
    "openCollabListModels",
    "openCollabGetCommand",
    "openCollabRequestArtifact",
    "openCollabHeartbeat",
    "openCollabStreamEvents",
]


@pytest_asyncio.fixture
async def client(prepared_db):
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _workstation_key(client: AsyncClient, headers: dict) -> str:
    response = await client.post(
        "/api/api-keys",
        headers=headers,
        json={
            "name": "collab-ws-key",
            "allowed_operations": COLLAB_OPERATIONS,
            "allowed_agent_ids": [],
            "allowed_scenario_ids": [],
            "workstation_enabled": True,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["key"]


async def _register_device(
    *,
    api_key_id: str,
    user_id: str,
    device_id: str = DEVICE_ID,
    enabled: bool = True,
    allow_send: bool = True,
    allow_delete: bool = True,
    online: bool = True,
) -> CollabDevice:
    async with SessionLocal() as session:
        device = CollabDevice(
            api_key_id=api_key_id,
            user_id=user_id,
            device_id=device_id,
            name="测试工作站",
            collab_enabled=enabled,
            allow_send_task=allow_send,
            allow_delete_session=allow_delete,
            last_heartbeat_at=utcnow() if online else utcnow() - timedelta(hours=1),
        )
        session.add(device)
        await session.commit()
        await session.refresh(device)
        return device


async def _seed(client: AsyncClient) -> tuple[dict, str, str]:
    """Admin headers + workstation key + the key-derived terminal user id."""
    headers = await login(client)
    key = await _workstation_key(client, headers)
    me = await client.get("/v1/me", headers=key_headers(key))
    assert me.status_code == 200, me.text
    return headers, key, me.json()["userId"]


async def test_heartbeat_and_device_listing(client: AsyncClient) -> None:
    headers, key, user_id = await _seed(client)
    await _register_device(api_key_id=(await _key_id(key)), user_id=user_id)
    beat = await client.post(
        "/open/v1/collab/heartbeat",
        headers=key_headers(key),
        json={"userId": user_id, "deviceId": "phone-1"},
    )
    assert beat.status_code == 200, beat.text
    devices = await client.get(
        "/open/v1/collab/devices", headers=key_headers(key), params={"userId": user_id}
    )
    assert devices.status_code == 200, devices.text
    items = devices.json()["items"]
    assert len(items) == 1
    assert items[0]["deviceId"] == DEVICE_ID
    assert items[0]["online"] is True
    assert items[0]["collaboration"]["enabled"] is True


async def _key_id(key: str) -> str:
    from app.services.api_keys import ApiKeyService

    async with SessionLocal() as session:
        row = await ApiKeyService(session).authenticate(key)
        return row.id


async def test_command_lifecycle_and_events(client: AsyncClient) -> None:
    headers, key, user_id = await _seed(client)
    key_id = await _key_id(key)
    await _register_device(api_key_id=key_id, user_id=user_id)

    async def fake_workstation():
        # Wait for the command row, then resolve it like a real workstation would.
        for _ in range(200):
            async with SessionLocal() as session:
                row = (
                    await session.execute(
                        select(CollabCommand).where(
                            CollabCommand.user_id == user_id,
                            CollabCommand.kind == "send_message",
                        )
                    )
                ).scalar_one_or_none()
                if row is not None:
                    await collab.finish_command(
                        session,
                        user_id=user_id,
                        device_id=DEVICE_ID,
                        command_id=row.id,
                        ok=True,
                        result={"taskId": "task-1", "queued": False},
                        error="",
                    )
                    await session.commit()
                    return
            await asyncio.sleep(0.02)
        raise AssertionError("command never created")

    worker = asyncio.create_task(fake_workstation())
    response = await client.post(
        "/open/v1/collab/sessions/task-1/messages",
        headers=key_headers(key),
        json={"userId": user_id, "deviceId": DEVICE_ID, "text": "继续"},
    )
    await worker
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "done"
    assert body["result"]["taskId"] == "task-1"

    # command_result event is durable and replayable via the events cursor.
    async with SessionLocal() as session:
        events = (
            await session.execute(
                select(CollabEvent).where(CollabEvent.user_id == user_id)
            )
        ).scalars().all()
    assert any(event.kind == "command_result" for event in events)

    polled = await client.get(
        f"/open/v1/collab/commands/{body['commandId']}",
        headers=key_headers(key),
        params={"userId": user_id},
    )
    assert polled.status_code == 200
    assert polled.json()["status"] == "done"


def test_ws_register_command_roundtrip(prepared_db) -> None:
    """Real WS handshake via TestClient: register → command push → result."""
    from fastapi.testclient import TestClient

    with TestClient(app) as tc:
        admin = tc.post(
            "/api/auth/login", json={"username": "admin", "password": "admin123"}
        ).json()
        headers = {"Authorization": f"Bearer {admin['access_token']}"}
        created = tc.post(
            "/api/api-keys",
            headers=headers,
            json={
                "name": "ws-collab-key",
                "allowed_operations": COLLAB_OPERATIONS,
                "allowed_agent_ids": [],
                "allowed_scenario_ids": [],
                "workstation_enabled": True,
            },
        ).json()
        key = created["key"]
        me = tc.get("/v1/me", headers={"X-API-Key": key}).json()
        user_id = me["userId"]

        with tc.websocket_connect(
            f"/v1/workstation/collab?apiKey={key}&deviceId={DEVICE_ID}"
        ) as ws:
            ws.send_json(
                {
                    "type": "register",
                    "deviceId": DEVICE_ID,
                    "name": "WS 工作站",
                    "collaboration": {
                        "enabled": True,
                        "allowCreateSession": True,
                        "allowDeleteSession": True,
                        "allowSendTask": True,
                    },
                }
            )
            assert ws.receive_json()["type"] == "registered"

            devices = tc.get(
                "/open/v1/collab/devices",
                headers={"X-API-Key": key},
                params={"userId": user_id},
            ).json()["items"]
            assert devices[0]["online"] is True

            # App sends a message; the workstation receives the command frame.
            import threading

            result: dict = {}

            def app_send():
                result["response"] = tc.post(
                    "/open/v1/collab/sessions/task-9/messages",
                    headers={"X-API-Key": key},
                    json={
                        "userId": user_id,
                        "deviceId": DEVICE_ID,
                        "text": "从 App 发来的消息",
                    },
                ).json()

            thread = threading.Thread(target=app_send)
            thread.start()
            frame = ws.receive_json()
            assert frame["type"] == "command"
            assert frame["kind"] == "send_message"
            assert frame["payload"]["text"] == "从 App 发来的消息"
            ws.send_json(
                {
                    "type": "command_result",
                    "deviceId": DEVICE_ID,
                    "commandId": frame["commandId"],
                    "ok": True,
                    "result": {"taskId": "task-9", "queued": False},
                }
            )
            thread.join(timeout=20)
            assert result["response"]["status"] == "done"

            # Summary frames become durable events for the App SSE stream.
            ws.send_json(
                {
                    "type": "summary",
                    "deviceId": DEVICE_ID,
                    "taskId": "task-9",
                    "seq": 1,
                    "rows": [{"kind": "status", "status": "running"}],
                }
            )
            ws.send_json({"type": "heartbeat", "deviceId": DEVICE_ID})
        # Socket closed, but presence stays online within the heartbeat window;
        # the command is persisted as pending for reconnect delivery.
        after_close = tc.post(
            "/open/v1/collab/sessions/task-9/messages",
            headers={"X-API-Key": key},
            json={"userId": user_id, "deviceId": DEVICE_ID, "text": "还在吗"},
        )
        assert after_close.status_code == 200
        assert after_close.json()["status"] == "pending"


async def test_session_history_endpoint_returns_workstation_rows(client: AsyncClient) -> None:
    headers, key, user_id = await _seed(client)
    key_id = await _key_id(key)
    await _register_device(api_key_id=key_id, user_id=user_id)
    expected = [
        {"kind": "user", "taskId": "task-h", "seq": 1, "text": "帮我检查目录"},
        {"kind": "thought", "taskId": "task-h", "seq": 2, "messageId": "m1", "text": "先列文件"},
        {"kind": "tool", "taskId": "task-h", "seq": 3, "toolCallId": "t1", "title": "bash", "status": "completed", "input": "ls -la", "result": "a.txt"},
        {"kind": "assistant", "taskId": "task-h", "seq": 4, "messageId": "m2", "text": "目录里只有 a.txt", "truncated": False},
    ]

    async def fake_workstation():
        for _ in range(200):
            async with SessionLocal() as session:
                row = (
                    await session.execute(
                        select(CollabCommand).where(
                            CollabCommand.user_id == user_id,
                            CollabCommand.kind == "session_history",
                        )
                    )
                ).scalar_one_or_none()
                if row is not None:
                    await collab.finish_command(
                        session,
                        user_id=user_id,
                        device_id=DEVICE_ID,
                        command_id=row.id,
                        ok=True,
                        result={"taskId": "task-h", "rows": expected},
                        error="",
                    )
                    await session.commit()
                    return
            await asyncio.sleep(0.02)
        raise AssertionError("history command never created")

    worker = asyncio.create_task(fake_workstation())
    response = await client.get(
        "/open/v1/collab/sessions/task-h/history",
        headers=key_headers(key),
        params={"userId": user_id, "deviceId": DEVICE_ID},
    )
    await worker
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["taskId"] == "task-h"
    assert body["rows"] == expected
    assert body["command"]["kind"] == "session_history"


async def _resolve_command(user_id: str, kind: str, result: dict, device_id: str = DEVICE_ID) -> dict:
    for _ in range(200):
        async with SessionLocal() as session:
            row = (
                await session.execute(
                    select(CollabCommand)
                    .where(
                        CollabCommand.user_id == user_id,
                        CollabCommand.kind == kind,
                        CollabCommand.status.in_(("pending", "dispatched")),
                    )
                    .order_by(CollabCommand.id.desc())
                )
            ).scalars().first()
            if row is not None:
                payload = row.payload or {}
                await collab.finish_command(
                    session,
                    user_id=user_id,
                    device_id=device_id,
                    command_id=row.id,
                    ok=True,
                    result=result,
                    error="",
                )
                await session.commit()
                return payload
        await asyncio.sleep(0.02)
    raise AssertionError(f"{kind} command never created")


async def test_session_management_commands(client: AsyncClient) -> None:
    collab.hub._waiters.clear()
    collab.hub._results.clear()
    headers, key, user_id = await _seed(client)
    key_id = await _key_id(key)
    await _register_device(api_key_id=key_id, user_id=user_id)

    async def run(kind: str, request_coro, expected_payload: dict, result: dict) -> None:
        worker = asyncio.create_task(_resolve_command(user_id, kind, result))
        response = await request_coro
        payload = await worker
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "done"
        for field, value in expected_payload.items():
            assert payload[field] == value

    brief = {"id": "task-m", "title": "新名字", "pinnedAt": 1, "unread": False}
    await run(
        "rename_session",
        client.patch(
            "/open/v1/collab/sessions/task-m",
            headers=key_headers(key),
            json={"userId": user_id, "deviceId": DEVICE_ID, "title": "新名字"},
        ),
        {"taskId": "task-m", "title": "新名字"},
        {"task": brief},
    )
    await run(
        "pin_session",
        client.put(
            "/open/v1/collab/sessions/task-m/pin",
            headers=key_headers(key),
            json={"userId": user_id, "deviceId": DEVICE_ID, "pinned": True},
        ),
        {"taskId": "task-m", "pinned": True},
        {"task": brief},
    )
    await run(
        "archive_session",
        client.post(
            "/open/v1/collab/sessions/task-m/archive",
            headers=key_headers(key),
            params={"userId": user_id, "deviceId": DEVICE_ID},
        ),
        {"taskId": "task-m"},
        {"task": brief},
    )
    await run(
        "mark_read",
        client.post(
            "/open/v1/collab/sessions/task-m/read",
            headers=key_headers(key),
            params={"userId": user_id, "deviceId": DEVICE_ID},
        ),
        {"taskId": "task-m"},
        {"task": brief},
    )
    await run(
        "create_session",
        client.post(
            "/open/v1/collab/sessions",
            headers=key_headers(key),
            json={
                "userId": user_id,
                "deviceId": DEVICE_ID,
                "workspaceId": "",
                "goal": "跑一下",
                "model": '["p","m"]',
            },
        ),
        {"goal": "跑一下", "model": '["p","m"]'},
        {"task": brief},
    )
    models = [{"value": '["p","m"]', "label": "m", "group": "p", "groupLabel": "P"}]
    worker = asyncio.create_task(_resolve_command(user_id, "list_models", {"models": models}))
    response = await client.get(
        "/open/v1/collab/models",
        headers=key_headers(key),
        params={"userId": user_id, "deviceId": DEVICE_ID},
    )
    await worker
    assert response.status_code == 200, response.text
    assert response.json()["models"] == models


async def test_management_commands_require_delete_switch(client: AsyncClient) -> None:
    headers, key, user_id = await _seed(client)
    key_id = await _key_id(key)
    read_only_device = "dev-collab-ro"
    await _register_device(
        api_key_id=key_id,
        user_id=user_id,
        device_id=read_only_device,
        allow_delete=False,
    )

    rename = await client.patch(
        f"/open/v1/collab/sessions/task-m",
        headers=key_headers(key),
        json={"userId": user_id, "deviceId": read_only_device, "title": "x"},
    )
    assert rename.status_code == 403, rename.text
    archive = await client.post(
        "/open/v1/collab/sessions/task-m/archive",
        headers=key_headers(key),
        params={"userId": user_id, "deviceId": read_only_device},
    )
    assert archive.status_code == 403, archive.text

    # list_models is read-only and stays available when the delete switch is off.
    models = [{"value": '["p","m"]', "label": "m"}]
    worker = asyncio.create_task(
        _resolve_command(user_id, "list_models", {"models": models}, device_id=read_only_device)
    )
    response = await client.get(
        "/open/v1/collab/models",
        headers=key_headers(key),
        params={"userId": user_id, "deviceId": read_only_device},
    )
    await worker
    assert response.status_code == 200, response.text
    assert response.json()["models"] == models


