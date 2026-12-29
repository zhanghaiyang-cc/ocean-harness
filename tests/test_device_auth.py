from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509 import (
    BasicConstraints,
    CertificateBuilder,
    Name,
    NameAttribute,
    UnrecognizedExtension,
)
from cryptography.x509.oid import NameOID, ObjectIdentifier
from fastapi import WebSocket
from open_api_helpers import (
    api_client,
    create_agent_and_scenario,
    create_key,
    key_headers,
    login,
)

from app.api.open.deps import authenticate_websocket
from app.core.config import settings
from app.core.errors import ServiceError
from app.services import api_request_log
from app.services import end_user_accounts as accounts
from app.services.device_attestation import (
    ATTESTATION_OID,
    verify_android_attestation,
)

EMPTY_SHA = hashlib.sha256(b"").hexdigest()


@pytest.fixture(autouse=True)
def _fake_connectivity(monkeypatch):
    from app.services.llm_config import LlmConfigService

    async def _run(self, row, model_name=""):
        return {"ok": True, "latency_ms": 5, "model": model_name or row.model_name, "error": ""}

    monkeypatch.setattr(LlmConfigService, "_run_connectivity", _run)


@pytest.fixture
def captured_codes(monkeypatch):
    codes: dict[str, str] = {}

    async def fake_deliver(email, scene, code, audit_hint):
        codes[scene] = code

    monkeypatch.setattr(accounts, "_deliver_code", fake_deliver)
    return codes


def _gen_key():
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_der = priv.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    pub_b64 = base64.b64encode(pub_der).decode()
    fp = hashlib.sha256(pub_der).hexdigest()
    return priv, pub_b64, fp


def _sign(priv, text: str) -> str:
    sig = priv.sign(text.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    return base64.b64encode(sig).decode()


def _signed_headers(
    access: str,
    device_id: str,
    priv,
    method: str,
    path: str,
    *,
    query: str = "",
    body: bytes = b"",
    timestamp: int | None = None,
    nonce: str | None = None,
    sign_path: str | None = None,
) -> dict[str, str]:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    nc = nonce or base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = "\n".join(
        [
            "OH-REQ-V1",
            method.upper(),
            sign_path or path,
            query,
            device_id,
            ts,
            nc,
            body_hash,
        ]
    )
    return {
        "Authorization": f"Bearer {access}",
        "X-OH-Device": device_id,
        "X-OH-Timestamp": ts,
        "X-OH-Nonce": nc,
        "X-OH-Signature": "v1=" + _sign(priv, canonical),
    }


async def _ensure_default_key(client, headers) -> dict:
    response = await client.post("/api/account-default-key/ensure", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _register_account(client, captured: dict, email: str, client_type: str) -> dict:
    code_resp = await client.post(
        "/account/v1/auth/code", json={"email": email, "scene": "register"}
    )
    assert code_resp.status_code == 200, code_resp.text
    register = await client.post(
        "/account/v1/auth/register",
        json={
            "email": email,
            "code": captured["register"],
            "password": "Passw0rd123",
            "nickname": "tester",
            "client": client_type,
        },
    )
    assert register.status_code == 200, register.text
    return register.json()


async def _enroll_device(
    client, captured: dict, email: str, *, client_type: str = "app"
) -> dict:
    registered = await _register_account(client, captured, email, client_type)
    enroll_id = registered["enrollId"]
    challenge = await client.post(
        "/account/v1/device/challenge", json={"enrollId": enroll_id, "code": ""}
    )
    assert challenge.status_code == 200, challenge.text
    data = challenge.json()
    priv, pub_b64, fp = _gen_key()
    canonical = "\n".join(
        ["OH-ENROLL-V1", data["nonce"], fp, client_type, ""]
    )
    body = {
        "challengeId": data["challengeId"],
        "pubkey": pub_b64,
        "keyAlg": "ES256",
        "signature": _sign(priv, canonical),
        "device": {
            "deviceName": "pytest-device",
            "platform": "android" if client_type == "app" else "macos",
            "model": "Pixel",
            "osVersion": "14",
            "appVersion": "1.4.0",
            "appVersionCode": 48,
            "packageName": "com.oceanharness.app",
            "certSha256": "",
            "installSha256": "",
        },
        "attestationChain": [],
    }
    response = await client.post("/account/v1/device/register", json=body)
    assert response.status_code == 200, response.text
    payload = response.json()
    payload["_priv"] = priv
    return payload


async def test_device_enroll_signed_requests_and_logs(monkeypatch, captured_codes) -> None:
    monkeypatch.setattr(settings, "account_legacy_clients_upgrade_required", True)
    async with api_client() as client:
        admin = await login(client)
        info = await _ensure_default_key(client, admin)
        granted = await client.put(
            f"/api/api-keys/{info['id']}",
            headers=admin,
            json={"allowed_operations": ["openListAgents"]},
        )
        assert granted.status_code == 200, granted.text
        device = await _enroll_device(client, captured_codes, "dev1@example.com")
        access = device["accessToken"]
        device_id = device["device"]["id"]
        priv = device["_priv"]

        assert device["refreshToken"]
        assert device["device"]["attestationStatus"] == "unverified"

        # Unsigned access token is rejected.
        unsigned = await client.get(
            "/open/v1/agents", headers={"Authorization": f"Bearer {access}"}
        )
        assert unsigned.status_code == 401
        assert "signature_required" in unsigned.json()["detail"]

        # Signed request succeeds.
        headers = _signed_headers(access, device_id, priv, "GET", "/open/v1/agents")
        ok = await client.get("/open/v1/agents", headers=headers)
        assert ok.status_code == 200, ok.text

        # Tampered path -> invalid signature.
        bad = _signed_headers(
            access, device_id, priv, "GET", "/open/v1/agents", sign_path="/open/v1/other"
        )
        rejected = await client.get("/open/v1/agents", headers=bad)
        assert rejected.status_code == 401
        assert "signature_invalid" in rejected.json()["detail"]

        # Stale timestamp.
        stale = _signed_headers(
            access, device_id, priv, "GET", "/open/v1/agents", timestamp=int(time.time()) - 1000
        )
        stale_resp = await client.get("/open/v1/agents", headers=stale)
        assert stale_resp.status_code == 401
        assert "timestamp_skew" in stale_resp.json()["detail"]

        # Nonce replay.
        fresh = _signed_headers(access, device_id, priv, "GET", "/open/v1/agents")
        first = await client.get("/open/v1/agents", headers=fresh)
        assert first.status_code == 200
        replay = await client.get("/open/v1/agents", headers=fresh)
        assert replay.status_code == 401
        assert "nonce_replayed" in replay.json()["detail"]

        # Device list works with signed /account request and marks current device.
        list_headers = _signed_headers(access, device_id, priv, "GET", "/account/v1/devices")
        listed = await client.get("/account/v1/devices", headers=list_headers)
        assert listed.status_code == 200, listed.text
        items = listed.json()["items"]
        assert len(items) == 1 and items[0]["current"] is True and items[0]["id"] == device_id

        # Plain Key passthrough still works unsigned and is tagged in logs.
        agent_id, scenario_id = await create_agent_and_scenario(client, admin, "log")
        key = await create_key(client, admin, agent_ids=[agent_id], scenario_ids=[scenario_id])
        raw_resp = await client.get(
            "/open/v1/agents", headers=key_headers(key["key"])
        )
        assert raw_resp.status_code == 200, raw_resp.text

        await api_request_log.flush_pending()
        logs = await client.get(
            "/api/request-logs",
            headers=admin,
            params={"auth_method": "api_key", "limit": 10},
        )
        assert logs.status_code == 200, logs.text
        items = logs.json()["items"]
        assert items and items[0]["is_api_key"] is True
        assert items[0]["terminal"] == "open-api"
        assert items[0]["api_key_id"] == key["id"]

        logs_device = await client.get(
            "/api/request-logs",
            headers=admin,
            params={"device_id": device_id, "limit": 50},
        )
        assert logs_device.status_code == 200
        device_rows = logs_device.json()["items"]
        assert device_rows
        assert all(row["auth_method"] == "device_token" for row in device_rows)
        assert any(row["signed"] for row in device_rows)
        assert all(row["terminal"] == "app" for row in device_rows)


async def test_signed_post_with_body_verifies_when_route_ignores_body(
    monkeypatch, captured_codes
) -> None:
    """Routes without a body parameter (e.g. /account/v1/ws-ticket) must still
    hash the bytes actually sent on the wire for signature verification."""
    monkeypatch.setattr(settings, "account_legacy_clients_upgrade_required", True)
    async with api_client() as client:
        admin = await login(client)
        await _ensure_default_key(client, admin)
        device = await _enroll_device(
            client, captured_codes, "wsbody@example.com", client_type="workstation"
        )
        access = device["accessToken"]
        device_id = device["device"]["id"]
        priv = device["_priv"]
        path = "/account/v1/ws-ticket"

        # A non-empty JSON body signed as such verifies (workstation sent `{}`).
        body = b"{}"
        headers = _signed_headers(access, device_id, priv, "POST", path, body=body)
        headers["Content-Type"] = "application/json"
        with_body = await client.post(path, content=body, headers=headers)
        assert with_body.status_code == 200, with_body.text
        assert with_body.json()["ticket"].startswith("ohwst_")

        # An empty body with an empty-body signature also verifies.
        empty_headers = _signed_headers(access, device_id, priv, "POST", path)
        empty = await client.post(path, headers=empty_headers)
        assert empty.status_code == 200, empty.text
        assert empty.json()["ticket"].startswith("ohwst_")

        # Signing different bytes than sent is still rejected.
        bad = _signed_headers(access, device_id, priv, "POST", path, body=body)
        bad["Content-Type"] = "application/json"
        tampered = await client.post(path, content=b'{"x":1}', headers=bad)
        assert tampered.status_code == 401
        assert "signature_invalid" in tampered.json()["detail"]


async def test_refresh_rotation_and_reuse_detection(monkeypatch, captured_codes) -> None:
    monkeypatch.setattr(settings, "account_legacy_clients_upgrade_required", True)
    async with api_client() as client:
        admin = await login(client)
        await _ensure_default_key(client, admin)
        device = await _enroll_device(client, captured_codes, "dev2@example.com")
        device_id = device["device"]["id"]
        priv = device["_priv"]
        refresh_old = device["refreshToken"]

        body = json.dumps({"client": "app"}, separators=(",", ":")).encode()
        headers = _signed_headers(
            refresh_old,
            device_id,
            priv,
            "POST",
            "/account/v1/auth/refresh",
            body=body,
        )
        headers["Content-Type"] = "application/json"
        rotated = await client.post(
            "/account/v1/auth/refresh", content=body, headers=headers
        )
        assert rotated.status_code == 200, rotated.text
        new_tokens = rotated.json()
        assert new_tokens["accessToken"] != device["accessToken"]
        assert new_tokens["refreshToken"] != refresh_old

        # Reusing the old refresh token revokes the whole family.
        reuse_headers = _signed_headers(
            refresh_old,
            device_id,
            priv,
            "POST",
            "/account/v1/auth/refresh",
            body=body,
        )
        reuse_headers["Content-Type"] = "application/json"
        reused = await client.post(
            "/account/v1/auth/refresh", content=body, headers=reuse_headers
        )
        assert reused.status_code == 401
        assert "refresh_reused" in reused.json()["detail"]

        # The freshly rotated access token is now revoked too.
        check = await client.get(
            "/open/v1/agents",
            headers=_signed_headers(
                new_tokens["accessToken"], device_id, priv, "GET", "/open/v1/agents"
            ),
        )
        assert check.status_code == 401


async def test_web_flow_and_upgrade_guard(monkeypatch, captured_codes) -> None:
    monkeypatch.setattr(settings, "account_legacy_clients_upgrade_required", True)
    async with api_client() as client:
        admin = await login(client)
        info = await _ensure_default_key(client, admin)
        granted = await client.put(
            f"/api/api-keys/{info['id']}",
            headers=admin,
            json={"allowed_operations": ["openListAgents"]},
        )
        assert granted.status_code == 200, granted.text

        # Old app/workstation login is rejected with 426.
        blocked = await client.post(
            "/account/v1/auth/login",
            json={"account": "x@example.com", "password": "Passw0rd123", "client": "app"},
        )
        assert blocked.status_code == 426

        web = await _register_account(client, captured_codes, "web@example.com", "web")
        access = web["accessToken"]
        refresh = web["refreshToken"]
        assert access and refresh

        ok = await client.get("/open/v1/agents", headers={"Authorization": f"Bearer {access}"})
        assert ok.status_code == 200, ok.text

        # Web sessions cannot use /v1 (model relay / workstation APIs).
        denied = await client.get("/v1/models", headers={"Authorization": f"Bearer {access}"})
        assert denied.status_code == 403

        refreshed = await client.post(
            "/account/v1/auth/refresh",
            json={"client": "web"},
            headers={"Authorization": f"Bearer {refresh}"},
        )
        assert refreshed.status_code == 200, refreshed.text
        new_refresh = refreshed.json()["refreshToken"]
        assert new_refresh != refresh

        await api_request_log.flush_pending()
        logs = await client.get(
            "/api/request-logs", headers=admin, params={"auth_method": "web_session", "limit": 10}
        )
        assert logs.status_code == 200
        assert any(row["terminal"] == "web" for row in logs.json()["items"])


async def test_default_key_admin_management(monkeypatch) -> None:
    async with api_client() as client:
        admin = await login(client)
        info = await _ensure_default_key(client, admin)
        assert info["source"] == "db"
        assert info["workstationEnabled"] is True
        key_id = info["id"]

        listed = await client.get("/api/api-keys", headers=admin)
        assert listed.status_code == 200
        assert listed.json()["default_key_id"] == key_id
        assert listed.json()["default_key_source"] == "db"
        item = listed.json()["items"][0]
        assert item["id"] == key_id and item["is_system_default"]
        assert "key" not in item and "key_hash" not in item
        assert not (await _ensure_default_key(client, admin))["created"]
        for action in ("revoke", "rotate"):
            blocked = await client.post(f"/api/api-keys/{key_id}/{action}", headers=admin)
            assert blocked.status_code == 400

        invalid = await client.put(
            f"/api/api-keys/{key_id}",
            headers=admin,
            json={"allowed_operations": ["openChatWebSocket"]},
        )
        assert invalid.status_code == 400

        updated = await client.put(
            "/api/account-default-key",
            headers=admin,
            json={"agent_daily_token_limit": 1234, "relay_daily_token_limit": 5678},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["agentDailyTokenLimit"] == 1234
        assert updated.json()["relayDailyTokenLimit"] == 5678

        rotated = await client.post("/api/account-default-key/rotate", headers=admin)
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()["key"].startswith("oh_")
        assert rotated.json()["keyPrefix"] != info["keyPrefix"]


# ---------------------------------------------------------------- attestation


def _der(tag: bytes, content: bytes) -> bytes:
    length = len(content)
    if length < 0x80:
        return tag + bytes([length]) + content
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return tag + bytes([0x80 | len(raw)]) + raw + content


def _seq(*items: bytes) -> bytes:
    return _der(b"\x30", b"".join(items))


def _set(*items: bytes) -> bytes:
    return _der(b"\x31", b"".join(items))


def _int(value: int, tag: bytes = b"\x02") -> bytes:
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    return _der(tag, raw)


def _octet(data: bytes) -> bytes:
    return _der(b"\x04", data)


def _ctx_constructed(number: int, inner: bytes) -> bytes:
    if number < 31:
        tag = bytes([0xA0 | number])
    else:
        chunks = [number & 0x7F]
        number >>= 7
        while number:
            chunks.append(0x80 | (number & 0x7F))
            number >>= 7
        tag = b"\xbf" + bytes(reversed(chunks))
    return _der(tag, inner)


def _make_cert(subject, issuer, pubkey, signer_key, *, ca: bool, ext: bytes | None = None):
    now = datetime.now(UTC)
    builder = (
        CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(pubkey)
        .serial_number(1 if ca else 2)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if ext is not None:
        builder = builder.add_extension(
            UnrecognizedExtension(ObjectIdentifier(ATTESTATION_OID), ext), critical=False
        )
    return builder.sign(signer_key, hashes.SHA256())


def _key_description(
    *, nonce: str, package: str, cert_digest: bytes, security_level: int = 1
) -> bytes:
    app_id = _seq(
        _seq(_seq(_octet(package.encode()), _int(1))),
        _set(_octet(cert_digest)),
    )
    root_of_trust = _seq(
        _octet(b"boot-key"),
        _der(b"\x01", b"\xff"),
        _int(0, tag=b"\x0a"),
        _octet(b"boot-hash"),
    )
    software = _seq(_ctx_constructed(709, _octet(app_id)))
    tee = _seq(
        _ctx_constructed(1, _set(_int(2))),
        _ctx_constructed(2, _int(3)),
        _ctx_constructed(3, _int(256)),
        _ctx_constructed(7, _int(0)),
        _ctx_constructed(704, root_of_trust),
    )
    return _seq(
        _int(3),
        _int(security_level, tag=b"\x0a"),
        _int(4),
        _int(security_level, tag=b"\x0a"),
        _octet(nonce.encode()),
        _octet(b""),
        software,
        tee,
    )


def test_android_attestation_verification(tmp_path, monkeypatch) -> None:
    root_priv, _pub, _fp = _gen_key()
    leaf_priv, leaf_pub_b64, _leaf_fp = _gen_key()
    root_name = Name([NameAttribute(NameOID.COMMON_NAME, "Test Root")])
    leaf_name = Name([NameAttribute(NameOID.COMMON_NAME, "Test Leaf")])
    nonce = "bm9uY2VfYXR0ZXN0"
    cert_digest = hashlib.sha256(b"signing-cert").digest()
    leaf_cert_der_placeholder = _key_description(
        nonce=nonce, package="com.oceanharness.app", cert_digest=cert_digest
    )
    root_cert = _make_cert(root_name, root_name, root_priv.public_key(), root_priv, ca=True)
    leaf_cert = _make_cert(
        leaf_name,
        root_name,
        leaf_priv.public_key(),
        root_priv,
        ca=False,
        ext=leaf_cert_der_placeholder,
    )
    roots_path = tmp_path / "roots.pem"
    roots_path.write_bytes(root_cert.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setattr(settings, "device_attestation_root_certs_file", str(roots_path))
    monkeypatch.setattr(
        settings,
        "device_attestation_cert_sha256s",
        cert_digest.hex(),
    )
    monkeypatch.setattr(settings, "device_attestation_enabled", True)
    chain = [
        base64.b64encode(leaf_cert.public_bytes(serialization.Encoding.DER)).decode(),
        base64.b64encode(root_cert.public_bytes(serialization.Encoding.DER)).decode(),
    ]
    ok = verify_android_attestation(chain, nonce=nonce, expected_pubkey_b64=leaf_pub_b64)
    assert ok.status == "verified", ok.detail
    assert ok.level == "hardware"

    wrong_nonce = verify_android_attestation(
        chain, nonce="wrong-nonce", expected_pubkey_b64=leaf_pub_b64
    )
    assert wrong_nonce.status == "failed"
    assert wrong_nonce.detail["reason"] == "challenge_mismatch"
    assert wrong_nonce.risk_flag == "attestation_invalid"

    monkeypatch.setattr(settings, "device_attestation_cert_sha256s", "00" * 32)
    wrong_cert = verify_android_attestation(
        chain, nonce=nonce, expected_pubkey_b64=leaf_pub_b64
    )
    assert wrong_cert.status == "failed"
    assert wrong_cert.detail["reason"] == "signing_cert_not_allowed"

    no_chain = verify_android_attestation([], nonce=nonce, expected_pubkey_b64=leaf_pub_b64)
    assert no_chain.status == "unverified" and no_chain.level == "none"


def test_attestation_vectors_verify() -> None:
    from app.services.device_auth import (
        canonical_request,
        verify_ecdsa_signature,
    )

    vectors = json.loads(open("docs/protocol/device-auth-vectors.json").read())
    req = vectors["request"]
    canonical = canonical_request(
        method=req["method"],
        raw_path=req["raw_path"],
        raw_query=req["raw_query"],
        device_id=req["device_id"],
        timestamp=req["timestamp"],
        nonce=req["nonce"],
        body_sha256=req["body_sha256"],
    )
    assert canonical == req["canonical"]
    assert verify_ecdsa_signature(
        vectors["public_key_b64"], canonical, req["signature"]
    )


async def test_admin_devices_list_and_force_revoke(monkeypatch, captured_codes) -> None:
    monkeypatch.setattr(settings, "account_legacy_clients_upgrade_required", True)
    async with api_client() as client:
        admin = await login(client)
        await _ensure_default_key(client, admin)
        device = await _enroll_device(client, captured_codes, "dev3@example.com")
        device_id = device["device"]["id"]
        priv = device["_priv"]

        listed = await client.get(
            "/api/devices", headers=admin, params={"account": "dev3@example.com"}
        )
        assert listed.status_code == 200, listed.text
        rows = listed.json()["items"]
        assert len(rows) == 1
        assert rows[0]["id"] == device_id
        assert rows[0]["accountEmail"] == "dev3@example.com"

        revoked = await client.post(f"/api/devices/{device_id}/revoke", headers=admin)
        assert revoked.status_code == 200, revoked.text

        # Device tokens stop working immediately after revocation.
        blocked = await client.get(
            "/open/v1/agents",
            headers=_signed_headers(
                device["accessToken"], device_id, priv, "GET", "/open/v1/agents"
            ),
        )
        assert blocked.status_code == 401


@pytest.mark.parametrize("terminal", ["app", "workstation"])
async def test_device_models_follow_system_default_key(monkeypatch, captured_codes, terminal) -> None:
    monkeypatch.setattr(settings, "account_legacy_clients_upgrade_required", True)
    async with api_client() as client:
        admin = await login(client)
        info = await _ensure_default_key(client, admin)
        for key in ("dev-model-a", "dev-model-b"):
            resp = await client.post(
                "/api/llm/providers",
                headers=admin,
                json={
                    "provider_key": key,
                    "display_name": f"Model {key}",
                    "base_url": "https://llm.example.com/v1",
                    "model_name": "gpt-4o-mini",
                    "api_key": "sk-test-abcdefghijklmn",
                    "relay_enabled": True,
                },
            )
            assert resp.status_code == 200, resp.text

        device = await _enroll_device(
            client, captured_codes, "models@example.com", client_type=terminal
        )
        access = device["accessToken"]
        device_id = device["device"]["id"]
        priv = device["_priv"]

        updated = await client.put(
            f"/api/api-keys/{info['id']}",
            headers=admin,
            json={"allowed_provider_keys": ["dev-model-a"]},
        )
        assert updated.status_code == 200, updated.text
        headers = _signed_headers(access, device_id, priv, "GET", "/v1/models")
        models = await client.get("/v1/models", headers=headers)
        assert models.status_code == 200, models.text
        assert [item["id"] for item in models.json()["data"]] == ["dev-model-a"]

        await client.put(
            f"/api/api-keys/{info['id']}",
            headers=admin,
            json={"allowed_provider_keys": ["dev-model-b"]},
        )
        headers = _signed_headers(access, device_id, priv, "GET", "/v1/models")
        models = await client.get("/v1/models", headers=headers)
        assert models.status_code == 200, models.text
        assert [item["id"] for item in models.json()["data"]] == ["dev-model-b"]

        cleared = await client.put(
            f"/api/api-keys/{info['id']}", headers=admin, json={"allowed_provider_keys": []}
        )
        assert cleared.status_code == 200
        headers = _signed_headers(access, device_id, priv, "GET", "/v1/models")
        assert (await client.get("/v1/models", headers=headers)).status_code == 403


@pytest.mark.parametrize("terminal", ["app", "workstation", "web"])
async def test_default_key_account_grants(monkeypatch, captured_codes, terminal) -> None:
    monkeypatch.setattr(settings, "account_legacy_clients_upgrade_required", True)
    async with api_client() as client:
        admin = await login(client)
        info = await _ensure_default_key(client, admin)
        url = f"/api/api-keys/{info['id']}"
        agent, role = await create_agent_and_scenario(client, admin, "allowed")
        other, _ = await create_agent_and_scenario(client, admin, "other")
        extra = await client.post(
            "/api/scenarios", headers=admin, json={"agent_id": agent, "name": "hidden"}
        )
        hidden = extra.json()["id"]
        email = f"{terminal}@example.com"
        if terminal == "web":
            login_data = await _register_account(client, captured_codes, email, terminal)
        else:
            login_data = await _enroll_device(client, captured_codes, email, client_type=terminal)

        def auth(path, method="GET", body=b""):
            if terminal == "web":
                return {"Authorization": f"Bearer {login_data['accessToken']}"}
            return _signed_headers(
                login_data["accessToken"], login_data["device"]["id"], login_data["_priv"],
                method, path, body=body,
            )

        agents = "/open/v1/agents"
        assert (await client.get(agents, headers=auth(agents))).status_code == 403
        grants = {
            "allowed_operations": ["openListAgents", "openListAgentRoles", "openChatWebSocket"],
            "allowed_agent_ids": [agent],
            "allowed_scenario_ids": [role],
        }
        updated = await client.put(url, headers=admin, json=grants)
        assert updated.status_code == 200, updated.text
        assert all(updated.json()[k] == v for k, v in grants.items())
        allowed = await client.get(agents, headers=auth(agents))
        assert [row["agentId"] for row in allowed.json()["items"]] == [agent]
        path = f"{agents}/{agent}/roles"
        roles = await client.get(path, headers=auth(path))
        assert [row["roleId"] for row in roles.json()["items"]] == [role]
        path = f"{agents}/{other}/roles"
        assert (await client.get(path, headers=auth(path))).status_code == 403

        path = "/open/v1/files/sign"
        body = json.dumps({"userId": login_data["user"]["userId"], "keys": []}).encode()
        headers = auth(path, "POST", body)
        headers["Content-Type"] = "application/json"
        denied = await client.post(path, content=body, headers=headers)
        assert denied.status_code == 403 and "operation not allowed" in denied.text

        path = "/account/v1/ws-ticket"
        ticket = await client.post(path, headers=auth(path, "POST"))
        assert ticket.status_code == 200, ticket.text
        ws = WebSocket(
            {
                "type": "websocket",
                "headers": [],
                "query_string": f"ticket={ticket.json()['ticket']}".encode(),
            },
            receive=AsyncMock(),
            send=AsyncMock(),
        )
        ctx = await authenticate_websocket(ws, "openChatWebSocket")
        assert ctx.api_key_id == info["id"] and ctx.terminal == terminal
        ctx.require_agent(agent)
        ctx.require_role(agent, role)
        with pytest.raises(ServiceError, match="role not allowed"):
            ctx.require_role(agent, hidden)
        cleared = await client.put(url, headers=admin, json={"allowed_operations": []})
        assert cleared.status_code == 200, cleared.text
        with pytest.raises(ServiceError, match="operation not allowed"):
            await authenticate_websocket(ws, "openChatWebSocket")
        assert (await client.get(agents, headers=auth(agents))).status_code == 403


async def test_default_key_env_migration_and_list_order(monkeypatch) -> None:
    async with api_client() as client:
        admin = await login(client)
        agent, role = await create_agent_and_scenario(client, admin, "env")
        env = await create_key(
            client, admin, agent_ids=[agent], scenario_ids=[role], operations=["openListAgents"]
        )
        monkeypatch.setattr(settings, "account_default_api_key", env["key"])
        await create_key(client, admin, agent_ids=[agent], scenario_ids=[role], name="ordinary")
        url = "/api/api-keys"
        listed = (await client.get(url, headers=admin, params={"limit": 1})).json()
        assert listed["default_key_source"] == "env"
        assert listed["default_key_id"] == listed["items"][0]["id"] == env["id"]
        assert listed["total"] == 2
        blocked = await client.post(f"{url}/{env['id']}/revoke", headers=admin)
        assert blocked.status_code == 400
        info = await _ensure_default_key(client, admin)
        listed = (await client.get(url, headers=admin)).json()
        assert listed["total"] == 3 and listed["default_key_source"] == "db"
        key = listed["items"][0]
        assert key["id"] == info["id"] != env["id"]
        assert key["name"] == "海驭默认"
        assert key["allowed_operations"] == ["openListAgents"]
        assert key["allowed_agent_ids"] == [agent]
        assert key["allowed_scenario_ids"] == [role]
        assert key["workstation_enabled"] == env["workstation_enabled"]
        filtered = (await client.get(url, headers=admin, params={"keyword": "ordinary"})).json()
        assert filtered["total"] == 1 and not filtered["items"][0]["is_system_default"]
        assert filtered["default_key_id"] == info["id"]

        # The environment still references the old key, but the DB key takes precedence.
        old_url = f"{url}/{env['id']}"
        assert (await client.post(f"{old_url}/revoke", headers=admin)).status_code == 200
        deleted = await client.delete(old_url, headers=admin)
        assert deleted.status_code == 200, deleted.text
        remaining = (await client.get(url, headers=admin)).json()
        assert remaining["default_key_id"] == info["id"]
        assert remaining["total"] == 2
        assert all(row["id"] != env["id"] for row in remaining["items"])
