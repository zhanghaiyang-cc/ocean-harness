import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import SessionLocal
from app.main import app
from app.models.agent import Agent, AgentScenario
from app.services.auth import AuthService
from app.services.llm_config import LlmConfigService


@pytest.fixture(autouse=True)
def fake_connectivity(monkeypatch):
    state = {"ok": True}

    async def _run(self, row, model_name=""):
        model = model_name or row.model_name
        if state["ok"]:
            return {"ok": True, "latency_ms": 5, "model": model, "error": ""}
        return {"ok": False, "latency_ms": 0, "model": model, "error": "boom"}

    monkeypatch.setattr(LlmConfigService, "_run_connectivity", _run)
    return state


@pytest.fixture
async def client(prepared_db):
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _login(client: AsyncClient) -> dict[str, str]:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _create_provider(client: AsyncClient, headers: dict[str, str], key: str = "main"):
    response = await client.post(
        "/api/llm/providers",
        headers=headers,
        json={
            "provider_key": key,
            "display_name": f"Model {key}",
            "base_url": "https://llm.example.com/v1",
            "model_name": "gpt-4o-mini",
            "api_key": "sk-test-abcdefghijklmn",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_provider_create_masks_secret_and_routing_default(client: AsyncClient) -> None:
    headers = await _login(client)
    provider = await _create_provider(client, headers)
    assert provider["api_key_hint"] == "sk-…klmn"
    assert "catalog_context_window" in provider
    assert "api_key_cipher" not in provider
    assert "sk-test-abcdefghijklmn" not in str(provider)

    binding = await client.post(
        "/api/llm/bindings",
        headers=headers,
        json={
            "call_point": "default",
            "scenario_id": "",
            "provider_key": "main",
            "model_name": "gpt-4o-mini",
        },
    )
    assert binding.status_code == 200, binding.text

    routing = await client.get("/api/llm/routing", headers=headers)
    assert routing.status_code == 200, routing.text
    payload = routing.json()
    assert payload["default_effective"]["provider_key"] == "main"
    assert payload["default_effective"]["model_name"] == "gpt-4o-mini"

    # Switch the bound model's vendor-side model id from the admin API.
    updated = await client.put(
        f"/api/llm/providers/{provider['id']}",
        headers=headers,
        json={"model_name": "gpt-4.1-mini"},
    )
    assert updated.status_code == 200, updated.text
    routing = (await client.get("/api/llm/routing", headers=headers)).json()
    assert routing["default_effective"]["model_name"] == "gpt-4.1-mini"


async def test_scenario_stage_preview_and_inheritance(client: AsyncClient) -> None:
    headers = await _login(client)
    async with SessionLocal() as session:
        agent = Agent(name="test")
        session.add(agent)
        await session.flush()
        scenario = AgentScenario(agent_id=agent.id, name="overseas")
        session.add(scenario)
        await session.commit()
    sid = scenario.id
    for key in ("global-model", "scenario-model", "stage-model"):
        await _create_provider(client, headers, key)

    async def bind(point, scope, key):
        response = await client.post(
            "/api/llm/bindings", headers=headers,
            json={"call_point": point, "scenario_id": scope, "provider_key": key},
        )
        assert response.status_code == 200, response.text
        return response.json()["id"]

    async def preview(scope):
        response = await client.get(
            "/api/llm/routing", headers=headers, params={"scenario_id": scope}
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["scenario_id"] == scope
        assert data["default_effective"]["provider_key"] == "global-model"
        return {s["call_point"]: s["effective"]["source"] for s in data["stages"]}

    await bind("default", "", "global-model")
    await bind("reply_finalizer", "", "global-model")
    base = await bind("default", sid, "scenario-model")
    assert (await preview(sid))["reply_finalizer"] == "default_scenario"
    stage = await bind("reply_finalizer", sid, "stage-model")
    scoped = await preview(sid)
    assert scoped["reply_finalizer"] == "stage_scenario"
    assert scoped["profile_extractor"] == "default_scenario"
    assert (await preview(""))["reply_finalizer"] == "stage"
    response = await client.put(
        f"/api/llm/bindings/{stage}", headers=headers, json={"is_active": False}
    )
    assert response.status_code == 200
    assert (await preview(sid))["reply_finalizer"] == "default_scenario"
    await client.delete(f"/api/llm/bindings/{base}", headers=headers)
    assert (await preview(sid))["reply_finalizer"] == "stage"


async def test_provider_capabilities_roundtrip_and_validation(client: AsyncClient) -> None:
    headers = await _login(client)
    provider = await _create_provider(client, headers)

    updated = await client.put(
        f"/api/llm/providers/{provider['id']}",
        headers=headers,
        json={
            "context_window_tokens": 128000,
            "max_output_tokens": 8192,
            "reasoning_supported": True,
            "reasoning_default": "medium",
            "reasoning_param_style": "deepseek_thinking",
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["context_window_tokens"] == 128000
    assert body["max_output_tokens"] == 8192
    assert body["reasoning_supported"] is True
    assert body["reasoning_default"] == "medium"
    assert body["reasoning_param_style"] == "deepseek_thinking"
    assert body["reasoning_supports_levels"] is True

    too_large = await client.put(
        f"/api/llm/providers/{provider['id']}",
        headers=headers,
        json={"context_window_tokens": 4096, "max_output_tokens": 8192},
    )
    assert too_large.status_code == 400, too_large.text

    unsupported_default = await client.put(
        f"/api/llm/providers/{provider['id']}",
        headers=headers,
        json={"reasoning_supported": False, "reasoning_default": "medium"},
    )
    assert unsupported_default.status_code == 400, unsupported_default.text

    disabled = await client.put(
        f"/api/llm/providers/{provider['id']}",
        headers=headers,
        json={"reasoning_supported": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["reasoning_supported"] is False
    assert disabled.json()["reasoning_default"] == ""


async def test_anthropic_protocol_provider_validation(client: AsyncClient) -> None:
    headers = await _login(client)
    created = await client.post(
        "/api/llm/providers",
        headers=headers,
        json={
            "provider_key": "claude",
            "provider_type": "anthropic_compatible",
            "base_url": "https://api.anthropic.com",
            "model_name": "claude-sonnet-4-5",
            "api_key": "sk-test-abcdefghijklmn",
            "vision_supported": True,
            "reasoning_supported": True,
            "reasoning_param_style": "qwen_thinking",
            "fixed_temperature": 1,
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["provider_type"] == "anthropic_compatible"
    assert body["vision_supported"] is False
    assert body["reasoning_supported"] is False
    assert body["fixed_temperature"] == 1.0

    too_high = await client.put(
        f"/api/llm/providers/{body['id']}",
        headers=headers,
        json={"fixed_temperature": 1.5},
    )
    assert too_high.status_code == 400, too_high.text

    embedding = await client.post(
        "/api/llm/providers",
        headers=headers,
        json={
            "provider_key": "claude-embed",
            "provider_type": "anthropic_compatible",
            "base_url": "https://api.anthropic.com",
            "model_name": "claude-embed",
            "api_key": "sk-test-abcdefghijklmn",
            "model_type": "embedding",
        },
    )
    assert embedding.status_code == 400, embedding.text


def test_fixed_temperature_overrides_chat_model_default() -> None:
    from app.core.llm import get_direct_chat_model

    base = {
        "base_url": "https://llm.example.com/v1",
        "api_key": "sk-test-abcdefghijklmn",
        "model": "kimi-k3.1-pro",
        "temperature": 0.2,
    }
    pinned = get_direct_chat_model(**base, fixed_temperature=1.0)
    assert pinned.temperature == 1.0
    unpinned = get_direct_chat_model(**base)
    assert unpinned.temperature == 0.2


async def test_routing_stages_match_six_stage_pipeline(client: AsyncClient) -> None:
    headers = await _login(client)

    body = (await client.get("/api/llm/routing", headers=headers)).json()

    points = {item["call_point"] for item in body["stages"]}
    assert {
        "gatekeeper",
        "planner",
        "argument_builder",
        "react_task",
        "reviewer",
        "reply_finalizer",
    } <= points
    assert "intent_router" not in points


async def test_connectivity_failure_blocks_save(
    client: AsyncClient, fake_connectivity: dict[str, bool]
) -> None:
    headers = await _login(client)
    provider = await _create_provider(client, headers)

    fake_connectivity["ok"] = False
    created = await client.post(
        "/api/llm/providers",
        headers=headers,
        json={
            "provider_key": "broken",
            "base_url": "https://llm.example.com/v1",
            "model_name": "nope",
            "api_key": "sk-test-abcdefghijklmn",
        },
    )
    assert created.status_code == 400
    assert "connectivity check failed" in created.text
    listed = (await client.get("/api/llm/providers", headers=headers)).json()
    assert [item["provider_key"] for item in listed["items"]] == ["main"]

    updated = await client.put(
        f"/api/llm/providers/{provider['id']}",
        headers=headers,
        json={"model_name": "another-model"},
    )
    assert updated.status_code == 400
    kept = (await client.get("/api/llm/providers", headers=headers)).json()["items"][0]
    assert kept["model_name"] == "gpt-4o-mini"

    disabled = await client.put(
        f"/api/llm/providers/{provider['id']}",
        headers=headers,
        json={"is_active": False},
    )
    assert disabled.status_code == 200
    assert disabled.json()["is_active"] is False


def _provider_id(response) -> int:
    assert response.status_code == 200, response.text
    return response.json()["items"][0]["id"]
