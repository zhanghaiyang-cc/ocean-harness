from __future__ import annotations

import asyncio
import hashlib
import io
import uuid
import zipfile

import pytest
from open_api_helpers import api_client, login

from app.core.config import settings
from app.core.errors import ServiceError
from app.models.skill import Skill
from app.services import skill_packages as sp
from app.services import skills as skills_module


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.fail_delete = False

    def put(self, key: str, data: bytes) -> None:
        self.objects[key] = data

    async def stat(self, key: str) -> dict:
        data = self.objects[key]
        return {
            "size": len(data),
            "content_type": "application/zip",
            "last_modified": "",
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    async def get_bytes(self, key: str, *, max_bytes: int | None = None) -> bytes:
        return self.objects[key]

    def url_for(self, key: str, expires_seconds: int | None = None):
        return f"https://oss.test/{key}", "2099-01-01T00:00:00+00:00"

    async def delete_keys(self, keys: list[str]) -> int:
        if self.fail_delete:
            raise RuntimeError("oss down")
        for key in keys:
            self.objects.pop(key, None)
        self.deleted.extend(keys)
        return len(keys)


@pytest.fixture
def fake_oss(monkeypatch):
    storage = FakeStorage()
    monkeypatch.setattr(sp, "get_oss_storage", lambda: storage)
    monkeypatch.setattr(skills_module, "get_oss_storage", lambda: storage)
    monkeypatch.setattr(settings, "oss_enabled", True)
    monkeypatch.setattr(settings, "oss_endpoint", "https://oss-cn-test.aliyuncs.com")
    monkeypatch.setattr(settings, "oss_bucket", "oh-test-bucket")
    monkeypatch.setattr(settings, "oss_access_key_id", "test-ak")
    monkeypatch.setattr(settings, "oss_access_key_secret", "test-sk")
    monkeypatch.setattr(settings, "oss_security_token", "")
    return storage


def _zip(slug: str = "demo-skill", description: str = "示例") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "SKILL.md",
            f"---\nname: {slug}\ndescription: {description}\n---\n\n# 正文\n",
        )
    return buffer.getvalue()


async def _upload(client, headers, storage, data: bytes, *, version="1.0.0"):
    upload_id = uuid.uuid4().hex
    sha = hashlib.sha256(data).hexdigest()
    policy = await client.post(
        "/api/skills/upload-policy",
        headers=headers,
        json={"upload_id": upload_id, "file_name": "skill.zip", "sha256": sha},
    )
    assert policy.status_code == 200, policy.text
    oss_key = policy.json()["oss_key"]
    storage.put(oss_key, data)
    registered = await client.post(
        "/api/skills/packages",
        headers=headers,
        json={
            "upload_id": upload_id,
            "version": version,
            "sha256": sha,
            "size_bytes": len(data),
            "file_name": "skill.zip",
        },
    )
    assert registered.status_code == 200, registered.text
    return registered.json()["skill_id"], oss_key


async def _wait_settled(client, headers, skill_id):
    for _ in range(40):
        await asyncio.sleep(0.05)
        status = await client.get(f"/api/skills/{skill_id}/status", headers=headers)
        body = status.json()
        if body["status"] != "pending":
            return body
    return body


async def _create_key(client, headers, skill_id: str) -> dict:
    resp = await client.post(
        "/api/api-keys",
        headers=headers,
        json={
            "name": "ws",
            "workstation_enabled": True,
            "allowed_skill_ids": [skill_id],
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_failed_package_can_be_deleted_with_grants_and_oss(fake_oss) -> None:
    async with api_client() as client:
        headers = await login(client)
        skill_id, oss_key = await _upload(client, headers, fake_oss, b"not a zip")
        settled = await _wait_settled(client, headers, skill_id)
        assert settled["status"] == "failed"
        key = await _create_key(client, headers, skill_id)

        resp = await client.delete(f"/api/skills/{skill_id}", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["deleted_objects"] == 1
        assert body["removed_key_grants"] == 1
        assert oss_key in fake_oss.deleted
        assert oss_key not in fake_oss.objects

        listed = await client.get("/api/skills", headers=headers)
        assert all(item["id"] != skill_id for item in listed.json()["items"])
        keys = await client.get("/api/api-keys", headers=headers)
        row = next(item for item in keys.json()["items"] if item["id"] == key["id"])
        assert row["allowed_skill_ids"] == []


async def test_reupload_same_slug_supersedes_stale_row(fake_oss) -> None:
    async with api_client() as client:
        headers = await login(client)
        first_id, _ = await _upload(client, headers, fake_oss, _zip(description="旧版"))
        first = await _wait_settled(client, headers, first_id)
        assert first["status"] == "ready", first

        second_id, _ = await _upload(
            client, headers, fake_oss, _zip(description="新版"), version="1.1.0"
        )
        second = await _wait_settled(client, headers, second_id)
        assert second["status"] == "ready", second

        listed = await client.get("/api/skills", headers=headers)
        rows = {item["id"]: item for item in listed.json()["items"]}
        assert rows[second_id]["slug"] == "demo-skill"
        assert rows[second_id]["name"] == "demo-skill"
        assert rows[second_id]["display_name"] == "demo-skill"
        assert rows[second_id]["is_active"] is True
        assert rows[second_id]["version"] == "1.1.0"
        assert rows[first_id]["slug"] is None
        assert rows[first_id]["display_name"] is None
        assert rows[first_id]["name"] != "demo-skill"
        assert rows[first_id]["is_active"] is False


async def test_manual_skill_sharing_slug_name_is_retired(fake_oss) -> None:
    async with api_client() as client:
        headers = await login(client)
        manual = await client.post(
            "/api/skills",
            headers=headers,
            json={"name": "demo-skill", "description": "手建", "content": "x"},
        )
        assert manual.status_code == 200, manual.text
        manual_id = manual.json()["id"]

        skill_id, _ = await _upload(client, headers, fake_oss, _zip())
        settled = await _wait_settled(client, headers, skill_id)
        assert settled["status"] == "ready", settled

        listed = await client.get("/api/skills", headers=headers)
        rows = {item["id"]: item for item in listed.json()["items"]}
        assert rows[skill_id]["slug"] == "demo-skill"
        assert rows[manual_id]["name"] != "demo-skill"
        assert rows[manual_id]["is_active"] is False


async def test_active_ready_package_requires_deactivation_first(fake_oss) -> None:
    async with api_client() as client:
        headers = await login(client)
        skill_id, oss_key = await _upload(client, headers, fake_oss, _zip())
        settled = await _wait_settled(client, headers, skill_id)
        assert settled["status"] == "ready"
        await _create_key(client, headers, skill_id)

        blocked = await client.delete(f"/api/skills/{skill_id}", headers=headers)
        assert blocked.status_code == 409
        assert oss_key in fake_oss.objects

        deactivated = await client.put(
            f"/api/skills/{skill_id}", headers=headers, json={"is_active": False}
        )
        assert deactivated.status_code == 200, deactivated.text

        resp = await client.delete(f"/api/skills/{skill_id}", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["deleted_objects"] == 1
        assert resp.json()["removed_key_grants"] == 1
        assert oss_key not in fake_oss.objects

        listed = await client.get("/api/skills", headers=headers)
        assert all(item["id"] != skill_id for item in listed.json()["items"])


async def test_oss_failure_keeps_row_and_key_grants(fake_oss) -> None:
    async with api_client() as client:
        headers = await login(client)
        skill_id, _ = await _upload(client, headers, fake_oss, b"not a zip")
        await _wait_settled(client, headers, skill_id)
        key = await _create_key(client, headers, skill_id)
        fake_oss.fail_delete = True

        resp = await client.delete(f"/api/skills/{skill_id}", headers=headers)
        assert resp.status_code == 502

        listed = await client.get("/api/skills", headers=headers)
        assert any(item["id"] == skill_id for item in listed.json()["items"])
        keys = await client.get("/api/api-keys", headers=headers)
        row = next(item for item in keys.json()["items"] if item["id"] == key["id"])
        assert row["allowed_skill_ids"] == [skill_id]


async def test_pending_package_cannot_be_deleted(session) -> None:
    skill = Skill(
        name="pending-12345678",
        status="pending",
        is_active=True,
        oss_key="skills/_uploads/pending.zip",
    )
    session.add(skill)
    await session.commit()
    with pytest.raises(ServiceError) as excinfo:
        await skills_module.SkillService(session).delete(skill.id)
    assert excinfo.value.status_code == 409
