import pytest

from app.core import llm_registry as registry
from app.core.config import settings
from app.core.secret_codec import (
    SecretCodecError,
    decrypt_secret,
    encrypt_secret,
    mask_api_key,
    redact_secret_text,
)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    registry.reset_state_for_tests()
    monkeypatch.setattr(settings, "llm_dynamic_enabled", True)
    monkeypatch.setattr(settings, "llm_breaker_threshold", 3)
    monkeypatch.setattr(settings, "llm_breaker_seconds", 60)
    yield
    registry.reset_state_for_tests()


def _provider(key: str = "p1") -> registry.ProviderRow:
    return registry.ProviderRow(
        provider_key=key,
        provider_type="openai_compatible",
        base_url="https://llm.example.com/v1",
        api_key_cipher=encrypt_secret("sk-test-1234567890"),
    )


def _binding(call_point: str, scenario_id: str, model: str) -> registry.BindingRow:
    return registry.BindingRow(
        call_point=call_point,
        scenario_id=scenario_id,
        provider_key="p1",
        model_name=model,
    )


async def _install(providers, bindings) -> None:
    async def loader():
        return providers, bindings

    registry.configure(loader)
    assert await registry.refresh() is True


async def test_resolution_priority_plugin_scenario_stage_default() -> None:
    await _install(
        [_provider()],
        [
            _binding("default", "", "m-default"),
            _binding("default", "s1", "m-default-scenario"),
            _binding("intent_router", "", "m-stage"),
            _binding("intent_router", "s1", "m-stage-scenario"),
            _binding("plugin:p1", "", "m-plugin"),
            _binding("plugin:p1", "s1", "m-plugin-scenario"),
        ],
    )

    hit = registry.resolve("intent_router", "s1", "p1")
    assert hit is not None and hit.model_name == "m-plugin-scenario"

    hit = registry.resolve("intent_router", "s2", "p1")
    assert hit is not None and hit.model_name == "m-plugin"

    hit = registry.resolve("intent_router", "s1", "")
    assert hit is not None and hit.model_name == "m-stage-scenario"

    hit = registry.resolve("intent_router", "s2", "")
    assert hit is not None and hit.model_name == "m-stage"

    hit = registry.resolve("reply_finalizer", "s1", "")
    assert hit is not None and hit.model_name == "m-default-scenario"

    hit = registry.resolve("reply_finalizer", "s2", "")
    assert hit is not None and hit.model_name == "m-default"


@pytest.mark.parametrize("point", ["reply_finalizer", "profile_extractor", "reviewer", "planner_checkpoint"])
async def test_scenario_default_beats_global_stage_only(point: str) -> None:
    await _install(
        [_provider()],
        [
            _binding("default", "", "system"),
            _binding(point, "", "global-stage"),
            _binding("default", "overseas", "scenario"),
            _binding("default", "custom", "scenario"),
            _binding(point, "custom", "scenario-stage"),
            _binding("plugin:specific", "", "plugin"),
        ],
    )
    for scenario, expected, source in [
        ("overseas", "scenario", "default_scenario"),
        ("custom", "scenario-stage", "stage_scenario"),
        ("other", "global-stage", "stage"),
        ("", "global-stage", "stage"),
    ]:
        hit = registry.resolve(point, scenario, "unbound")
        assert hit is not None
        assert (hit.model_name, hit.source) == (expected, source)
    hit = registry.resolve(point, "custom", "specific")
    assert hit is not None and hit.source == "plugin"


async def test_unknown_call_point_falls_back_to_default() -> None:
    await _install([_provider()], [_binding("default", "", "m-default")])
    hit = registry.resolve("nope", "", "")
    assert hit is not None and hit.model_name == "m-default"


async def test_provider_override_resolves_configured_model() -> None:
    await _install(
        [
            registry.ProviderRow(
                provider_key="deepseek",
                provider_type="openai_compatible",
                base_url="https://api.deepseek.com/v1",
                api_key_cipher=encrypt_secret("sk-test-1234567890"),
                model_name="deepseek-chat",
                display_name="DeepSeek",
            )
        ],
        [_binding("default", "", "m-default")],
    )

    hit = registry.provider_override("deepseek")
    assert hit is not None
    assert hit.provider_key == "deepseek"
    assert hit.model_name == "deepseek-chat"
    assert hit.base_url == "https://api.deepseek.com/v1"
    assert hit.api_key == "sk-test-1234567890"

    assert registry.provider_override("not-a-provider") is None


async def test_inactive_rows_are_ignored() -> None:
    await _install(
        [_provider()],
        [
            registry.BindingRow(
                call_point="default",
                scenario_id="",
                provider_key="p1",
                model_name="inactive",
                is_active=False,
            )
        ],
    )
    assert registry.resolve("default", "", "") is None


async def test_reasoning_settings_resolve_with_binding_override() -> None:
    provider = registry.ProviderRow(
        provider_key="p1",
        provider_type="openai_compatible",
        base_url="https://api.deepseek.com/v1",
        api_key_cipher=encrypt_secret("sk-test-1234567890"),
        model_name="deepseek-chat",
        context_window_tokens=128000,
        max_output_tokens=8192,
        reasoning_supported=True,
        reasoning_default="medium",
        reasoning_param_style="deepseek_thinking",
    )
    await _install(
        [provider],
        [
            registry.BindingRow(
                call_point="planner",
                scenario_id="",
                provider_key="p1",
                model_name="deepseek-chat",
            ),
            registry.BindingRow(
                call_point="react_task",
                scenario_id="",
                provider_key="p1",
                model_name="deepseek-chat",
                reasoning_level="off",
            ),
        ],
    )

    inherited = registry.resolve("planner", "", "")
    assert inherited is not None
    assert inherited.reasoning_level == "medium"
    assert inherited.reasoning_supported is True
    assert inherited.reasoning_param_style == "deepseek_thinking"
    assert inherited.context_window_tokens == 128000
    assert inherited.max_output_tokens == 8192

    overridden = registry.resolve("react_task", "", "")
    assert overridden is not None
    assert overridden.reasoning_level == "off"

    direct = registry.provider_override("p1")
    assert direct is not None
    assert direct.reasoning_level == "medium"


async def test_bad_cipher_falls_back() -> None:
    provider = registry.ProviderRow(
        provider_key="p1",
        provider_type="openai_compatible",
        base_url="https://llm.example.com/v1",
        api_key_cipher="enc:v1:not-a-valid-cipher",
    )
    await _install([provider], [_binding("default", "", "m")])
    assert registry.resolve("default", "", "") is None


async def test_breaker_opens_and_expires(monkeypatch) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(registry.time, "monotonic", lambda: clock["now"])
    key = registry.binding_key("default", "")
    for _ in range(3):
        registry.note_failure(key)
    assert registry.breaker_open(key) is True
    clock["now"] += 61
    assert registry.breaker_open(key) is False


def test_secret_codec_roundtrip_and_mask() -> None:
    cipher = encrypt_secret("sk-test-1234567890")
    assert cipher.startswith("enc:v1:")
    assert decrypt_secret(cipher) == "sk-test-1234567890"
    assert encrypt_secret("sk-test-1234567890") != cipher
    assert mask_api_key("sk-test-1234567890") == "sk-…7890"
    assert mask_api_key("short") == "***"
    with pytest.raises(SecretCodecError):
        decrypt_secret(cipher[:-4])
    assert "sk-test-1234567890" not in redact_secret_text("auth failed: sk-test-1234567890")
