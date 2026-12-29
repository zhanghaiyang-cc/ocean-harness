from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from loguru import logger
from pydantic import PrivateAttr

from app.core import llm_registry, model_prices, reasoning
from app.core.config import settings
from app.core.reasoning_sink import report_reasoning
from app.core.secret_codec import mask_api_key
from app.core.usage import (
    UsageAccumulator,
    UsageDelta,
    UsageMeta,
    extract_usage,
    record_call,
)


class LLMNotConfigured(RuntimeError):
    pass


# Shared async transport: created once so per-request model construction does not
# leak HTTP connection pools. ``trust_env`` controls system-proxy inheritance.
_HTTP_ASYNC_CLIENT = httpx.AsyncClient(
    trust_env=settings.llm_trust_env,
    timeout=settings.llm_timeout_seconds,
)

_ANTHROPIC_HTTP_ASYNC_CLIENT: Any = None
_ANTHROPIC_CHAT_CLASS: Any = None


def _anthropic_async_client() -> Any:
    # anthropic SDK 2.x rejects httpx.AsyncClient and speaks httpx2.
    global _ANTHROPIC_HTTP_ASYNC_CLIENT
    if _ANTHROPIC_HTTP_ASYNC_CLIENT is None:
        import httpx2

        _ANTHROPIC_HTTP_ASYNC_CLIENT = httpx2.AsyncClient(
            trust_env=settings.llm_trust_env,
            timeout=settings.llm_timeout_seconds,
        )
    return _ANTHROPIC_HTTP_ASYNC_CLIENT


def _anthropic_chat_class() -> Any:
    global _ANTHROPIC_CHAT_CLASS
    if _ANTHROPIC_CHAT_CLASS is not None:
        return _ANTHROPIC_CHAT_CLASS
    try:
        from langchain_anthropic import ChatAnthropic
    except ImportError as exc:
        raise LLMNotConfigured(
            "Anthropic 协议需要 langchain-anthropic：请执行 uv pip install -e . 更新依赖"
        ) from exc

    class AnthropicChat(ChatAnthropic):
        """Map the OpenAI-only ``json_mode`` onto Anthropic tool calling."""

        def with_structured_output(
            self,
            schema: Any,
            *,
            include_raw: bool = False,
            method: str = "function_calling",
            **kwargs: Any,
        ) -> Any:
            if method == "json_mode":
                method = "function_calling"
            return super().with_structured_output(
                schema, include_raw=include_raw, method=method, **kwargs
            )

    _ANTHROPIC_CHAT_CLASS = AnthropicChat
    return AnthropicChat


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _reasoning_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("content", "text", "reasoning_content"):
            text = _reasoning_value(value.get(key))
            if text:
                return text
        return ""
    if isinstance(value, (list, tuple)):
        return "".join(_reasoning_value(item) for item in value).strip()
    return ""


def extract_reasoning(value: Any) -> str:
    """Pull provider-specific reasoning text out of a message or raw dict."""
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ("reasoning_content", "reasoning", "thinking"):
            text = _reasoning_value(value.get(key))
            if text:
                return text
        return ""
    for attr in ("additional_kwargs", "response_metadata"):
        text = extract_reasoning(getattr(value, attr, None))
        if text:
            return text
    return ""


def _raw_choice_reasoning(response: Any, field: str) -> str:
    if isinstance(response, dict):
        choices = response.get("choices")
    else:
        choices = getattr(response, "choices", None)
    if not isinstance(choices, (list, tuple)) or not choices:
        return ""
    first = choices[0]
    payload = first.get(field) if isinstance(first, dict) else getattr(first, field, None)
    if payload is None:
        return ""
    if isinstance(payload, dict):
        return extract_reasoning(payload)
    text = getattr(payload, "reasoning_content", None) or getattr(
        payload, "reasoning", None
    )
    if text:
        return _reasoning_value(text)
    extras = getattr(payload, "model_extra", None)
    return extract_reasoning(extras) if isinstance(extras, dict) else ""


class ReasoningChatOpenAI(ChatOpenAI):
    """Keep provider reasoning fields that ``ChatOpenAI`` drops.

    langchain-openai only targets the official OpenAI schema, so
    ``reasoning_content`` from DeepSeek/Qwen/Ark/vLLM is discarded. We copy it
    into ``additional_kwargs`` for both streaming and non-streaming calls, and
    (when ``echo_reasoning`` is on) put it back on the wire for assistant
    tool-call turns, which DashScope-style providers require.
    """

    _echo_reasoning: bool = PrivateAttr(default=False)

    def _get_request_payload(
        self, input_: Any, *, stop: list[str] | None = None, **kwargs: Any
    ) -> dict:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if not self._echo_reasoning:
            return payload
        wire_messages = payload.get("messages")
        if not isinstance(wire_messages, list):
            return payload
        try:
            sources = self._convert_input(input_).to_messages()
        except Exception:  # noqa: BLE001 - payload remains usable without the echo
            return payload
        for source, wire in zip(sources, wire_messages):
            if not isinstance(source, AIMessage) or not isinstance(wire, dict):
                continue
            text = (source.additional_kwargs or {}).get("reasoning_content")
            if not isinstance(text, str) or not text:
                continue
            # Only tool-call turns: that is where DashScope requires the echo.
            if wire.get("tool_calls") and "reasoning_content" not in wire:
                wire["reasoning_content"] = text
        return payload

    def _create_chat_result(
        self, response: Any, generation_info: dict | None = None
    ) -> Any:
        result = super()._create_chat_result(response, generation_info)
        reasoning = _raw_choice_reasoning(response, "message")
        if reasoning and result.generations:
            message = result.generations[0].message
            kwargs = getattr(message, "additional_kwargs", None)
            if isinstance(kwargs, dict):
                kwargs.setdefault("reasoning_content", reasoning)
        return result

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict,
        default_chunk_class: type,
        base_generation_info: dict | None,
    ) -> Any:
        generation = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if generation is None:
            return None
        reasoning = _raw_choice_reasoning(chunk, "delta")
        message = getattr(generation, "message", None)
        if reasoning and message is not None:
            kwargs = getattr(message, "additional_kwargs", None)
            if isinstance(kwargs, dict):
                kwargs["reasoning_content"] = kwargs.get("reasoning_content", "") + reasoning
        return generation


class DeepSeekChatOpenAI(ReasoningChatOpenAI):
    """Keep DeepSeek's top-level cache fields when usage is streamed.

    langchain maps ``prompt_tokens_details.cached_tokens`` into usage_metadata,
    but DeepSeek reports ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``
    at the top level of the raw usage chunk.
    """

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict,
        default_chunk_class: type,
        base_generation_info: dict | None,
    ) -> Any:
        generation = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        usage = chunk.get("usage") if isinstance(chunk, dict) else None
        message = getattr(generation, "message", None)
        if usage and message is not None:
            message.response_metadata["token_usage"] = usage
        return generation


def _error_delta(started: float, exc: Exception) -> UsageDelta:
    return UsageDelta(
        0,
        0,
        0,
        0,
        0,
        0,
        status="error",
        error=str(exc)[:500],
        latency_ms=_elapsed_ms(started),
    )


def _clip_text(value: Any) -> str:
    limit = max(100, int(settings.langfuse_max_chars))
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            value = str(value)
    return value if len(value) <= limit else value[:limit] + "…(truncated)"


def _content_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "\n".join(text for item in value if (text := _content_text(item)))
    if isinstance(value, dict):
        block_type = value.get("type")
        if block_type == "text":
            return _content_text(value.get("text"))
        if block_type == "thinking":
            return ""
        content = value.get("content")
        if content is not None:
            return _content_text(content)
        return _clip_text(value)
    content = getattr(value, "content", None)
    if content is not None:
        return _content_text(content)
    return str(value)


def _input_text(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    source = args[0] if args else kwargs.get("input")
    return _clip_text(_content_text(source))


def _output_text(result: Any) -> str:
    if isinstance(result, dict):
        raw = result.get("raw")
        return _clip_text(_content_text(raw if raw is not None else result))
    return _clip_text(_content_text(getattr(result, "content", result)))


class MeteredStructuredRunnable:
    """Keeps ``include_raw`` usage while preserving the parse-error contract."""

    def __init__(self, runnable: Any, meta: UsageMeta) -> None:
        self._runnable = runnable
        self._meta = meta

    def __getattr__(self, name: str) -> Any:
        if name in {"_runnable", "_meta"}:
            raise AttributeError(name)
        return getattr(self._runnable, name)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        occurred_at = _utc_now()
        prompt = _input_text(args, kwargs)
        try:
            result = await self._runnable.ainvoke(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - record then re-raise
            delta = _error_delta(started, exc)
            delta.occurred_at = occurred_at
            delta.input_text = prompt
            record_call(self._meta, delta)
            raise
        if isinstance(result, dict):
            raw = result.get("raw")
            parsed = result.get("parsed")
            parsing_error = result.get("parsing_error")
        else:
            raw = getattr(result, "raw", None)
            parsed = getattr(result, "parsed", None)
            parsing_error = getattr(result, "parsing_error", None)
        delta = extract_usage(raw) if raw is not None else UsageDelta(0, 0, 0, 0, 0, 0, usage_missing=True)
        delta.occurred_at = occurred_at
        delta.latency_ms = _elapsed_ms(started)
        delta.input_text = prompt
        delta.output_text = _output_text(result)
        record_call(self._meta, delta)
        report_reasoning(self._meta.call_point, extract_reasoning(raw if raw is not None else result))
        if parsing_error:
            raise parsing_error
        return parsed


class MeteredChatModel:
    """Thin passthrough that records token usage for every real LLM call."""

    def __init__(self, model: Any, meta: UsageMeta | None = None) -> None:
        self._model = model
        self._meta = meta or UsageMeta(call_point="default")

    def __getattr__(self, name: str) -> Any:
        if name in {"_model", "_meta"}:
            raise AttributeError(name)
        return getattr(self._model, name)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        occurred_at = _utc_now()
        prompt = _input_text(args, kwargs)
        try:
            result = await self._model.ainvoke(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - record then re-raise
            delta = _error_delta(started, exc)
            delta.occurred_at = occurred_at
            delta.input_text = prompt
            record_call(self._meta, delta)
            raise
        delta = extract_usage(result)
        delta.occurred_at = occurred_at
        delta.latency_ms = _elapsed_ms(started)
        delta.input_text = prompt
        delta.output_text = _output_text(result)
        record_call(self._meta, delta)
        report_reasoning(self._meta.call_point, extract_reasoning(result))
        return result

    def astream(self, *args: Any, **kwargs: Any) -> Any:
        meta = self._meta
        prompt = _input_text(args, kwargs)

        async def _gen():
            started = time.monotonic()
            occurred_at = _utc_now()
            accumulator = UsageAccumulator()
            parts: list[str] = []
            try:
                async for chunk in self._model.astream(*args, **kwargs):
                    accumulator.add(chunk)
                    reasoning = extract_reasoning(chunk)
                    if reasoning:
                        report_reasoning(meta.call_point, reasoning)
                    text = _content_text(getattr(chunk, "content", ""))
                    if text:
                        parts.append(text)
                    yield chunk
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - record partial usage then re-raise
                delta = accumulator.finish()
                delta.occurred_at = occurred_at
                delta.stream = True
                delta.status = "error"
                delta.error = str(exc)[:500]
                delta.latency_ms = _elapsed_ms(started)
                delta.input_text = prompt
                delta.output_text = _clip_text("".join(parts))
                record_call(meta, delta)
                raise
            delta = accumulator.finish()
            delta.occurred_at = occurred_at
            delta.stream = True
            delta.latency_ms = _elapsed_ms(started)
            delta.input_text = prompt
            delta.output_text = _clip_text("".join(parts))
            record_call(meta, delta)

        return _gen()

    def with_structured_output(self, schema: Any, **kwargs: Any) -> MeteredStructuredRunnable:
        # Usage is dropped by the schema parser unless raw output is kept.
        kwargs["include_raw"] = True
        return MeteredStructuredRunnable(
            self._model.with_structured_output(schema, **kwargs), self._meta
        )

    def bind_tools(self, *args: Any, **kwargs: Any) -> MeteredChatModel:
        return MeteredChatModel(self._model.bind_tools(*args, **kwargs), self._meta)


def _build_chat_model(
    *,
    base_url: str,
    api_key: str,
    model: str,
    temperature: float,
    provider_type: str = llm_registry.PROVIDER_TYPE_OPENAI,
    fixed_temperature: float | None = None,
    extra_body: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    streaming: bool = False,
    timeout: float | None = None,
    meta: UsageMeta | None = None,
    metered: bool = True,
    echo_reasoning: bool = False,
) -> Any:
    # A provider may pin temperature (e.g. Kimi K3 only accepts 1);
    # the fixed value wins over every caller/binding default.
    effective_temperature = (
        temperature if fixed_temperature is None else fixed_temperature
    )
    effective_timeout = settings.llm_timeout_seconds if timeout is None else timeout
    if provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC:
        anthropic_kwargs: dict[str, Any] = {
            "model": model,
            "api_key": api_key,
            "base_url": base_url,
            "temperature": effective_temperature,
            "max_tokens": max_tokens,
            "timeout": effective_timeout,
            "max_retries": 1,
            "streaming": streaming,
            "stream_usage": settings.llm_stream_usage,
            # Same proxy rule as the OpenAI client above.
            "http_async_client": _anthropic_async_client(),
        }
        if extra_body:
            # The SDK merges extra_body into the request body last, matching
            # the OpenAI-compatible provider semantics.
            anthropic_kwargs["model_kwargs"] = {"extra_body": dict(extra_body)}
        chat: Any = _anthropic_chat_class()(**anthropic_kwargs)
    else:
        kwargs: dict[str, Any] = {
            "model": model,
            "api_key": api_key,
            "base_url": base_url,
            "temperature": effective_temperature,
            "timeout": effective_timeout,
            "max_retries": 1,
            "streaming": streaming,
            # Only streaming requests use it; langchain ignores stream_options otherwise.
            "stream_usage": settings.llm_stream_usage,
            # By default the OpenAI client would inherit macOS/system proxy settings.
            # That breaks localhost/vLLM endpoints with opaque 502s, so direct is the default.
            "http_async_client": _HTTP_ASYNC_CLIENT,
        }
        if extra_body:
            kwargs["extra_body"] = extra_body
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        chat_class = (
            DeepSeekChatOpenAI
            if meta is not None and meta.vendor == "deepseek"
            else ReasoningChatOpenAI
        )
        chat = chat_class(**kwargs)
        if echo_reasoning:
            chat._echo_reasoning = True
    if not metered:
        return chat
    return MeteredChatModel(chat, meta)


def _env_chat_model(
    *,
    model: str | None = None,
    temperature: float | None = None,
    extra_body: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    streaming: bool = False,
    reasoning_level: str = "",
    meta: UsageMeta | None = None,
    via_fallback: bool = False,
) -> Any:
    if not settings.llm_api_key:
        raise LLMNotConfigured(
            "未配置默认模型：请在后台「模型配置」中设置默认路由，或填写 OH_LLM_API_KEY"
        )
    request_extra = (
        _reasoning_extra(
            settings.llm_base_url,
            "",
            "",
            reasoning_level,
            model_name=model or settings.llm_model,
        )
        if reasoning_level
        else {}
    )
    merged_extra = {**(extra_body or {}), **request_extra}
    return _build_chat_model(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=model or settings.llm_model,
        temperature=settings.llm_temperature if temperature is None else temperature,
        extra_body=merged_extra or None,
        max_tokens=max_tokens,
        streaming=streaming,
        meta=meta,
        metered=True,
    )


class FallbackChatModel:
    """Primary dynamic model with one-shot fallback to environment configuration."""

    def __init__(
        self,
        primary: Any,
        build_fallback: Callable[[], Any],
        *,
        binding_key: str,
        call_point: str,
        transform: Callable[[Any], Any] | None = None,
    ) -> None:
        self._primary = primary
        self._build_fallback = build_fallback
        self._binding_key = binding_key
        self._call_point = call_point
        self._transform = transform

    def __getattr__(self, name: str) -> Any:
        if name in {"_primary", "_build_fallback", "_binding_key", "_call_point", "_transform"}:
            raise AttributeError(name)
        return getattr(self._primary, name)

    def _clone(self, transform: Callable[[Any], Any]) -> FallbackChatModel:
        previous = self._transform
        composed = (lambda model: transform(previous(model))) if previous else transform
        return FallbackChatModel(
            self._primary,
            self._build_fallback,
            binding_key=self._binding_key,
            call_point=self._call_point,
            transform=composed,
        )

    def _runnable(self, model: Any) -> Any:
        return self._transform(model) if self._transform else model

    def with_structured_output(self, *args: Any, **kwargs: Any) -> FallbackChatModel:
        return self._clone(lambda model: model.with_structured_output(*args, **kwargs))

    def bind_tools(self, *args: Any, **kwargs: Any) -> FallbackChatModel:
        return self._clone(lambda model: model.bind_tools(*args, **kwargs))

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        try:
            result = await self._runnable(self._primary).ainvoke(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return await self._retry_with_fallback(exc, "ainvoke", args, kwargs)
        llm_registry.note_success(self._binding_key)
        return result

    def astream(self, *args: Any, **kwargs: Any) -> Any:
        async def _gen():
            yielded = False
            try:
                async for chunk in self._runnable(self._primary).astream(*args, **kwargs):
                    yielded = True
                    yield chunk
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if yielded:
                    raise
                llm_registry.note_failure(self._binding_key)
                logger.warning("[LLM] stream primary failed, fallback: {}", str(exc)[:160])
                fallback = self._fallback_model(exc)
                async for chunk in self._runnable(fallback).astream(*args, **kwargs):
                    yield chunk
                return
            llm_registry.note_success(self._binding_key)

        return _gen()

    async def _retry_with_fallback(
        self, exc: Exception, op: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        llm_registry.note_failure(self._binding_key)
        logger.warning(
            "[LLM] dynamic model failed, fallback to env: call_point={} op={} err={}",
            self._call_point,
            op,
            str(exc)[:180],
        )
        fallback = self._fallback_model(exc)
        try:
            return await self._runnable(fallback).ainvoke(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as fallback_exc:  # noqa: BLE001
            logger.error("[LLM] fallback model also failed: {}", str(fallback_exc)[:180])
            raise fallback_exc from exc

    def _fallback_model(self, primary_exc: Exception) -> Any:
        try:
            return self._build_fallback()
        except Exception as build_exc:  # noqa: BLE001 - env may be intentionally unconfigured
            logger.error("[LLM] env fallback is unavailable: {}", str(build_exc)[:160])
            raise primary_exc from build_exc


def _reasoning_extra(
    base_url: str,
    style_override: str,
    level: str,
    override_level: str = "",
    model_name: str = "",
) -> dict[str, Any]:
    style = reasoning.style_for(
        model_prices.vendor_for_base_url(base_url), style_override, model_name
    )
    requested = reasoning.normalize_level(override_level)
    return reasoning.build_reasoning_extra(style, requested or level)


def _resolve_max_tokens(requested: int | None, provider_cap: int | None) -> int | None:
    """A call-site budget never exceeds the provider's configured output cap."""

    if requested is None:
        return provider_cap or None
    if provider_cap and provider_cap > 0:
        return min(requested, provider_cap)
    return requested


def get_chat_model(
    model: str | None = None,
    temperature: float | None = None,
    *,
    call_point: str = llm_registry.CALL_POINT_DEFAULT,
    scenario_id: str = "",
    plugin_id: str = "",
    extra_body: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    streaming: bool = False,
    reasoning_level: str = "",
) -> Any:
    override = llm_registry.provider_override(model or "")
    if override is not None:
        logger.info(
            "[LLM] model override -> provider {}/{}", override.provider_key, override.model_name
        )
        reasoning_extra = _reasoning_extra(
            override.base_url,
            override.reasoning_param_style,
            override.reasoning_level,
            model_name=override.model_name,
        )
        # An explicit model level is locked; a request-level override only fills
        # in when the model is left on "default" (no level).
        request_extra = (
            _reasoning_extra(
                override.base_url,
                override.reasoning_param_style,
                "",
                reasoning_level,
                model_name=override.model_name,
            )
            if reasoning_level and not override.reasoning_level
            else {}
        )
        effective_max_tokens = _resolve_max_tokens(
            max_tokens, override.max_output_tokens
        )
        return _build_chat_model(
            base_url=override.base_url,
            api_key=override.api_key,
            model=override.model_name,
            temperature=settings.llm_temperature if temperature is None else temperature,
            provider_type=override.provider_type,
            fixed_temperature=override.fixed_temperature,
            extra_body={
                **reasoning_extra,
                **override.extra_body,
                **(extra_body or {}),
                **request_extra,
            },
            max_tokens=effective_max_tokens,
            streaming=streaming,
            meta=UsageMeta(
                call_point=call_point,
                plugin_id=plugin_id,
                scenario_id=scenario_id,
                provider_key=override.provider_key,
                model_name=override.model_name,
                vendor=model_prices.vendor_for_base_url(override.base_url),
                input_price_micro=override.input_price_micro,
                output_price_micro=override.output_price_micro,
            ),
        )
    resolved = llm_registry.resolve(call_point, scenario_id, plugin_id)
    if resolved is not None and not llm_registry.breaker_open(resolved.binding_key):
        effective_temperature = temperature
        if effective_temperature is None:
            effective_temperature = (
                resolved.temperature if resolved.temperature is not None else settings.llm_temperature
            )
        reasoning_extra = _reasoning_extra(
            resolved.base_url,
            resolved.reasoning_param_style,
            resolved.reasoning_level,
            model_name=resolved.model_name,
        )
        # An explicit model/binding level is locked; a request-level override
        # only fills in when the resolved level is empty (model on "default").
        request_extra = (
            _reasoning_extra(
                resolved.base_url,
                resolved.reasoning_param_style,
                "",
                reasoning_level,
                model_name=resolved.model_name,
            )
            if reasoning_level and not resolved.reasoning_level
            else {}
        )
        effective_max_tokens = _resolve_max_tokens(
            max_tokens, resolved.max_output_tokens
        )
        primary = _build_chat_model(
            base_url=resolved.base_url,
            api_key=resolved.api_key,
            model=model or resolved.model_name,
            temperature=effective_temperature,
            provider_type=resolved.provider_type,
            fixed_temperature=resolved.fixed_temperature,
            extra_body={
                **reasoning_extra,
                **resolved.extra_body,
                **(extra_body or {}),
                **request_extra,
            },
            max_tokens=effective_max_tokens,
            streaming=streaming,
            meta=UsageMeta(
                call_point=call_point,
                plugin_id=plugin_id,
                scenario_id=scenario_id,
                provider_key=resolved.provider_key,
                model_name=model or resolved.model_name,
                vendor=model_prices.vendor_for_base_url(resolved.base_url),
                input_price_micro=resolved.input_price_micro,
                output_price_micro=resolved.output_price_micro,
            ),
        )
        logger.info(
            "[LLM] route call_point={} scenario={} plugin={} -> {}/{} ({})",
            call_point,
            scenario_id or "*",
            plugin_id or "*",
            resolved.provider_key,
            model or resolved.model_name,
            resolved.source,
        )

        def _build_fallback() -> Any:
            return _env_chat_model(
                model=model,
                temperature=temperature,
                extra_body=extra_body,
                max_tokens=max_tokens,
                streaming=streaming,
                reasoning_level=reasoning_level,
                via_fallback=True,
                meta=UsageMeta(
                    call_point=call_point,
                    plugin_id=plugin_id,
                    scenario_id=scenario_id,
                    provider_key="env-default",
                    model_name=settings.llm_model,
                    vendor=model_prices.vendor_for_base_url(settings.llm_base_url),
                    via_fallback=True,
                ),
            )

        return FallbackChatModel(
            primary,
            _build_fallback,
            binding_key=resolved.binding_key,
            call_point=call_point,
        )

    return _env_chat_model(
        model=model,
        temperature=temperature,
        extra_body=extra_body,
        max_tokens=max_tokens,
        streaming=streaming,
        reasoning_level=reasoning_level,
        meta=UsageMeta(
            call_point=call_point,
            plugin_id=plugin_id,
            scenario_id=scenario_id,
            provider_key="env-default",
            model_name=settings.llm_model,
            vendor=model_prices.vendor_for_base_url(settings.llm_base_url),
        ),
    )


get_chat_model._oh_llm_routing = True  # type: ignore[attr-defined]


def with_reasoning_override(factory: Any, level: str) -> Any:
    """Inject a per-turn reasoning level into every model built by ``factory``.

    Only routing-aware factories are wrapped: test doubles without the marker
    keep their existing no-kwargs contract.
    """

    value = reasoning.normalize_level(level)
    if not value or not getattr(factory, "_oh_llm_routing", False):
        return factory

    def wrapped(**kwargs: Any) -> Any:
        kwargs.setdefault("reasoning_level", value)
        return factory(**kwargs)

    wrapped._oh_llm_routing = True  # type: ignore[attr-defined]
    return wrapped


def routing_factory(
    base: Any,
    *,
    call_point: str,
    scenario_id: str = "",
    plugin_id: str = "",
) -> Any:
    """Attach routing coordinates to a factory, but leave test fakes untouched."""
    target = base or get_chat_model
    if not getattr(target, "_oh_llm_routing", False):
        return target

    def factory(**kwargs: Any) -> Any:
        kwargs.setdefault("call_point", call_point)
        kwargs.setdefault("scenario_id", scenario_id)
        kwargs.setdefault("plugin_id", plugin_id)
        return target(**kwargs)

    factory._oh_llm_routing = True  # type: ignore[attr-defined]
    return factory


def get_direct_chat_model(
    *,
    base_url: str,
    api_key: str,
    model: str,
    temperature: float = 0.0,
    provider_type: str = llm_registry.PROVIDER_TYPE_OPENAI,
    fixed_temperature: float | None = None,
    max_tokens: int | None = 1,
    extra_body: dict[str, Any] | None = None,
    timeout: float | None = None,
    streaming: bool = False,
    meta: UsageMeta | None = None,
    echo_reasoning: bool = False,
) -> Any:
    """Build a direct provider model; pass ``meta`` to record usage in the current scope."""
    return _build_chat_model(
        base_url=base_url,
        api_key=api_key,
        model=model,
        temperature=temperature,
        provider_type=provider_type,
        fixed_temperature=fixed_temperature,
        max_tokens=max_tokens,
        extra_body=extra_body,
        timeout=timeout,
        streaming=streaming,
        meta=meta,
        metered=meta is not None,
        echo_reasoning=echo_reasoning,
    )


def env_llm_status() -> dict[str, Any]:
    return {
        "configured": bool(settings.llm_api_key),
        "base_url": settings.llm_base_url,
        "model": settings.llm_model,
        "api_key_hint": mask_api_key(settings.llm_api_key) if settings.llm_api_key else "",
    }
