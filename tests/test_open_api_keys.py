from __future__ import annotations

from open_api_helpers import (
    api_client,
    create_agent_and_scenario,
    create_key,
    login,
)

from app.core.database import SessionLocal
from app.models.api_key import ApiKey
from app.services.api_keys import hash_key
from app.services.end_user_ids import ensure_external_user, find_external_user


async def test_create_key_returns_plaintext_once_and_list_hides_it() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "keys")
        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id]
        )

        assert created["key"].startswith("oh_")
        assert created["key_prefix"] == created["key"][:12]
        assert created["is_active"] is True
        assert created["allowed_agent_ids"] == [agent_id]
        assert created["allowed_scenario_ids"] == [scenario_id]

        async with SessionLocal() as db:
            row = await db.get(ApiKey, created["id"])
            assert row is not None
            assert row.key_hash == hash_key(created["key"])
            assert row.key_hash != created["key"]

        listing = await client.get("/api/api-keys", headers=headers)
        assert listing.status_code == 200
        item = listing.json()["items"][0]
        assert "key" not in item
        assert item["key_prefix"] == created["key_prefix"]


async def test_revoke_and_activate_key() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "revoke")
        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id]
        )

        revoked = await client.post(
            f"/api/api-keys/{created['id']}/revoke", headers=headers
        )
        assert revoked.status_code == 200
        assert revoked.json()["is_active"] is False
        assert revoked.json()["revoked_at"] is not None

        activated = await client.post(
            f"/api/api-keys/{created['id']}/activate", headers=headers
        )
        assert activated.status_code == 200
        assert activated.json()["is_active"] is True
        assert activated.json()["revoked_at"] is None


async def test_rotate_keeps_end_user_identity() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "rotate")
        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id]
        )
        key_id = created["id"]
        old_key = created["key"]

        async with SessionLocal() as db:
            old_hash = (await db.get(ApiKey, key_id)).key_hash
        old_ref = "ohapp_" + old_hash[:40]
        async with SessionLocal() as db:
            user, created_user = await ensure_external_user(
                db, api_key_id=key_id, external_user_id=old_ref, source="open_api"
            )
            await db.commit()
            user_id = user.id
        assert created_user is True

        rotated = await client.post(f"/api/api-keys/{key_id}/rotate", headers=headers)
        assert rotated.status_code == 200, rotated.text
        payload = rotated.json()
        assert payload["id"] == key_id
        assert payload["key"].startswith("oh_")
        assert payload["key"] != old_key
        assert payload["key_prefix"] == payload["key"][:12]
        assert payload["is_active"] is True
        assert payload["allowed_agent_ids"] == [agent_id]
        assert payload["allowed_scenario_ids"] == [scenario_id]

        # New secret authenticates and lands on the SAME end-user row.
        new_ref = "ohapp_" + (await _key_hash(key_id))[:40]
        async with SessionLocal() as db:
            same_user = await find_external_user(
                db, api_key_id=key_id, external_user_id=new_ref
            )
        assert same_user is not None
        assert same_user.id == user_id
        async with SessionLocal() as db:
            stale = await find_external_user(
                db, api_key_id=key_id, external_user_id=old_ref
            )
        assert stale is None


async def _key_hash(key_id: str) -> str:
    async with SessionLocal() as db:
        return (await db.get(ApiKey, key_id)).key_hash


async def test_public_operations_are_not_granted_to_keys() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "public")
        created = await create_key(
            client,
            headers,
            agent_ids=[agent_id],
            scenario_ids=[scenario_id],
            operations=["openHealth", "openListAgents", "openGetLatestAppRelease"],
        )
        assert created["allowed_operations"] == ["openListAgents"]

        updated = await client.put(
            f"/api/api-keys/{created['id']}",
            headers=headers,
            json={"allowed_operations": ["openHealth", "openListAgents"]},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["allowed_operations"] == ["openListAgents"]

        docs = await client.get("/api/api-docs", headers=headers)
        assert docs.status_code == 200
        public_ids = {
            op["operationId"]
            for op in docs.json()["operations"]
            if op["authScheme"] == "none"
        }
        assert "openHealth" in public_ids
        assert "openGetLatestAppRelease" in public_ids


async def test_delete_key_requires_revoked_and_removes_row() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await create_agent_and_scenario(client, headers, "del")
        created = await create_key(
            client, headers, agent_ids=[agent_id], scenario_ids=[scenario_id], name="del-key"
        )

        active = await client.delete(f"/api/api-keys/{created['id']}", headers=headers)
        assert active.status_code == 400
        assert "已吊销" in active.json()["detail"]

        await client.post(f"/api/api-keys/{created['id']}/revoke", headers=headers)
        deleted = await client.delete(f"/api/api-keys/{created['id']}", headers=headers)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json() == {"ok": True}

        again = await client.delete(f"/api/api-keys/{created['id']}", headers=headers)
        assert again.status_code == 404

        listed = await client.get("/api/api-keys", headers=headers, params={"limit": 100})
        ids = [item["id"] for item in listed.json()["items"]]
        assert created["id"] not in ids


