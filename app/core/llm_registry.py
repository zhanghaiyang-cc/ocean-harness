"""In-process snapshot of LLM providers/bindings with synchronous resolution.

Resolution order for one call (most specific first):

    plugin + scenario -> plugin -> stage + scenario -> default + scenario -> stage -> default

Any miss or failure returns ``None`` so the caller falls back to environment
configuration. The snapshot is refreshed on a TTL loop and immediately after an
admin write; a small in-process breaker avoids hammering a failing binding.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from app.core import model_prices, reasoning
from app.core.config import settings
from app.core.secret_codec import SecretCodecError, decrypt_secret

CALL_POINT_DEFAULT = "default"
CALL_POINT_PLAIN_AGENT = "plain_agent"
CALL_POINT_GATEKEEPER = "gatekeeper"
CALL_POINT_PLANNER = "planner"
CALL_POINT_PLANNER_REPLAN = "planner_replan"
CALL_POINT_PLANNER_CHECKPOINT = "planner_checkpoint"
CALL_POINT_ARGUMENT_BUILDER = "argument_builder"
CALL_POINT_REACT_TASK = "react_task"
CALL_POINT_REVIEWER = "reviewer"
CALL_POINT_REPLY_FINALIZER = "reply_finalizer"
CALL_POINT_TERMINAL_JUDGE = "terminal_judge"
CALL_POINT_PROFILE_EXTRACTOR = "profile_extractor"
CALL_POINT_STATE_EXTRACTOR = "state_extractor"
CALL_POINT_EMBEDDING_DEFAULT = "embedding_default"
CALL_POINT_KB_SUMMARY = "kb_summary"
CALL_POINT_KB_CHUNK_PLAN = "kb_chunk_plan"

PROVIDER_TYPE_OPENAI = "openai_compatible"
PROVIDER_TYPE_ANTHROPIC = "anthropic_compatible"
PROVIDER_TYPES: tuple[str, ...] = (PROVIDER_TYPE_OPENAI, PROVIDER_TYPE_ANTHROPIC)

MODEL_TYPE_TASK = "task"
MODEL_TYPE_EMBEDDING = "embedding"
MODEL_TYPE_SPECIALIZED = "specialized"
RELAY_MODEL_TYPES = (MODEL_TYPE_TASK, MODEL_TYPE_EMBEDDING)
MODEL_TYPES: tuple[str, ...] = (
    MODEL_TYPE_TASK,
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_SPECIALIZED,
)
MODEL_TYPE_LABELS: dict[str, str] = {
    MODEL_TYPE_TASK: "文本模型",
    MODEL_TYPE_EMBEDDING: "向量模型",
    MODEL_TYPE_SPECIALIZED: "专用模型",
}

MODEL_TASK_RERANK = "rerank"
MODEL_TASK_TOOL_SELECT = "tool_select"
MODEL_TASK_DECISION = "decision"
MODEL_TASK_TTS = "tts"
MODEL_TASK_STT = "stt"
MODEL_TASK_TEXT_TO_IMAGE = "text_to_image"
MODEL_TASK_TEXT_TO_VIDEO = "text_to_video"
MODEL_TASKS: tuple[str, ...] = (
    MODEL_TASK_RERANK,
    MODEL_TASK_TOOL_SELECT,
    MODEL_TASK_DECISION,
    MODEL_TASK_TTS,
    MODEL_TASK_STT,
    MODEL_TASK_TEXT_TO_IMAGE,
    MODEL_TASK_TEXT_TO_VIDEO,
)

# Embedding models carry two orthogonal attributes: what they encode
# (modality) and how the request is shaped (protocol). Empty values are the
# legacy defaults: text + openai.
EMBEDDING_MODALITY_TEXT = "text"
EMBEDDING_MODALITY_IMAGE = "image"
EMBEDDING_MODALITY_MULTIMODAL = "multimodal"
EMBEDDING_MODALITIES: tuple[str, ...] = (
    EMBEDDING_MODALITY_TEXT,
    EMBEDDING_MODALITY_IMAGE,
    EMBEDDING_MODALITY_MULTIMODAL,
)
EMBEDDING_MODALITY_LABELS: dict[str, str] = {
    EMBEDDING_MODALITY_TEXT: "文字向量",
    EMBEDDING_MODALITY_IMAGE: "图片向量",
    EMBEDDING_MODALITY_MULTIMODAL: "多模态向量",
}

EMBEDDING_PROTOCOL_OPENAI = "openai"
EMBEDDING_PROTOCOL_DASHSCOPE = "dashscope"
EMBEDDING_PROTOCOLS: tuple[str, ...] = (
    EMBEDDING_PROTOCOL_OPENAI,
    EMBEDDING_PROTOCOL_DASHSCOPE,
)
EMBEDDING_PROTOCOL_LABELS: dict[str, str] = {
    EMBEDDING_PROTOCOL_OPENAI: "OpenAI 风格 /embeddings",
    EMBEDDING_PROTOCOL_DASHSCOPE: "百炼原生多模态",
}
MODEL_TASK_LABELS: dict[str, str] = {
    MODEL_TASK_RERANK: "重排序",
    MODEL_TASK_TOOL_SELECT: "选择工具",
    MODEL_TASK_DECISION: "决策链路",
    MODEL_TASK_TTS: "文字转语音",
    MODEL_TASK_STT: "语音转文字",
    MODEL_TASK_TEXT_TO_IMAGE: "文字生图片",
    MODEL_TASK_TEXT_TO_VIDEO: "文字生视频",
}
# Rerank and text-to-image are wired end-to-end today; the rest stay UI placeholders.
SUPPORTED_MODEL_TASKS: tuple[str, ...] = (MODEL_TASK_RERANK, MODEL_TASK_TEXT_TO_IMAGE)

RERANK_PROTOCOL_GENERIC = "generic"
RERANK_PROTOCOL_DASHSCOPE = "dashscope"
RERANK_PROTOCOLS: tuple[str, ...] = (
    RERANK_PROTOCOL_GENERIC,
    RERANK_PROTOCOL_DASHSCOPE,
)
RERANK_PROTOCOL_LABELS: dict[str, str] = {
    RERANK_PROTOCOL_GENERIC: "通用 /rerank",
    RERANK_PROTOCOL_DASHSCOPE: "DashScope rerank",
}

IMAGE_GEN_PROTOCOL_OPENAI = "openai"
IMAGE_GEN_PROTOCOL_DASHSCOPE = "dashscope"
IMAGE_GEN_PROTOCOLS: tuple[str, ...] = (
    IMAGE_GEN_PROTOCOL_OPENAI,
    IMAGE_GEN_PROTOCOL_DASHSCOPE,
)
IMAGE_GEN_PROTOCOL_LABELS: dict[str, str] = {
    IMAGE_GEN_PROTOCOL_OPENAI: "OpenAI 风格 /images/generations",
    IMAGE_GEN_PROTOCOL_DASHSCOPE: "DashScope 多模态生图",
}

# Legacy rows/types from before the generation/embedding/specialized split.
LEGACY_SPECIALIZED_TYPES: dict[str, str] = {
    "rerank": MODEL_TASK_RERANK,
    "decision": MODEL_TASK_DECISION,
}


def normalize_specialized_protocol(
    model_type: str, model_task: str, protocol: str = ""
) -> str:
    value = (protocol or "").strip()
    if model_type != MODEL_TYPE_SPECIALIZED:
        return ""
    if model_task == MODEL_TASK_RERANK:
        return value or RERANK_PROTOCOL_GENERIC
    if model_task == MODEL_TASK_TEXT_TO_IMAGE:
        return value or IMAGE_GEN_PROTOCOL_OPENAI
    return ""


def allowed_specialized_protocols(model_type: str, model_task: str) -> tuple[str, ...]:
    if model_type != MODEL_TYPE_SPECIALIZED:
        return ()
    if model_task == MODEL_TASK_RERANK:
        return RERANK_PROTOCOLS
    if model_task == MODEL_TASK_TEXT_TO_IMAGE:
        return IMAGE_GEN_PROTOCOLS
    return ()


def normalize_embedding_modality(model_type: str, modality: str = "") -> str:
    if model_type != MODEL_TYPE_EMBEDDING:
        return ""
    value = (modality or "").strip()
    return value if value in EMBEDDING_MODALITIES else EMBEDDING_MODALITY_TEXT


def normalize_embedding_protocol(model_type: str, protocol: str = "") -> str:
    if model_type != MODEL_TYPE_EMBEDDING:
        return ""
    value = (protocol or "").strip()
    return value if value in EMBEDDING_PROTOCOLS else EMBEDDING_PROTOCOL_OPENAI


def normalize_model_choice(model_type: str, model_task: str = "") -> tuple[str, str]:
    """Map legacy rerank/decision types onto specialized + task."""
    value = (model_type or MODEL_TYPE_TASK).strip()
    task = (model_task or "").strip()
    legacy_task = LEGACY_SPECIALIZED_TYPES.get(value)
    if legacy_task is not None:
        return MODEL_TYPE_SPECIALIZED, legacy_task
    if value != MODEL_TYPE_SPECIALIZED:
        return value, ""
    return MODEL_TYPE_SPECIALIZED, task

STAGE_CALL_POINTS: tuple[str, ...] = (
    CALL_POINT_DEFAULT,
    CALL_POINT_PLAIN_AGENT,
    CALL_POINT_GATEKEEPER,
    CALL_POINT_PLANNER,
    CALL_POINT_PLANNER_REPLAN,
    CALL_POINT_PLANNER_CHECKPOINT,
    CALL_POINT_ARGUMENT_BUILDER,
    CALL_POINT_REACT_TASK,
    CALL_POINT_REVIEWER,
    CALL_POINT_REPLY_FINALIZER,
    CALL_POINT_TERMINAL_JUDGE,
    CALL_POINT_PROFILE_EXTRACTOR,
    CALL_POINT_STATE_EXTRACTOR,
)

CALL_POINT_LABELS: dict[str, str] = {
    CALL_POINT_DEFAULT: "系统默认（未命中其他路由）",
    CALL_POINT_PLAIN_AGENT: "系统Agent(非业务)",
    CALL_POINT_GATEKEEPER: "① 守门员",
    CALL_POINT_PLANNER: "③ 计划器",
    CALL_POINT_PLANNER_REPLAN: "③ 计划器 · 重规划",
    CALL_POINT_PLANNER_CHECKPOINT: "③ 计划器 · 阶段总结",
    CALL_POINT_ARGUMENT_BUILDER: "④ 执行器 · 工具抽参",
    CALL_POINT_REACT_TASK: "④ 执行器 · 任务步骤",
    CALL_POINT_REVIEWER: "⑤ 审查器",
    CALL_POINT_REPLY_FINALIZER: "⑥ 回复收口",
    CALL_POINT_TERMINAL_JUDGE: "终止判断器",
    CALL_POINT_PROFILE_EXTRACTOR: "记忆抽取 / 合并",
    CALL_POINT_STATE_EXTRACTOR: "任务状态抽取",
}

PLUGIN_CALL_PREFIX = "plugin:"


def plugin_call_point(plugin_id: str) -> str:
    return f"{PLUGIN_CALL_PREFIX}{plugin_id.strip()}"


def is_plugin_call_point(call_point: str) -> bool:
    return (call_point or "").startswith(PLUGIN_CALL_PREFIX)


def plugin_id_from_call_point(call_point: str) -> str:
    return (call_point or "")[len(PLUGIN_CALL_PREFIX) :]


@dataclass(frozen=True)
class ProviderRow:
    provider_key: str
    provider_type: str
    base_url: str
    api_key_cipher: str
    model_name: str = ""
    display_name: str = ""
    extra_body: dict[str, Any] = field(default_factory=dict)
    fixed_temperature: float | None = None
    is_active: bool = True
    input_price_micro: int = 0
    output_price_micro: int = 0
    model_type: str = MODEL_TYPE_TASK
    model_task: str = ""
    specialized_protocol: str = ""
    embedding_modality: str = ""
    embedding_protocol: str = ""
    embedding_dim: int = 0
    context_window_tokens: int = 0
    max_output_tokens: int = 0
    reasoning_supported: bool = False
    reasoning_default: str = ""
    reasoning_param_style: str = ""
    vision_supported: bool = False


@dataclass(frozen=True)
class BindingRow:
    call_point: str
    scenario_id: str
    provider_key: str
    model_name: str
    temperature: float | None = None
    extra_body: dict[str, Any] = field(default_factory=dict)
    reasoning_level: str = ""
    is_active: bool = True


@dataclass(frozen=True)
class RegistrySnapshot:
    providers: dict[str, ProviderRow]
    bindings: dict[tuple[str, str], BindingRow]
    loaded_at: float


@dataclass(frozen=True)
class ResolvedModel:
    call_point: str
    scenario_id: str
    plugin_id: str
    provider_key: str
    provider_type: str
    base_url: str
    api_key: str
    model_name: str
    model_label: str
    temperature: float | None
    extra_body: dict[str, Any]
    source: str
    binding_key: str
    fixed_temperature: float | None = None
    input_price_micro: int = 0
    output_price_micro: int = 0
    embedding_dim: int = 0
    embedding_modality: str = ""
    embedding_protocol: str = ""
    context_window_tokens: int = 0
    max_output_tokens: int = 0
    reasoning_level: str = ""
    reasoning_supported: bool = False
    reasoning_param_style: str = ""
    vision_supported: bool = False


Loader = Any

_loader: Loader | None = None
_snapshot: RegistrySnapshot | None = None
_refresh_task: asyncio.Task[None] | None = None
_last_content: tuple[tuple[ProviderRow, ...], tuple[BindingRow, ...]] | None = None

_failures: dict[str, int] = {}
_open_until: dict[str, float] = {}


def binding_key(call_point: str, scenario_id: str) -> str:
    return f"{call_point}::{scenario_id or '*'}"


def configure(loader: Loader | None) -> None:
    global _loader, _snapshot, _last_content
    _loader = loader
    _snapshot = None
    _last_content = None


def invalidate() -> None:
    global _snapshot
    _snapshot = None


async def refresh() -> bool:
    global _snapshot, _last_content
    loader = _loader
    if loader is None:
        return False
    try:
        providers, bindings = await loader()
    except Exception as exc:  # noqa: BLE001 - config read failure must fall back to env
        logger.warning("[LLM] registry refresh failed, keeping previous snapshot: {}", str(exc)[:200])
        return False
    _snapshot = RegistrySnapshot(
        providers={row.provider_key: row for row in providers if row.is_active},
        bindings={(row.call_point, row.scenario_id): row for row in bindings if row.is_active},
        loaded_at=time.monotonic(),
    )
    content = (
        tuple(row for row in providers if row.is_active),
        tuple(row for row in bindings if row.is_active),
    )
    if content != _last_content:
        _last_content = content
        logger.info(
            "[LLM] registry refreshed: providers={} bindings={}",
            len(_snapshot.providers),
            len(_snapshot.bindings),
        )
    return True


async def _refresh_loop() -> None:
    while True:
        await asyncio.sleep(max(1, int(settings.llm_registry_ttl_seconds)))
        await refresh()


def start_refresh_loop() -> None:
    global _refresh_task
    if not settings.llm_dynamic_enabled:
        return
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = asyncio.create_task(_refresh_loop())


async def stop_refresh_loop() -> None:
    global _refresh_task
    task = _refresh_task
    _refresh_task = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def reset_state_for_tests() -> None:
    global _loader, _snapshot, _refresh_task, _last_content
    _loader = None
    _snapshot = None
    _refresh_task = None
    _last_content = None
    _failures.clear()
    _open_until.clear()


def snapshot_loaded() -> bool:
    return _snapshot is not None


def snapshot_age_seconds() -> float:
    return -1.0 if _snapshot is None else time.monotonic() - _snapshot.loaded_at


def snapshot_provider_keys() -> set[str]:
    return set(_snapshot.providers) if _snapshot else set()


def snapshot_bindings() -> list[BindingRow]:
    return list(_snapshot.bindings.values()) if _snapshot else []


def _effective_reasoning_level(
    *,
    base_url: str,
    style_override: str,
    supported: bool,
    provider_level: str,
    binding_level: str = "",
    model_name: str = "",
) -> str:
    """Only adjustable models may emit a level; invalid levels fall back to inherit."""
    if not supported:
        return ""
    style = reasoning.style_for(
        model_prices.vendor_for_base_url(base_url), style_override, model_name
    )
    allowed = reasoning.allowed_levels(style)
    inherited = provider_level if provider_level in allowed else ""
    override = binding_level if binding_level in allowed else ""
    return override or inherited


def provider_override(provider_key: str) -> ResolvedModel | None:
    """Resolve an explicit provider pick (e.g. an Agent-level model override)."""
    if not provider_key or _snapshot is None:
        return None
    provider = _snapshot.providers.get(provider_key)
    if provider is None:
        return None
    if provider.model_type != MODEL_TYPE_TASK:
        logger.warning(
            "[LLM] provider {} is not a task model; ignore Agent-level override",
            provider.provider_key,
        )
        return None
    try:
        api_key = decrypt_secret(provider.api_key_cipher)
    except SecretCodecError:
        return None
    return ResolvedModel(
        call_point="",
        scenario_id="",
        plugin_id="",
        provider_key=provider.provider_key,
        provider_type=provider.provider_type,
        base_url=provider.base_url,
        api_key=api_key,
        model_name=provider.model_name,
        model_label=provider.display_name or provider.model_name,
        temperature=None,
        extra_body=dict(provider.extra_body or {}),
        source="provider",
        binding_key=f"provider::{provider.provider_key}",
        fixed_temperature=provider.fixed_temperature,
        input_price_micro=provider.input_price_micro,
        output_price_micro=provider.output_price_micro,
        context_window_tokens=provider.context_window_tokens,
        max_output_tokens=provider.max_output_tokens,
        reasoning_level=_effective_reasoning_level(
            base_url=provider.base_url,
            style_override=provider.reasoning_param_style,
            supported=provider.reasoning_supported,
            provider_level=provider.reasoning_default,
            model_name=provider.model_name,
        ),
        reasoning_supported=provider.reasoning_supported,
        reasoning_param_style=provider.reasoning_param_style,
        vision_supported=provider.vision_supported,
    )


def _binding_for(point: str, scenario_id: str) -> BindingRow | None:
    if _snapshot is None:
        return None
    return _snapshot.bindings.get((point or CALL_POINT_DEFAULT, scenario_id or ""))


def _candidates(call_point: str, scenario_id: str, plugin_id: str) -> list[tuple[str, str, str]]:
    point = call_point or CALL_POINT_DEFAULT
    scenario = scenario_id or ""
    candidates: list[tuple[str, str, str]] = []
    if plugin_id:
        plugin_point = plugin_call_point(plugin_id)
        if scenario:
            candidates.append((plugin_point, scenario, "plugin_scenario"))
        candidates.append((plugin_point, "", "plugin"))
    if scenario:
        if point != CALL_POINT_DEFAULT:
            candidates.append((point, scenario, "stage_scenario"))
        candidates.append((CALL_POINT_DEFAULT, scenario, "default_scenario"))
    if point != CALL_POINT_DEFAULT:
        candidates.append((point, "", "stage"))
    candidates.append((CALL_POINT_DEFAULT, "", "default"))
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str, str]] = []
    for item in candidates:
        key = (item[0], item[1])
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def resolve(call_point: str, scenario_id: str = "", plugin_id: str = "") -> ResolvedModel | None:
    if not settings.llm_dynamic_enabled or _snapshot is None:
        return None
    for point, scenario, source in _candidates(call_point, scenario_id, plugin_id):
        binding = _binding_for(point, scenario)
        if binding is None:
            continue
        key = binding_key(point, scenario)
        if breaker_open(key):
            logger.warning("[LLM] breaker open for {}; falling back", key)
            return None
        provider = _snapshot.providers.get(binding.provider_key)
        if provider is None:
            logger.warning(
                "[LLM] binding {} -> provider {} missing/inactive; fallback",
                key,
                binding.provider_key,
            )
            continue
        try:
            api_key = decrypt_secret(provider.api_key_cipher)
        except SecretCodecError as exc:
            logger.warning("[LLM] decrypt provider {} failed: {}", provider.provider_key, str(exc)[:120])
            continue
        model_name = provider.model_name or binding.model_name
        if not model_name:
            logger.warning("[LLM] binding {} has no model name; skip", key)
            continue
        return ResolvedModel(
            call_point=point,
            scenario_id=scenario,
            plugin_id=plugin_id,
            provider_key=provider.provider_key,
            provider_type=provider.provider_type,
            base_url=provider.base_url,
            api_key=api_key,
            model_name=model_name,
            model_label=provider.display_name or model_name,
            temperature=binding.temperature,
            extra_body={**(provider.extra_body or {}), **(binding.extra_body or {})},
            source=source,
            binding_key=key,
            fixed_temperature=provider.fixed_temperature,
            input_price_micro=provider.input_price_micro,
            output_price_micro=provider.output_price_micro,
            context_window_tokens=provider.context_window_tokens,
            max_output_tokens=provider.max_output_tokens,
            reasoning_level=_effective_reasoning_level(
                base_url=provider.base_url,
                style_override=provider.reasoning_param_style,
                supported=provider.reasoning_supported,
                provider_level=provider.reasoning_default,
                binding_level=binding.reasoning_level,
                model_name=model_name,
            ),
            reasoning_supported=provider.reasoning_supported,
            reasoning_param_style=provider.reasoning_param_style,
            vision_supported=provider.vision_supported,
        )
    return None


def resolve_embedding_default() -> ResolvedModel | None:
    """Exact binding only: no stage/default fallback, no env fallback."""
    if not settings.llm_dynamic_enabled or _snapshot is None:
        return None
    binding = _snapshot.bindings.get((CALL_POINT_EMBEDDING_DEFAULT, ""))
    if binding is None:
        return None
    provider = _snapshot.providers.get(binding.provider_key)
    if provider is None:
        return None
    # 关键守卫：默认向量绑定必须指向 embedding 类型；误绑 task 模型时拒绝，避免运行时向量化失败
    if provider.model_type != MODEL_TYPE_EMBEDDING:
        logger.warning(
            "[LLM] embedding_default -> {} is not an embedding model; ignore",
            provider.provider_key,
        )
        return None
    # 存量知识库会回退到默认向量模型；图片模型不能编码纯文字知识库。
    if resolve_embedding_modality(provider) == EMBEDDING_MODALITY_IMAGE:
        logger.warning(
            "[LLM] embedding_default -> {} is image-only; ignore",
            provider.provider_key,
        )
        return None
    return _resolved_embedding(provider, call_point=CALL_POINT_EMBEDDING_DEFAULT, source="embedding_default")


def resolve_embedding_provider(provider_key: str) -> ResolvedModel | None:
    """Resolve an explicitly selected embedding model (KB primary/secondary slot)."""
    if not provider_key or _snapshot is None:
        return None
    provider = _snapshot.providers.get(provider_key)
    if provider is None or provider.model_type != MODEL_TYPE_EMBEDDING:
        return None
    return _resolved_embedding(provider, call_point="", source="provider")


def resolve_embedding_modality(provider: ProviderRow) -> str:
    return normalize_embedding_modality(provider.model_type, provider.embedding_modality)


def _resolved_embedding(
    provider: ProviderRow, *, call_point: str, source: str
) -> ResolvedModel | None:
    if not provider.model_name:
        return None
    try:
        api_key = decrypt_secret(provider.api_key_cipher)
    except SecretCodecError:
        return None
    return ResolvedModel(
        call_point=call_point,
        scenario_id="",
        plugin_id="",
        provider_key=provider.provider_key,
        provider_type=provider.provider_type,
        base_url=provider.base_url,
        api_key=api_key,
        model_name=provider.model_name,
        model_label=provider.display_name or provider.model_name,
        temperature=None,
        extra_body=dict(provider.extra_body or {}),
        source=source,
        binding_key=binding_key(call_point, "") if call_point else f"provider::{provider.provider_key}",
        embedding_dim=provider.embedding_dim,
        embedding_modality=normalize_embedding_modality(
            provider.model_type, provider.embedding_modality
        ),
        embedding_protocol=normalize_embedding_protocol(
            provider.model_type, provider.embedding_protocol
        ),
    )


def breaker_open(key: str) -> bool:
    until = _open_until.get(key, 0.0)
    if until <= 0:
        return False
    if time.monotonic() < until:
        return True
    _open_until.pop(key, None)
    _failures.pop(key, None)
    return False


def note_failure(key: str) -> None:
    threshold = max(1, int(settings.llm_breaker_threshold))
    count = _failures.get(key, 0) + 1
    _failures[key] = count
    if count >= threshold:
        seconds = max(1, int(settings.llm_breaker_seconds))
        _open_until[key] = time.monotonic() + seconds
        _failures[key] = 0
        logger.warning("[LLM] breaker OPEN for {} ({}s)", key, seconds)


def note_success(key: str) -> None:
    _failures.pop(key, None)
    _open_until.pop(key, None)
