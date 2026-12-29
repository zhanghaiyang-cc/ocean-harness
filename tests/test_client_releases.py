from __future__ import annotations

import pytest
from open_api_helpers import api_client, login

from app.services import client_releases as releases_module

APK_SHA = "a" * 64
DMG_SHA = "b" * 64


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[int, str]] = {}

    def put(self, key: str, size: int, sha256: str = "") -> None:
        self.objects[key] = (size, sha256)

    async def object_exists(self, key: str) -> bool:
        return key in self.objects

    async def stat(self, key: str) -> dict:
        size, sha256 = self.objects[key]
        return {
            "size": size,
            "content_type": "application/octet-stream",
            "last_modified": "",
            "sha256": sha256,
        }

    def url_for(self, key: str, expires_seconds: int | None = None):
        return f"https://oss.test/{key}?expires={expires_seconds}", None


@pytest.fixture
def fake_oss(monkeypatch):
    from app.core.config import settings

    storage = FakeStorage()
    monkeypatch.setattr(releases_module, "get_oss_storage", lambda: storage)
    monkeypatch.setattr(settings, "oss_enabled", True)
    monkeypatch.setattr(settings, "oss_endpoint", "https://oss-cn-test.aliyuncs.com")
    monkeypatch.setattr(settings, "oss_bucket", "oh-test-bucket")
    monkeypatch.setattr(settings, "oss_access_key_id", "test-ak")
    monkeypatch.setattr(settings, "oss_access_key_secret", "test-sk")
    monkeypatch.setattr(settings, "oss_security_token", "")
    return storage


def _payload(**overrides):
    body = {
        "platform": "android",
        "arch": "any",
        "version_code": 42,
        "version_name": "1.3.2",
        "release_notes": "修复若干问题",
        "file_name": "haiyu-1.3.2.apk",
        "file_ext": "apk",
        "size_bytes": 21069369,
        "sha256": APK_SHA,
    }
    body.update(overrides)
    return body


async def _publish(client, headers, storage, **overrides):
    payload = _payload(**overrides)
    policy = await client.post(
        "/api/client-releases/upload-policy", headers=headers, json=payload
    )
    assert policy.status_code == 200, policy.text
    storage.put(policy.json()["oss_key"], payload["size_bytes"], payload["sha256"])
    created = await client.post(
        "/api/client-releases/releases", headers=headers, json=payload
    )
    assert created.status_code == 200, created.text
    return created.json()


async def test_latest_is_public_and_empty_by_default():
    async with api_client() as client:
        response = await client.get("/open/v1/app/latest")
        assert response.status_code == 200
        assert response.json()["available"] is False

        response = await client.get("/open/v1/workstation/latest?arch=arm64")
        assert response.status_code == 200
        assert response.json()["available"] is False


async def test_publish_then_read_latest_and_download(fake_oss):
    async with api_client() as client:
        headers = await login(client)
        created = await _publish(client, headers, fake_oss)
        assert created["version_code"] == 42
        assert created["download_url"] == "/open/v1/download/android/any/latest"

        latest = await client.get("/open/v1/app/latest")
        body = latest.json()
        assert body["available"] is True
        assert body["versionCode"] == 42
        assert body["versionName"] == "1.3.2"
        assert body["releaseNotes"] == "修复若干问题"
        assert body["sha256"] == APK_SHA

        download = await client.get(
            "/open/v1/download/android/any/latest", follow_redirects=False
        )
        assert download.status_code == 302
        assert download.headers["location"].startswith("https://oss.test/")


async def test_latest_picks_the_highest_version_code(fake_oss):
    async with api_client() as client:
        headers = await login(client)
        await _publish(client, headers, fake_oss, version_code=42, version_name="1.3.2")
        await _publish(
            client,
            headers,
            fake_oss,
            version_code=43,
            version_name="1.4.0",
            release_notes="新功能",
        )

        body = (await client.get("/open/v1/app/latest")).json()
        assert body["versionCode"] == 43
        assert body["releaseNotes"] == "新功能"

        listed = await client.get(
            "/api/client-releases/releases?platform=android", headers=headers
        )
        assert listed.json()["total"] == 2


HOT_SHA = "c" * 64


def _mac_payload(**overrides):
    body = _payload(
        platform="mac",
        arch="arm64",
        version_code=10708,
        version_name="1.0.8",
        file_name="Ocean Harness-1.0.8-arm64.dmg",
        file_ext="dmg",
        size_bytes=337000000,
        sha256=DMG_SHA,
        release_notes="修复若干问题",
    )
    body.update(overrides)
    return body


async def _publish_with_hot(
    client, headers, storage, *, hot_overrides=None, **overrides
):
    payload = _mac_payload(**overrides)
    hot = {
        "file_name": "hot-1.0.8.zip",
        "file_ext": "zip",
        "size_bytes": 1500000,
        "sha256": HOT_SHA,
        "file_kind": "hot",
    }
    hot.update(hot_overrides or {})
    hot_policy = await client.post(
        "/api/client-releases/upload-policy", headers=headers, json={**payload, **hot}
    )
    assert hot_policy.status_code == 200, hot_policy.text
    storage.put(hot_policy.json()["oss_key"], hot["size_bytes"], hot["sha256"])

    policy = await client.post(
        "/api/client-releases/upload-policy", headers=headers, json=payload
    )
    assert policy.status_code == 200, policy.text
    storage.put(policy.json()["oss_key"], payload["size_bytes"], payload["sha256"])

    created = await client.post(
        "/api/client-releases/releases",
        headers=headers,
        json={
            **payload,
            "hot_file_name": hot["file_name"],
            "hot_size_bytes": hot["size_bytes"],
            "hot_sha256": hot["sha256"],
            "hot_min_base_version_code": hot.get("min_base_version_code", 10707),
        },
    )
    assert created.status_code == 200, created.text
    return created.json()


async def test_workstation_latest_exposes_hot_update(fake_oss):
    async with api_client() as client:
        headers = await login(client)
        created = await _publish_with_hot(client, headers, fake_oss)
        assert created["hot_file_name"] == "hot-1.0.8.zip"
        assert created["hot_min_base_version_code"] == 10707

        body = (
            await client.get("/open/v1/workstation/latest?arch=arm64")
        ).json()
        assert body["versionCode"] == 10708
        hot = body["hotUpdate"]
        assert hot is not None
        assert hot["fileName"] == "hot-1.0.8.zip"
        assert hot["sizeBytes"] == 1500000
        assert hot["sha256"] == HOT_SHA
        assert hot["minBaseVersionCode"] == 10707
        assert hot["downloadUrl"] == "/open/v1/download/mac/arm64/hot/latest"

        hot_download = await client.get(
            "/open/v1/download/mac/arm64/hot/latest", follow_redirects=False
        )
        assert hot_download.status_code == 302
        location = hot_download.headers["location"]
        assert location.startswith("https://oss.test/client-releases/mac/arm64/10708/hot/")


async def test_republish_without_hot_clears_hot_update(fake_oss):
    async with api_client() as client:
        headers = await login(client)
        await _publish_with_hot(client, headers, fake_oss)

        payload = _mac_payload()
        created = await client.post(
            "/api/client-releases/releases", headers=headers, json=payload
        )
        assert created.status_code == 200, created.text
        assert created.json()["hot_file_name"] == ""

        body = (
            await client.get("/open/v1/workstation/latest?arch=arm64")
        ).json()
        assert body["hotUpdate"] is None
        hot_download = await client.get(
            "/open/v1/download/mac/arm64/hot/latest", follow_redirects=False
        )
        assert hot_download.status_code == 404


async def test_hot_update_requires_uploaded_object_and_valid_base(fake_oss):
    async with api_client() as client:
        headers = await login(client)
        payload = _mac_payload()
        policy = await client.post(
            "/api/client-releases/upload-policy", headers=headers, json=payload
        )
        fake_oss.put(policy.json()["oss_key"], payload["size_bytes"], payload["sha256"])
        bad = await client.post(
            "/api/client-releases/releases",
            headers=headers,
            json={
                **payload,
                "hot_file_name": "hot-1.0.8.zip",
                "hot_size_bytes": 1500000,
                "hot_sha256": HOT_SHA,
                "hot_min_base_version_code": 10707,
            },
        )
        assert bad.status_code == 409

        too_high = await client.post(
            "/api/client-releases/releases",
            headers=headers,
            json={
                **payload,
                "hot_file_name": "hot-1.0.8.zip",
                "hot_size_bytes": 1500000,
                "hot_sha256": HOT_SHA,
                "hot_min_base_version_code": 10709,
            },
        )
        assert too_high.status_code == 400

        android_hot = await client.post(
            "/api/client-releases/upload-policy",
            headers=headers,
            json={**_payload(), "file_ext": "zip", "file_name": "hot.zip", "file_kind": "hot"},
        )
        assert android_hot.status_code == 400


