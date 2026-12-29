from __future__ import annotations

from open_api_helpers import (
    api_client,
    create_agent_and_scenario,
    create_key,
    key_headers,
    login,
)

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.security import hash_password
from app.models.api_key import ApiKey
from app.models.base import utcnow
from app.models.end_user import EndUser
from app.models.end_user_account import EndUserAccount
from app.services import end_user_accounts as accounts
from app.services.sessions import SessionRepository


async def _seed_session(
    agent_id: str,
    scenario_id: str,
    api_key_id: str,
    *,
    title: str,
    user_id: str | None = None,
    last_message_at=None,
) -> str:
    async with SessionLocal() as db:
        row = await SessionRepository(db).create(
            agent_id=agent_id,
            scenario_id=scenario_id,
            title=title,
            user_id=user_id,
            api_key_id=api_key_id,
        )
        if last_message_at is not None:
            row.last_message_at = last_message_at
        await db.commit()
        return row.id


async def _seed_account(client: str) -> tuple[str, str]:
    """Create an account + token directly; returns (user_id, plain token)."""
    async with SessionLocal() as db:
        user = EndUser(id=accounts.new_internal_id())
        db.add(user)
        await db.flush()
        now = utcnow()
        db.add(
            EndUserAccount(
                user_id=user.id,
                nickname="tester",
                email=f"{user.id}@test.local",
                email_verified_at=now,
                password_hash=hash_password("pw-123456"),
                password_changed_at=now,
                last_login_at=now,
            )
        )
        plain, _token = await accounts.issue_token(db, user_id=user.id, client=client)
        await db.commit()
        return user.id, plain


async def _setup_key(client, headers, suffix: str, *, operations=None):
    agent_id, scenario_id = await create_agent_and_scenario(client, headers, suffix)
    created = await create_key(
        client,
        headers,
        agent_ids=[agent_id],
        scenario_ids=[scenario_id],
        operations=operations,
        name=f"manage-{suffix}",
    )
    return agent_id, scenario_id, created


async def test_rename_updates_title_and_survives_touch() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "rename")
        session_id = await _seed_session(
            agent_id, scenario_id, created["id"], title="旧标题"
        )
        response = await client.patch(
            f"/open/v1/sessions/{session_id}/title",
            headers=key_headers(created["key"]),
            json={"title": "  新标题  "},
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"sessionId": session_id, "title": "新标题"}
        async with SessionLocal() as db:
            repo = SessionRepository(db)
            await repo.touch(session_id, title="自动命名不应覆盖")
            await db.commit()
            row = await repo.get(session_id)
            assert row.title == "新标题"


async def test_rename_rejects_empty_title() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "rename-empty")
        session_id = await _seed_session(
            agent_id, scenario_id, created["id"], title="t"
        )
        response = await client.patch(
            f"/open/v1/sessions/{session_id}/title",
            headers=key_headers(created["key"]),
            json={"title": "   "},
        )
        assert response.status_code == 400


async def test_pin_sorts_first_in_user_session_list(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "pin")
        monkeypatch.setattr(settings, "account_default_api_key", created["key"])
        user_id, plain = await _seed_account("app")
        older = await _seed_session(
            agent_id, scenario_id, created["id"],
            title="older", user_id=user_id,
            last_message_at=utcnow().replace(year=2026, month=1, day=1),
        )
        newer = await _seed_session(
            agent_id, scenario_id, created["id"],
            title="newer", user_id=user_id,
            last_message_at=utcnow().replace(year=2026, month=6, day=1),
        )
        auth = {"Authorization": f"Bearer {plain}"}
        listing = await client.get(
            f"/open/v1/users/{user_id}/sessions", headers=auth
        )
        assert listing.status_code == 200, listing.text
        assert [item["sessionId"] for item in listing.json()["items"]] == [newer, older]

        pinned = await client.put(
            f"/open/v1/sessions/{older}/pin", headers=auth, json={"pinned": True}
        )
        assert pinned.status_code == 200, pinned.text
        assert pinned.json() == {"sessionId": older, "pinned": True}

        listing = await client.get(
            f"/open/v1/users/{user_id}/sessions", headers=auth
        )
        items = listing.json()["items"]
        assert [item["sessionId"] for item in items] == [older, newer]
        assert items[0]["pinned"] is True and items[1]["pinned"] is False

        unpin = await client.put(
            f"/open/v1/sessions/{older}/pin", headers=auth, json={"pinned": False}
        )
        assert unpin.status_code == 200
        listing = await client.get(
            f"/open/v1/users/{user_id}/sessions", headers=auth
        )
        assert [item["sessionId"] for item in listing.json()["items"]] == [newer, older]


async def test_batch_delete_is_idempotent_and_atomic_on_foreign_session() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "batch")
        other_agent, other_scenario, other_key = await _setup_key(
            client, headers, "batch-other"
        )
        first = await _seed_session(agent_id, scenario_id, created["id"], title="a")
        second = await _seed_session(agent_id, scenario_id, created["id"], title="b")
        foreign = await _seed_session(
            other_agent, other_scenario, other_key["id"], title="foreign"
        )
        response = await client.post(
            "/open/v1/sessions/batch-delete",
            headers=key_headers(created["key"]),
            json={"sessionIds": [first, second]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["results"] == [
            {"sessionId": first, "deleted": True},
            {"sessionId": second, "deleted": True},
        ]
        again = await client.post(
            "/open/v1/sessions/batch-delete",
            headers=key_headers(created["key"]),
            json={"sessionIds": [first]},
        )
        assert again.json()["results"] == [{"sessionId": first, "deleted": False}]

        mixed = await client.post(
            "/open/v1/sessions/batch-delete",
            headers=key_headers(created["key"]),
            json={"sessionIds": [foreign]},
        )
        assert mixed.status_code == 404
        # 别人的会话不受影响
        still = await client.get(
            f"/open/v1/sessions/{foreign}/messages",
            headers=key_headers(other_key["key"]),
        )
        assert still.status_code == 200


async def test_manage_operations_respect_key_whitelist() -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(
            client, headers, "whitelist", operations=["openListUserSessions"]
        )
        session_id = await _seed_session(
            agent_id, scenario_id, created["id"], title="t"
        )
        for method, url, payload in (
            ("PATCH", f"/open/v1/sessions/{session_id}/title", {"title": "x"}),
            ("PUT", f"/open/v1/sessions/{session_id}/pin", {"pinned": True}),
            ("POST", "/open/v1/sessions/batch-delete", {"sessionIds": [session_id]}),
        ):
            response = await client.request(
                method, url, headers=key_headers(created["key"]), json=payload
            )
            assert response.status_code == 403, (method, response.text)


async def test_workstation_token_can_use_open_sessions(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "ws-token")
        async with SessionLocal() as db:
            row = await db.get(ApiKey, created["id"])
            row.workstation_enabled = True
            await db.commit()
        monkeypatch.setattr(settings, "account_default_api_key", created["key"])
        user_id, plain = await _seed_account("workstation")
        session_id = await _seed_session(
            agent_id, scenario_id, created["id"], title="ws", user_id=user_id
        )
        auth = {"Authorization": f"Bearer {plain}"}
        listing = await client.get(
            f"/open/v1/users/{user_id}/sessions", headers=auth
        )
        assert listing.status_code == 200, listing.text
        assert listing.json()["items"][0]["sessionId"] == session_id
        renamed = await client.patch(
            f"/open/v1/sessions/{session_id}/title", headers=auth, json={"title": "ws2"}
        )
        assert renamed.status_code == 200, renamed.text


async def test_workstation_token_requires_workstation_enabled_key(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "ws-off")
        monkeypatch.setattr(settings, "account_default_api_key", created["key"])
        user_id, plain = await _seed_account("workstation")
        response = await client.get(
            f"/open/v1/users/{user_id}/sessions",
            headers={"Authorization": f"Bearer {plain}"},
        )
        assert response.status_code == 403
        assert "workstation" in response.json()["detail"]


async def test_app_token_still_works_and_client_mismatch_still_401(monkeypatch) -> None:
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id, created = await _setup_key(client, headers, "app-token")
        monkeypatch.setattr(settings, "account_default_api_key", created["key"])
        user_id, app_plain = await _seed_account("app")
        listing = await client.get(
            f"/open/v1/users/{user_id}/sessions",
            headers={"Authorization": f"Bearer {app_plain}"},
        )
        assert listing.status_code == 200, listing.text
        # refresh 仍按单 client 严格校验：app token 用 workstation client 刷新应 401
        refresh = await client.post(
            "/account/v1/auth/refresh",
            headers={"Authorization": f"Bearer {app_plain}"},
            json={"client": "workstation"},
        )
        assert refresh.status_code == 401