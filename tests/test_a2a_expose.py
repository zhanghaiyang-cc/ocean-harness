from __future__ import annotations

import re

import pytest

from app.core.errors import ServiceError
from app.services.a2a_expose import (
    new_agent_slug,
    normalize_a2a_expose_config,
)


def test_a2a_expose_normalize_roundtrip() -> None:
    extra = {
        "a2a_expose": {
            "enabled": True,
            "title": "  订单查询助手  ",
            "description": "  面向外部 agent 的能力说明  ",
            "agent_slug": "a1b2c3d4",
            "generated_at": "2026-12-25T08:00:00",
        }
    }
    cfg = normalize_a2a_expose_config(extra, strict=True)
    assert cfg == {
        "enabled": True,
        "title": "订单查询助手",
        "description": "面向外部 agent 的能力说明",
        "agent_slug": "a1b2c3d4",
        "generated_at": "2026-12-25T08:00:00",
    }
    assert normalize_a2a_expose_config({"a2a_expose": cfg}, strict=False) == cfg


def test_a2a_expose_absent_defaults_normalize() -> None:
    defaults = {
        "enabled": False,
        "title": "",
        "description": "",
        "agent_slug": "",
        "generated_at": "",
    }
    assert normalize_a2a_expose_config(None, strict=True) == defaults
    assert normalize_a2a_expose_config("not-a-dict", strict=True) == defaults
    assert normalize_a2a_expose_config({}, strict=True) == defaults
    assert normalize_a2a_expose_config({"a2a_expose": None}, strict=True) == defaults
    assert normalize_a2a_expose_config({"a2a_expose": "bad"}, strict=False) == defaults
    non_strict = normalize_a2a_expose_config(
        {"a2a_expose": {"enabled": 1, "title": 123}}, strict=False
    )
    assert non_strict["enabled"] is True
    assert non_strict["title"] == "123"


def test_a2a_expose_strict_invalid_400_normalize() -> None:
    with pytest.raises(ServiceError) as excinfo:
        normalize_a2a_expose_config({"a2a_expose": "bad"}, strict=True)
    assert excinfo.value.status_code == 400
    assert excinfo.value.message == "invalid a2a_expose config: must be an object"
    with pytest.raises(ServiceError) as excinfo:
        normalize_a2a_expose_config({"a2a_expose": {"enabled": "yes"}}, strict=True)
    assert excinfo.value.status_code == 400


def test_a2a_slug_is_8_hex() -> None:
    for _ in range(20):
        slug = new_agent_slug()
        assert re.fullmatch(r"[0-9a-f]{8}", slug), slug


# ---------------------------------------------------------------- save / T2
from open_api_helpers import api_client, create_agent_and_scenario, login  # noqa: E402


async def _create_agent_and_scenario(client, headers, suffix="a2a"):
    return await create_agent_and_scenario(client, headers, suffix)


async def test_save_a2a_generates_description_when_blank(monkeypatch) -> None:
    async def fake_optimize(**kwargs):
        assert kwargs["agent_name"]
        return "自动生成的 A2A 能力说明"

    async def noop_refresh():
        return None

    monkeypatch.setattr(
        "app.api.routes.scenarios.optimize_agent_tool_description", fake_optimize
    )
    monkeypatch.setattr("app.api.routes.scenarios._refresh_a2a_tools", noop_refresh)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await _create_agent_and_scenario(client, headers, "gen")
        resp = await client.put(
            f"/api/scenarios/{scenario_id}",
            headers=headers,
            json={
                "a2a_expose": {
                    "enabled": True,
                    "title": "订单查询助手",
                    "description": "",
                }
            },
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()["a2a_expose"]
        assert payload["enabled"] is True
        assert payload["title"] == "订单查询助手"
        assert payload["description"] == "自动生成的 A2A 能力说明"
        assert re.fullmatch(r"[0-9a-f]{8}", payload["agent_slug"])
        assert payload["generated_at"] != ""


async def test_save_a2a_blocks_502_on_generation_failure(monkeypatch) -> None:
    async def boom(**kwargs):
        raise RuntimeError("llm down")

    async def noop_refresh():
        return None

    monkeypatch.setattr(
        "app.api.routes.scenarios.optimize_agent_tool_description", boom
    )
    monkeypatch.setattr("app.api.routes.scenarios._refresh_a2a_tools", noop_refresh)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await _create_agent_and_scenario(client, headers, "fail")
        resp = await client.put(
            f"/api/scenarios/{scenario_id}",
            headers=headers,
            json={"a2a_expose": {"enabled": True, "title": "坏助手", "description": ""}},
        )
        assert resp.status_code == 502, resp.text
        assert "A2A 说明生成失败" in resp.text


async def test_save_a2a_blank_title_400(monkeypatch) -> None:
    async def noop_refresh():
        return None

    monkeypatch.setattr("app.api.routes.scenarios._refresh_a2a_tools", noop_refresh)
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await _create_agent_and_scenario(client, headers, "blank")
        resp = await client.put(
            f"/api/scenarios/{scenario_id}",
            headers=headers,
            json={"a2a_expose": {"enabled": True, "title": "  ", "description": "说明"}},
        )
        assert resp.status_code == 400, resp.text
        assert "展示名/说明必填" in resp.text


async def test_save_a2a_slug_inherited_on_rename(monkeypatch) -> None:
    async def noop_refresh():
        return None

    async def fake_optimize(**kwargs):
        return "说明"

    monkeypatch.setattr("app.api.routes.scenarios._refresh_a2a_tools", noop_refresh)
    monkeypatch.setattr(
        "app.api.routes.scenarios.optimize_agent_tool_description", fake_optimize
    )
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await _create_agent_and_scenario(client, headers, "slug")
        first = await client.put(
            f"/api/scenarios/{scenario_id}",
            headers=headers,
            json={"a2a_expose": {"enabled": True, "title": "旧名", "description": "说明"}},
        )
        assert first.status_code == 200, first.text
        slug = first.json()["a2a_expose"]["agent_slug"]
        assert slug

        second = await client.put(
            f"/api/scenarios/{scenario_id}",
            headers=headers,
            json={"a2a_expose": {"enabled": True, "title": "新名", "description": "说明"}},
        )
        assert second.status_code == 200, second.text
        assert second.json()["a2a_expose"]["agent_slug"] == slug

        # Disable -> keeps slug; re-enable -> same slug.
        off = await client.put(
            f"/api/scenarios/{scenario_id}",
            headers=headers,
            json={"a2a_expose": {"enabled": False, "title": "新名", "description": "说明"}},
        )
        assert off.status_code == 200
        assert off.json()["a2a_expose"]["enabled"] is False
        assert off.json()["a2a_expose"]["agent_slug"] == slug
        back = await client.put(
            f"/api/scenarios/{scenario_id}",
            headers=headers,
            json={"a2a_expose": {"enabled": True, "title": "新名", "description": "说明"}},
        )
        assert back.json()["a2a_expose"]["agent_slug"] == slug


async def test_save_a2a_description_endpoint(monkeypatch) -> None:
    async def fake_optimize(**kwargs):
        return "重新生成的说明"

    monkeypatch.setattr(
        "app.api.routes.scenarios.optimize_agent_tool_description", fake_optimize
    )
    async with api_client() as client:
        headers = await login(client)
        agent_id, scenario_id = await _create_agent_and_scenario(client, headers, "desc")
        resp = await client.post(
            f"/api/scenarios/{scenario_id}/a2a-description", headers=headers
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["description"] == "重新生成的说明"
