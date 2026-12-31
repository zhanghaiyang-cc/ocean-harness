from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import llm_registry, model_prices, reasoning, request_context
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.core.llm import get_direct_chat_model
from app.core.secret_codec import SecretCodecError, decrypt_secret
from app.core.usage import (
    UsageMeta,
    begin_request_scope,
    end_request_scope,
    flush_scope_safely,
)
from app.models.api_key import ApiKey
from app.models.end_user_account import EndUserAccount
from app.models.llm import LlmProvider
from app.services.account_scope import effective_provider_keys
from app.services.model_proxy_render import (
    anthropic_stream_events,
    error_frame,
    openai_stream_frames,
    render_anthropic_message,
    render_openai_completion,
    render_responses_response,
    responses_stream_events,
    upstream_stream_error,
)
from app.services.model_proxy_wire import lc_tool_choice
from app.services.usage_alerts import evaluate_and_alert

PIPELINE = "model_proxy"


@dataclass(frozen=True)
class RelayTarget:
    provider_key: str
    display_name: str
    provider_type: str
    base_url: str
    api_key: str
    model_name: str
    fixed_temperature: float | None
    extra_body: dict[str, Any]
    input_price_micro: int
    output_price_micro: int
    max_output_tokens: int
    vision_supported: bool
    vendor: str
    reasoning_level: str = ""
    reasoning_style: str = ""
    can_control_reasoning: bool = False
    context_window_tokens: int = 0
    embedding_protocol: str = ""


def _action(protocol: str) -> str:
    if protocol == "embeddings":
        return "openai_embeddings"
    if protocol == "anthropic":
        return "anthropic_messages"
    if protocol == "responses":
        return "openai_responses"
    return "openai_chat"


_CALL_POINTS = {
    "embeddings": "relay_openai_embeddings",
    "anthropic": "relay_anthropic",
    "responses": "relay_openai_responses",
}


def relay_usage_meta(target: RelayTarget, protocol: str) -> UsageMeta:
    return UsageMeta(
        call_point=_CALL_POINTS.get(protocol, "relay_openai"),
        provider_key=target.provider_key,
        model_name=target.model_name,
        vendor=target.vendor,
        input_price_micro=target.input_price_micro,
        output_price_micro=target.output_price_micro,
    )


async def resolve_relay_provider(
    session: AsyncSession,
    provider_key: str,
    *,
    can_control_reasoning: bool = False,
    model_type: str = llm_registry.MODEL_TYPE_TASK,
) -> RelayTarget:
    row = (
        await session.execute(
            select(LlmProvider).where(LlmProvider.provider_key == provider_key)
        )
    ).scalar_one_or_none()
    if (
        row is None
        or not row.is_active
        or not row.relay_enabled
        or model_type not in llm_registry.RELAY_MODEL_TYPES
        or row.model_type != model_type
    ):
        raise ServiceError(f"model not found: {provider_key}", 404)
    try:
        api_key = decrypt_secret(row.api_key_cipher)
    except SecretCodecError as exc:
        raise ServiceError("model credentials unavailable", 500) from exc
    vendor = model_prices.vendor_for_base_url(row.base_url)
    style = reasoning.style_for(vendor, row.reasoning_param_style, row.model_name)
    level = (
        row.reasoning_default
        if row.reasoning_supported
        and row.reasoning_default in reasoning.allowed_levels(style)
        else ""
    )
    return RelayTarget(
        provider_key=row.provider_key,
        display_name=row.display_name or row.model_name or row.provider_key,
        provider_type=row.provider_type,
        base_url=row.base_url,
        api_key=api_key,
        model_name=row.model_name,
        fixed_temperature=row.fixed_temperature,
        extra_body=dict(row.extra_body or {}),
        input_price_micro=row.input_price_micro,
        output_price_micro=row.output_price_micro,
        max_output_tokens=row.max_output_tokens,
        vision_supported=row.vision_supported,
        vendor=vendor,
        reasoning_level=level,
        reasoning_style=style,
        can_control_reasoning=can_control_reasoning,
        context_window_tokens=row.context_window_tokens,
        embedding_protocol=llm_registry.normalize_embedding_protocol(row.model_type, row.embedding_protocol),
    )


def _relay_not_enabled_message(
    account: EndUserAccount | None,
) -> str:
    if account is not None and account.allowed_provider_keys is not None:
        return "relay not enabled for this account"
    return "relay not enabled for this api key"


def _model_not_allowed_message(
    provider_key: str, account: EndUserAccount | None
) -> str:
    if account is not None and account.allowed_provider_keys is not None:
        return f"model not allowed for this account: {provider_key}"
    return f"model not allowed for this api key: {provider_key}"


def assert_key_can_use(
    key: ApiKey,
    provider_key: str,
    *,
    account: EndUserAccount | None = None,
) -> None:
    allowed = effective_provider_keys(key, account)
    if not allowed:
        raise ServiceError(_relay_not_enabled_message(account), 403)
    if provider_key not in allowed:
        raise ServiceError(
            _model_not_allowed_message(provider_key, account), 403
        )


async def list_relay_models(
    session: AsyncSession,
    key: ApiKey,
    *,
    account: EndUserAccount | None = None,
) -> list[LlmProvider]:
    allowed = effective_provider_keys(key, account)
    if not allowed:
        raise ServiceError(_relay_not_enabled_message(account), 403)
    rows = (
        await session.execute(
            select(LlmProvider)
            .where(
                LlmProvider.provider_key.in_(allowed),
                LlmProvider.is_active.is_(True),
                LlmProvider.relay_enabled.is_(True),
                LlmProvider.verified.is_(True),
                LlmProvider.model_type.in_(llm_registry.RELAY_MODEL_TYPES),
            )
            .order_by(LlmProvider.provider_key.asc())
        )
    ).scalars().all()
    return list(rows)


def _resolve_max_tokens(
    target: RelayTarget, requested: Any, protocol: str
) -> int | None:
    value: int | None = None
    if requested is not None:
        try:
            value = int(requested)
        except (TypeError, ValueError) as exc:
            raise ServiceError("max_tokens must be an integer", 400) from exc
        if value <= 0:
            value = None
    if target.max_output_tokens > 0:
        value = (
            target.max_output_tokens
            if value is None
            else min(value, target.max_output_tokens)
        )
    if value is None and target.provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC:
        value = 4096
    return value


# Answer room that must survive under a shared response ceiling, and the
# smallest thinking budget worth keeping (aligned with pi-ai's defaults).
MIN_ANSWER_TOKENS = 1024
MIN_THINKING_BUDGET = 1024


def _fit_reasoning_extra_to_max_tokens(
    extra: dict[str, Any], max_tokens: int | None
) -> dict[str, Any]:
    """Shrink or disable a numeric thinking budget so it fits under max_tokens.

    Context-clamped clients (a nearly full window leaves as few as ~16 output
    tokens) can still arrive while the provider's default keeps a 4096 Qwen
    thinking budget; DashScope-style providers then reject the call with
    "max_completion_tokens must be greater than thinking_budget". When no
    sensible room is left for both thinking and an answer, run this call with
    thinking off instead of failing it.
    """
    budget = extra.get("thinking_budget")
    if max_tokens is None or max_tokens <= 0 or not isinstance(budget, int):
        return extra
    room = max_tokens - MIN_ANSWER_TOKENS
    if room >= budget:
        return extra
    if room < MIN_THINKING_BUDGET:
        return {"enable_thinking": False}
    return {**extra, "thinking_budget": room}


# Thinking tokens share the response ceiling with the answer. Clients that send
# a small default max_tokens (Qoder: 8192) let reasoning exhaust the whole
# budget, so the turn ends as finish_reason=length with no answer; lift the
# ceiling while thinking runs. A context-clamped client sends a tiny ceiling
# instead and the call must run without thinking or the provider rejects it.
MIN_REASONING_MAX_TOKENS = 32768
CONTEXT_CLAMPED_MAX_TOKENS = 2048
CONTEXT_SAFETY_MARGIN_TOKENS = 512


def _estimate_input_tokens(messages: Any) -> int:
    """Conservative upper bound: one token per Unicode character."""
    total = 0
    for message in messages or []:
        content = getattr(message, "content", message)
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            total += sum(
                len(str(block.get("text") or ""))
                if isinstance(block, dict)
                else len(str(block))
                for block in content
            )
        elif content is not None:
            total += len(str(content))
    return total


def _adjust_max_tokens_for_thinking(
    target: RelayTarget,
    extra: dict[str, Any],
    max_tokens: int | None,
    messages: Any = None,
) -> tuple[dict[str, Any], int | None]:
    if target.reasoning_style == reasoning.STYLE_NONE:
        return extra, max_tokens
    if not max_tokens or max_tokens <= 0:
        return extra, max_tokens
    if extra.get("enable_thinking") is False:
        return extra, max_tokens
    if max_tokens < CONTEXT_CLAMPED_MAX_TOKENS:
        return (
            reasoning.build_reasoning_extra(
                target.reasoning_style, reasoning.REASONING_OFF
            ),
            max_tokens,
        )
    if max_tokens >= MIN_REASONING_MAX_TOKENS:
        return extra, max_tokens
    lifted = MIN_REASONING_MAX_TOKENS
    if target.max_output_tokens > 0:
        lifted = min(lifted, target.max_output_tokens)
    if target.context_window_tokens > 0 and messages is not None:
        headroom = (
            target.context_window_tokens
            - _estimate_input_tokens(messages)
            - CONTEXT_SAFETY_MARGIN_TOKENS
        )
        if headroom < lifted:
            lifted = headroom
    if lifted <= max_tokens:
        return extra, max_tokens
    return extra, lifted


def _build_model(
    target: RelayTarget, req: dict[str, Any], protocol: str, *, streaming: bool = False
) -> Any:
    raw_temp = req.get("temperature")
    temperature = settings.llm_temperature if raw_temp is None else float(raw_temp)
    # Respect the provider's reasoning config so a "thinking off" setting actually
    # turns thinking off on the relayed model; provider extra_body still wins.
    # An explicit model-row level is authoritative; only when the row is left on
    # "default" (no level) may a client override it, and only with a key allowed
    # to control reasoning. Without a client override the vendor default runs.
    level = target.reasoning_level
    override = req.get("reasoning_override") or ""
    if override and target.can_control_reasoning and not level:
        level = override
    max_tokens = _resolve_max_tokens(target, req.get("max_tokens"), protocol)
    reasoning_extra = reasoning.build_reasoning_extra(target.reasoning_style, level)
    reasoning_extra, max_tokens = _adjust_max_tokens_for_thinking(
        target, reasoning_extra, max_tokens, req.get("messages")
    )
    reasoning_extra = _fit_reasoning_extra_to_max_tokens(reasoning_extra, max_tokens)
    extra_body = {**reasoning_extra, **target.extra_body}
    model = get_direct_chat_model(
        base_url=target.base_url,
        api_key=target.api_key,
        model=target.model_name,
        temperature=temperature,
        provider_type=target.provider_type,
        fixed_temperature=target.fixed_temperature,
        max_tokens=max_tokens,
        extra_body=extra_body or None,
        timeout=settings.llm_relay_timeout_seconds,
        streaming=streaming,
        meta=relay_usage_meta(target, protocol),
        # DashScope-style providers require the prior reasoning on assistant
        # tool-call turns; other vendors reject or ignore it, so echo only there.
        echo_reasoning=target.vendor == "dashscope",
    )
    tools = req.get("tools") or []
    if tools:
        choice = lc_tool_choice(req.get("tool_choice_raw"), target.provider_type)
        if choice is not None:
            model = model.bind_tools(tools, tool_choice=choice)
        else:
            model = model.bind_tools(tools)
    return model


@asynccontextmanager
async def relay_scope(key: ApiKey, protocol: str) -> AsyncIterator[None]:
    scope, token = begin_request_scope(
        request_id=request_context.current_request_id() or uuid.uuid4().hex,
        api_key_id=key.id,
        device_id=request_context.current_device_id(),
        pipeline=PIPELINE,
        action=_action(protocol),
    )
    started = time.monotonic()
    try:
        yield
    finally:
        end_request_scope(token)
        duration_ms = int((time.monotonic() - started) * 1000)
        await flush_scope_safely(SessionLocal(), scope, duration_ms=duration_ms)
        try:
            await evaluate_and_alert(scope)
        except Exception as exc:  # noqa: BLE001 - alerts are best effort
            logger.warning(
                "[relay] budget evaluate failed request_id={} err={}",
                scope.request_id if scope is not None else "",
                str(exc)[:160],
            )


async def invoke_completion(
    *,
    key: ApiKey,
    target: RelayTarget,
    req: dict[str, Any],
    protocol: str,
) -> dict[str, Any]:
    async with relay_scope(key, protocol):
        model = _build_model(target, req, protocol)
        result = await model.ainvoke(req["messages"])
        if protocol == "anthropic":
            return render_anthropic_message(result, target.provider_key)
        if protocol == "responses":
            return render_responses_response(
                result, target.provider_key, req.get("tool_namespaces")
            )
        return render_openai_completion(result, target.provider_key)


def stream_frames(
    *,
    key: ApiKey,
    target: RelayTarget,
    req: dict[str, Any],
    protocol: str,
) -> AsyncIterator[str]:
    async def _gen() -> AsyncIterator[str]:
        scope, token = begin_request_scope(
            request_id=request_context.current_request_id() or uuid.uuid4().hex,
            api_key_id=key.id,
            device_id=request_context.current_device_id(),
            pipeline=PIPELINE,
            action=_action(protocol),
        )
        started = time.monotonic()
        try:
            model = _build_model(target, req, protocol, streaming=True)
            stream = model.astream(req["messages"])
            async with aclosing(stream) as chunks:
                if protocol == "anthropic":
                    renderer = anthropic_stream_events(chunks, target.provider_key)
                elif protocol == "responses":
                    renderer = responses_stream_events(
                        chunks, target.provider_key, req.get("tool_namespaces")
                    )
                else:
                    renderer = openai_stream_frames(
                        chunks, target.provider_key, bool(req.get("include_usage"))
                    )
                async for frame in renderer:
                    yield frame
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - headers already sent; report in-band
            message, code = upstream_stream_error(exc)
            yield error_frame(protocol, message, code=code)
        finally:
            end_request_scope(token)
            duration_ms = int((time.monotonic() - started) * 1000)
            task = asyncio.create_task(
                flush_scope_safely(SessionLocal(), scope, duration_ms=duration_ms)
            )
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                pass
            try:
                await evaluate_and_alert(scope)
            except Exception as exc:  # noqa: BLE001 - alerts are best effort
                logger.warning(
                    "[relay] budget evaluate failed request_id={} err={}",
                    scope.request_id if scope is not None else "",
                    str(exc)[:160],
                )

    return _gen()
