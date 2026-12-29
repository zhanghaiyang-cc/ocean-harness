"""Workstation config snapshot: identity scoping, optimistic locking, validation."""

from __future__ import annotations

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.database import SessionLocal
from app.main import app
from app.models.workstation_config import WorkstationConfig
from app.services.auth import AuthService
from tests.open_api_helpers import key_headers, login

CONFIG = {
    "pluginFavorites": [{"name": "dsh-demo", "title": "Demo"}],
    "schedules": [
        {
            "id": "s1",
            "name": "巡检",
            "instruction": "看看内存",
            "rule": {"type": "daily", "time": "09:00"},
        }
    ],
    "skills": [],
    "mcpTools": {"g1": ["t1"]},
    "knowledgeBases": ["kb1"],
}


@pytest_asyncio.fixture
async def client(prepared_db):
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _workstation_key(
    client: AsyncClient, headers: dict, name: str = "cfg-ws-key"
) -> str:
    response = await client.post(
        "/api/api-keys",
        headers=headers,
        json={
            "name": name,
            "allowed_operations": [],
            "allowed_agent_ids": [],
            "allowed_scenario_ids": [],
            "workstation_enabled": True,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["key"]


async def _seed(client: AsyncClient) -> tuple[dict, str, str, str]:
    """Admin headers + workstation key + derived user id + key id."""
    headers = await login(client)
    key = await _workstation_key(client, headers)
    me = await client.get("/v1/me", headers=key_headers(key))
    assert me.status_code == 200, me.text
    return headers, key, me.json()["userId"], me.json()["apiKeyId"]


async def _put(client: AsyncClient, key: str, body: dict):
    return await client.put("/v1/workstation/config", headers=key_headers(key), json=body)


def _payload(**overrides) -> dict:
    body = {"baseRevision": 0, "schemaVersion": 1, "config": CONFIG}
    body.update(overrides)
    return body


async def test_get_empty_then_put_lifecycle(client: AsyncClient):
    _headers, key, user_id, key_id = await _seed(client)

    empty = await client.get("/v1/workstation/config", headers=key_headers(key))
    assert empty.status_code == 200, empty.text
    assert empty.json() == {
        "revision": 0,
        "schemaVersion": 0,
        "config": None,
        "updatedAt": None,
    }

    created = await _put(
        client,
        key,
        _payload(
            deviceId="dev-1",
            deviceName="MacBook",
            clientVersion="1.2.0",
        ),
    )
    assert created.status_code == 200, created.text
    saved = created.json()
    assert saved["revision"] == 1
    assert saved["schemaVersion"] == 1
    assert saved["updatedAt"]

    fetched = await client.get("/v1/workstation/config", headers=key_headers(key))
    assert fetched.status_code == 200, fetched.text
    data = fetched.json()
    assert data["revision"] == 1
    assert data["schemaVersion"] == 1
    assert data["config"] == CONFIG
    assert data["updatedAt"]

    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(WorkstationConfig).where(WorkstationConfig.user_id == user_id)
            )
        ).scalar_one()
        assert row.api_key_id == key_id
        assert row.device_id == "dev-1"
        assert row.device_name == "MacBook"
        assert row.client_version == "1.2.0"

    updated_config = {**CONFIG, "knowledgeBases": ["kb2"]}
    second = await _put(client, key, _payload(baseRevision=1, config=updated_config))
    assert second.status_code == 200, second.text
    assert second.json()["revision"] == 2

    fetched = await client.get("/v1/workstation/config", headers=key_headers(key))
    assert fetched.json()["config"] == updated_config


async def test_revision_conflicts(client: AsyncClient):
    _headers, key, _user_id, _key_id = await _seed(client)

    first_write_wrong_base = await _put(client, key, _payload(baseRevision=5))
    assert first_write_wrong_base.status_code == 409, first_write_wrong_base.text

    assert (await _put(client, key, _payload())).status_code == 200
    stale = await _put(client, key, _payload(baseRevision=0))
    assert stale.status_code == 409, stale.text
    assert (await _put(client, key, _payload(baseRevision=1))).status_code == 200

    missing_base = await client.put(
        "/v1/workstation/config",
        headers=key_headers(key),
        json={"schemaVersion": 1, "config": CONFIG},
    )
    assert missing_base.status_code == 400, missing_base.text


async def test_schema_version_guard(client: AsyncClient):
    _headers, key, _user_id, _key_id = await _seed(client)

    assert (await _put(client, key, _payload(schemaVersion=2))).status_code == 200

    downgrade = await _put(client, key, _payload(baseRevision=1, schemaVersion=1))
    assert downgrade.status_code == 409, downgrade.text

    same = await _put(client, key, _payload(baseRevision=1, schemaVersion=2))
    assert same.status_code == 200, same.text
    assert same.json()["revision"] == 2


async def test_config_validation(client: AsyncClient):
    _headers, key, _user_id, _key_id = await _seed(client)

    unknown_section = await _put(client, key, _payload(config={"secret": []}))
    assert unknown_section.status_code == 400, unknown_section.text

    wrong_type = await _put(client, key, _payload(config={"mcpTools": []}))
    assert wrong_type.status_code == 400, wrong_type.text

    bad_schema = await _put(client, key, _payload(schemaVersion=0))
    assert bad_schema.status_code == 400, bad_schema.text

    oversized = await _put(
        client, key, _payload(config={"knowledgeBases": ["x" * (600 * 1024)]})
    )
    assert oversized.status_code == 400, oversized.text

    fetched = await client.get("/v1/workstation/config", headers=key_headers(key))
    assert fetched.json()["config"] is None


async def test_users_are_isolated(client: AsyncClient):
    headers, key_a, user_a, _ = await _seed(client)
    key_b = await _workstation_key(client, headers, name="cfg-ws-key-b")
    me_b = await client.get("/v1/me", headers=key_headers(key_b))
    assert me_b.status_code == 200, me_b.text
    user_b = me_b.json()["userId"]
    assert user_b != user_a

    assert (await _put(client, key_a, _payload(config={"knowledgeBases": ["kb-a"]}))).status_code == 200

    other = await client.get("/v1/workstation/config", headers=key_headers(key_b))
    assert other.status_code == 200, other.text
    assert other.json()["revision"] == 0
    assert other.json()["config"] is None

    assert (
        await _put(client, key_b, _payload(config={"knowledgeBases": ["kb-b"]}))
    ).status_code == 200

    a_view = await client.get("/v1/workstation/config", headers=key_headers(key_a))
    b_view = await client.get("/v1/workstation/config", headers=key_headers(key_b))
    assert a_view.json()["config"] == {"knowledgeBases": ["kb-a"]}
    assert b_view.json()["config"] == {"knowledgeBases": ["kb-b"]}
