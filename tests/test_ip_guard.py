from __future__ import annotations

import json
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import Settings, settings
from app.core.database import SessionLocal
from app.main import app
from app.models.base import utcnow
from app.models.ip_ban import IpBan
from app.services import ip_guard
from app.services.auth import AuthService


@pytest.fixture(autouse=True)
def _reset_ip_guard_state():
    ip_guard.reset_state_for_tests()
    yield
    ip_guard.reset_state_for_tests()


@pytest.fixture
async def admin_client(prepared_db):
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


def test_normalize_ip_and_whitelist():
    assert ip_guard.normalize_ip(" 1.2.3.4 ") == "1.2.3.4"
    assert ip_guard.normalize_ip("2001:0db8:0:0:0:0:0:0001") == "2001:db8::1"
    assert ip_guard.normalize_ip("::ffff:1.2.3.4") == "1.2.3.4"
    with pytest.raises(ValueError):
        ip_guard.normalize_ip("not-an-ip")
    assert ip_guard.is_whitelisted("127.0.0.1") is True
    assert ip_guard.is_whitelisted("10.12.34.56") is True
    assert ip_guard.is_whitelisted("8.8.8.8") is False


def test_signed_url_ttl_defaults():
    assert Settings.model_fields["oss_signed_url_expires_seconds"].default == 600
    assert Settings.model_fields["chat_attachment_url_expires_seconds"].default == 600
    assert Settings.model_fields["client_release_download_url_seconds"].default == 900


def test_parse_access_line():
    line = (
        '203.0.113.45 - - [25/Dec/2026:14:33:29 +0800] '
        '"POST /v1/chat/completions?x=1 HTTP/1.1" 200 97914 "-" "undici"'
    )
    assert ip_guard.parse_access_line(line) == ("203.0.113.45", "/v1/chat/completions", 200)
    assert ip_guard.parse_access_line("garbage") is None


def test_sliding_window_counter():
    counter = ip_guard.SlidingWindowCounter()
    assert counter.hit("1.2.3.4", 0.0, 60) == 1
    assert counter.hit("1.2.3.4", 10.0, 60) == 2
    assert counter.hit("1.2.3.4", 61.0, 60) == 2
    counter.prune(200.0, 60)
    assert counter._events == {}
    counter.hit("1.2.3.4", 201.0, 60)
    counter.clear("1.2.3.4")
    assert counter._events == {}


def test_build_nginx_blocklist():
    content = ip_guard.build_nginx_blocklist(["8.8.8.8", "1.1.1.1", "8.8.8.8"])
    lines = content.strip().splitlines()
    assert lines[0].startswith("#")
    assert lines[1:] == ["1.1.1.1 1;", "8.8.8.8 1;"]


def _policy(**kwargs):
    return {
        "Version": "1",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "oss:GetObject",
                "Principal": ["123456"],
                "Resource": ["acs:oss:*:*:ocean-harness/*"],
            }
        ],
    }


def test_build_oss_policy_flow():
    bucket = "ocean-harness"
    # No existing policy and no banned IPs -> noop.
    assert ip_guard.build_oss_policy(None, bucket=bucket, banned_ips=[]) == (None, "noop")

    policy, action = ip_guard.build_oss_policy(
        None, bucket=bucket, banned_ips=["8.8.8.8", "127.0.0.1", "8.8.8.8"]
    )
    assert action == "put"
    parsed = json.loads(policy)
    assert parsed["Version"] == "1"
    stmt = parsed["Statement"][0]
    assert stmt["Sid"] == ip_guard.OSS_POLICY_SID
    assert stmt["Effect"] == "Deny"
    assert stmt["Action"] == "oss:*"
    assert stmt["Principal"] == ["*"]
    assert stmt["Condition"]["IpAddress"]["acs:SourceIp"] == ["8.8.8.8"]
    assert stmt["Condition"]["StringLike"]["acs:SourceVpc"] == ["*"]
    assert f"acs:oss:*:*:{bucket}/*" in stmt["Resource"]
    assert f"acs:oss:*:*:{bucket}" in stmt["Resource"]

    # Same policy -> noop.
    assert ip_guard.build_oss_policy(policy, bucket=bucket, banned_ips=["8.8.8.8"]) == (
        None,
        "noop",
    )

    # Preserve unrelated statements.
    existing = json.dumps(_policy())
    merged, action = ip_guard.build_oss_policy(
        existing, bucket=bucket, banned_ips=["8.8.8.8"]
    )
    assert action == "put"
    merged_stmt = json.loads(merged)["Statement"]
    assert len(merged_stmt) == 2
    assert any(item.get("Action") == "oss:GetObject" for item in merged_stmt)

    # Removing our statement keeps other statements.
    removed, action = ip_guard.build_oss_policy(merged, bucket=bucket, banned_ips=[])
    assert action == "put"
    assert json.loads(removed)["Statement"] == json.loads(existing)["Statement"]

    # Removing the last statement deletes the policy.
    assert ip_guard.build_oss_policy(policy, bucket=bucket, banned_ips=[]) == (
        None,
        "delete",
    )

    # max_ips keeps the first (most recent) entries.
    capped, _ = ip_guard.build_oss_policy(
        None, bucket=bucket, banned_ips=["8.8.8.8", "9.9.9.9"], max_ips=1
    )
    assert json.loads(capped)["Statement"][0]["Condition"]["IpAddress"][
        "acs:SourceIp"
    ] == ["8.8.8.8"]

    with pytest.raises(ValueError):
        ip_guard.build_oss_policy("{bad json", bucket=bucket, banned_ips=[])


async def test_auto_ban_escalation_ladder(prepared_db):
    t0 = utcnow()
    durations = [60, 120, 300, 43200, 604800]
    expected_levels: list[int | None] = []
    current = t0
    async with SessionLocal() as session:
        for duration in durations:
            row = await ip_guard.trigger_auto_ban(
                session, ip="8.8.8.8", count=200, now=current
            )
            assert row is not None
            expected_levels.append(row.level)
            assert row.source == "auto"
            assert row.duration_seconds == duration
            assert row.expires_at == current + timedelta(seconds=duration)
            await session.commit()
            # Ban is active: trigger is ignored.
            assert (
                await ip_guard.trigger_auto_ban(
                    session, ip="8.8.8.8", count=999, now=current + timedelta(seconds=1)
                )
                is None
            )
            # Expire and sweep.
            current = current + timedelta(seconds=duration + 1)
            expired = await ip_guard.sweep_expired(session, current)
            assert "8.8.8.8" in expired
            await session.commit()
        assert expected_levels == [1, 2, 3, 4, 5]

        # Level 5 repeats at the last duration.
        row = await ip_guard.trigger_auto_ban(
            session, ip="8.8.8.8", count=500, now=current
        )
        assert row is not None
        assert row.level == 5
        assert row.duration_seconds == 604800
        await session.rollback()

        # A long quiet gap resets to level 1.
        row1 = await ip_guard.trigger_auto_ban(
            session, ip="9.9.9.9", count=200, now=t0
        )
        assert row1 is not None and row1.level == 1
        await session.commit()
        after = t0 + timedelta(seconds=60 + 1 + settings.ip_guard_escalate_window_seconds + 1)
        assert "9.9.9.9" in await ip_guard.sweep_expired(session, after)
        await session.commit()
        row2 = await ip_guard.trigger_auto_ban(
            session, ip="9.9.9.9", count=200, now=after
        )
        assert row2 is not None and row2.level == 1
        await session.rollback()


async def test_auto_ban_skips_whitelist(prepared_db):
    async with SessionLocal() as session:
        assert (
            await ip_guard.trigger_auto_ban(session, ip="127.0.0.1", count=999)
            is None
        )
        assert (
            await ip_guard.trigger_auto_ban(session, ip="10.0.0.5", count=999)
            is None
        )


async def test_manual_ban_api_lifecycle(admin_client):
    headers = await _login(admin_client)

    created = await admin_client.post(
        "/api/ip-bans",
        headers=headers,
        json={"ip": "8.8.8.8", "duration_seconds": 3600, "reason": "手工封禁"},
    )
    assert created.status_code == 200, created.text
    body = created.json()
    ban_id = body["id"]
    assert body["ip"] == "8.8.8.8"
    assert body["source"] == "manual"
    assert body["expires_at"] is not None
    assert body["remaining_seconds"] > 3500
    assert body["created_by"] == "admin"

    # Duplicate active ban -> 409.
    duplicate = await admin_client.post(
        "/api/ip-bans",
        headers=headers,
        json={"ip": "8.8.8.8", "duration_seconds": 60},
    )
    assert duplicate.status_code == 409

    # Invalid / whitelisted IPs.
    assert (
        await admin_client.post(
            "/api/ip-bans", headers=headers, json={"ip": "bad", "duration_seconds": 60}
        )
    ).status_code == 400
    assert (
        await admin_client.post(
            "/api/ip-bans", headers=headers, json={"ip": "127.0.0.1", "duration_seconds": 60}
        )
    ).status_code == 400

    active = await admin_client.get("/api/ip-bans/active", headers=headers)
    assert active.status_code == 200
    assert active.json()["total"] == 1
    assert active.json()["items"][0]["ip"] == "8.8.8.8"

    records = await admin_client.get("/api/ip-bans/records", headers=headers)
    assert records.status_code == 200
    assert records.json()["total"] == 1

    # Adjust to permanent.
    updated = await admin_client.patch(
        f"/api/ip-bans/{ban_id}",
        headers=headers,
        json={"duration_seconds": None},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["expires_at"] is None
    assert updated.json()["duration_seconds"] is None
    assert updated.json()["remaining_seconds"] is None

    # Adjust to a finite duration again.
    updated = await admin_client.patch(
        f"/api/ip-bans/{ban_id}",
        headers=headers,
        json={"duration_seconds": 7200},
    )
    assert updated.status_code == 200
    assert updated.json()["remaining_seconds"] > 7000

    # Release.
    released = await admin_client.post(
        f"/api/ip-bans/{ban_id}/release", headers=headers
    )
    assert released.status_code == 200, released.text
    assert released.json()["released_at"] is not None
    assert released.json()["release_reason"] == "manual"
    assert released.json()["released_by"] == "admin"

    active = await admin_client.get("/api/ip-bans/active", headers=headers)
    assert active.json()["total"] == 0
    records = await admin_client.get("/api/ip-bans/records", headers=headers)
    assert records.json()["total"] == 1

    # Releasing / adjusting a finished ban fails.
    assert (
        await admin_client.post(f"/api/ip-bans/{ban_id}/release", headers=headers)
    ).status_code == 409
    assert (
        await admin_client.patch(
            f"/api/ip-bans/{ban_id}", headers=headers, json={"duration_seconds": 60}
        )
    ).status_code == 409
    assert (
        await admin_client.patch(
            "/api/ip-bans/999999", headers=headers, json={"duration_seconds": 60}
        )
    ).status_code == 404

    # Permanent manual ban.
    permanent = await admin_client.post(
        "/api/ip-bans",
        headers=headers,
        json={"ip": "9.9.9.9", "duration_seconds": None, "reason": "永久封禁"},
    )
    assert permanent.status_code == 200
    assert permanent.json()["expires_at"] is None
    assert permanent.json()["remaining_seconds"] is None


async def test_ip_ban_permissions(admin_client):
    headers = await _login(admin_client)
    for username, permissions in (
        ("viewer", ["ipban:view"]),
        ("nobody", []),
    ):
        response = await admin_client.post(
            "/api/admin-users",
            headers=headers,
            json={
                "username": username,
                "password": "pass123",
                "display_name": username,
                "is_superuser": False,
                "permissions": permissions,
                "agent_ids": [],
            },
        )
        assert response.status_code == 200, response.text

    viewer_headers = await _login(admin_client, "viewer", "pass123")
    assert (
        await admin_client.get("/api/ip-bans/active", headers=viewer_headers)
    ).status_code == 200
    denied = await admin_client.post(
        "/api/ip-bans",
        headers=viewer_headers,
        json={"ip": "8.8.8.8", "duration_seconds": 60},
    )
    assert denied.status_code == 403

    nobody_headers = await _login(admin_client, "nobody", "pass123")
    assert (
        await admin_client.get("/api/ip-bans/active", headers=nobody_headers)
    ).status_code == 403


async def test_middleware_blocks_banned_ip(admin_client):
    headers = await _login(admin_client)
    created = await admin_client.post(
        "/api/ip-bans",
        headers=headers,
        json={"ip": "8.8.8.8", "duration_seconds": 300, "reason": "test"},
    )
    assert created.status_code == 200, created.text
    ban_id = created.json()["id"]

    attacker = AsyncClient(
        transport=ASGITransport(app=app, client=("8.8.8.8", 43210)),
        base_url="http://test",
    )
    async with attacker:
        blocked = await attacker.get("/health")
        assert blocked.status_code == 429
        assert blocked.headers.get("retry-after")
        assert blocked.json()["retry_after"] > 0

    # Permanent ban has no retry-after header.
    await admin_client.post(
        "/api/ip-bans", headers=headers, json={"ip": "9.9.9.9", "duration_seconds": None}
    )
    permanent = AsyncClient(
        transport=ASGITransport(app=app, client=("9.9.9.9", 43210)),
        base_url="http://test",
    )
    async with permanent:
        blocked = await permanent.get("/health")
        assert blocked.status_code == 429
        assert "retry-after" not in blocked.headers
        assert blocked.json()["retry_after"] is None

    # Releasing removes enforcement after the cache refreshes.
    release = await admin_client.post(
        f"/api/ip-bans/{ban_id}/release", headers=headers
    )
    assert release.status_code == 200
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("8.8.8.8", 43210)),
        base_url="http://test",
    ) as allowed_client:
        allowed = await allowed_client.get("/health")
        assert allowed.status_code == 200


async def test_nginx_blocklist_sync(tmp_path, monkeypatch):
    blocklist = tmp_path / "ip_blocklist.conf"
    monkeypatch.setattr(settings, "ip_guard_nginx_blocklist_file", str(blocklist))
    monkeypatch.setattr(settings, "ip_guard_nginx_bin", str(tmp_path / "missing-nginx"))

    # Returns False because reload cannot run without a binary, but the file is written.
    await ip_guard.sync_nginx_blocklist(["8.8.8.8", "127.0.0.1", "1.1.1.1"])
    content = blocklist.read_text(encoding="utf-8")
    assert "1.1.1.1 1;" in content
    assert "8.8.8.8 1;" in content
    assert "127.0.0.1" not in content

    mtime = blocklist.stat().st_mtime_ns
    await ip_guard.sync_nginx_blocklist(["8.8.8.8", "1.1.1.1"])
    assert blocklist.stat().st_mtime_ns == mtime


class FakeStorage:
    def __init__(self, policy: str | None = None) -> None:
        self.bucket_name = "ocean-harness"
        self.policy = policy
        self.puts: list[str] = []
        self.deletes = 0

    async def get_bucket_policy(self):
        return self.policy

    async def put_bucket_policy(self, policy: str):
        self.policy = policy
        self.puts.append(policy)

    async def delete_bucket_policy(self):
        self.policy = None
        self.deletes += 1


async def test_oss_policy_sync(monkeypatch):
    fake = FakeStorage(policy=json.dumps(_policy()))
    monkeypatch.setattr(ip_guard, "get_oss_storage", lambda: fake)
    monkeypatch.setattr(settings, "oss_enabled", True)
    monkeypatch.setattr(settings, "ip_guard_oss_sync_enabled", True)

    assert await ip_guard.sync_oss_policy(["8.8.8.8"]) is True
    assert fake.puts
    statements = json.loads(fake.policy)["Statement"]
    assert any(item.get("Sid") == ip_guard.OSS_POLICY_SID for item in statements)
    assert any(item.get("Action") == "oss:GetObject" for item in statements)

    # Same active set: no redundant API call.
    calls = len(fake.puts)
    assert await ip_guard.sync_oss_policy(["8.8.8.8"]) is False
    assert len(fake.puts) == calls

    # Empty active set: removes our statement but keeps the unrelated one.
    assert await ip_guard.sync_oss_policy([]) is True
    statements = json.loads(fake.policy)["Statement"]
    assert not any(item.get("Sid") == ip_guard.OSS_POLICY_SID for item in statements)
    assert any(item.get("Action") == "oss:GetObject" for item in statements)

    # Only our statement existed -> delete the policy when empty.
    ip_guard.reset_state_for_tests()
    only_ours, _ = ip_guard.build_oss_policy(
        None, bucket="ocean-harness", banned_ips=["8.8.8.8"]
    )
    fake_only_ours = FakeStorage(policy=only_ours)
    monkeypatch.setattr(ip_guard, "get_oss_storage", lambda: fake_only_ours)
    assert await ip_guard.sync_oss_policy([]) is True
    assert fake_only_ours.deletes == 1
    assert fake_only_ours.policy is None


async def test_tailer_triggers_auto_ban(tmp_path, monkeypatch):
    log_path = tmp_path / "access.log"
    log_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(settings, "ip_guard_access_log", str(log_path))
    monkeypatch.setattr(settings, "ip_guard_max_requests", 3)
    monkeypatch.setattr(settings, "ip_guard_window_seconds", 60)

    # First poll records the current end offset and ignores history.
    await ip_guard.tailer._poll_once()
    lines = [
        f'8.8.8.8 - - [25/Dec/2026:14:33:{i:02d} +0800] "GET /api/test HTTP/1.1" 200 10 "-" "curl"'
        for i in range(4)
    ]
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    await ip_guard.tailer._poll_once()

    async with SessionLocal() as session:
        rows = (await session.execute(select(IpBan))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.ip == "8.8.8.8"
    assert row.source == "auto"
    assert row.level == 1
    assert row.duration_seconds == 60
    assert row.detail["count"] == 4


async def test_tailer_ignores_health_and_whitelist(tmp_path, monkeypatch):
    log_path = tmp_path / "access.log"
    log_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(settings, "ip_guard_access_log", str(log_path))
    monkeypatch.setattr(settings, "ip_guard_max_requests", 1)
    await ip_guard.tailer._poll_once()
    lines = [
        '8.8.8.8 - - [25/Dec/2026:14:33:00 +0800] "GET /health HTTP/1.1" 200 56 "-" "curl"',
        '127.0.0.1 - - [25/Dec/2026:14:33:00 +0800] "GET /api/test HTTP/1.1" 200 10 "-" "curl"',
    ]
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    await ip_guard.tailer._poll_once()
    async with SessionLocal() as session:
        rows = (await session.execute(select(IpBan))).scalars().all()
    assert rows == []


async def test_tailer_triggers_on_error_burst(tmp_path, monkeypatch):
    log_path = tmp_path / "access.log"
    log_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(settings, "ip_guard_access_log", str(log_path))
    monkeypatch.setattr(settings, "ip_guard_max_requests", 10000)
    monkeypatch.setattr(settings, "ip_guard_max_errors", 3)
    await ip_guard.tailer._poll_once()
    lines = [
        f'198.51.100.23 - - [25/Dec/2026:14:33:0{i} +0800] "GET /wp-config.php HTTP/1.1" 404 10 "-" "curl"'
        for i in range(4)
    ]
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    await ip_guard.tailer._poll_once()
    async with SessionLocal() as session:
        rows = (await session.execute(select(IpBan))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.ip == "198.51.100.23"
    assert row.detail["errors"] == 4
    assert "异常响应" in row.reason
