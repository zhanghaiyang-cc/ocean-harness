from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.core import llm_registry, model_prices, reasoning
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.llm import extract_reasoning, get_direct_chat_model
from app.core.secret_codec import (
    SecretCodecError,
    decrypt_secret,
    redact_secret_text,
)
from app.core.usage import UsageAccumulator
from app.models.llm import LlmProvider
from app.schemas import LlmDebugChatRequest

MAX_MESSAGES = 50


def _content_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(value)


def _to_lc_messages(payload: LlmDebugChatRequest) -> list[Any]:
    if len(payload.messages) > MAX_MESSAGES:
        raise ServiceError(f"单次调试最多 {MAX_MESSAGES} 条消息", 400)
    messages: list[Any] = []
    for item in payload.messages:
        content = item.content.strip()
        if not content:
            continue
        role = (item.role or "user").strip().lower()
        if role == "system":
            messages.append(SystemMessage(content=content))
        elif role == "assistant":
            messages.append(AIMessage(content=content))
        else:
            messages.append(HumanMessage(content=content))
    if not messages:
        raise ServiceError("请输入调试消息", 400)
    return messages


@dataclass
class PreparedDebugChat:
    model: Any
    messages: list[Any]
    model_name: str


def prepare_debug_chat(
    row: LlmProvider, payload: LlmDebugChatRequest
) -> PreparedDebugChat:
    if row.model_type != llm_registry.MODEL_TYPE_TASK:
        raise ServiceError("仅文本模型支持对话调试", 400)
    messages = _to_lc_messages(payload)
    model_name = payload.model_name.strip() or row.model_name
    if not model_name or len(model_name) > 128:
        raise ServiceError("模型 ID 无效", 400)
    base_url = payload.base_url.strip() or row.base_url
    if not base_url.startswith(("http://", "https://")) or len(base_url) > 512:
        raise ServiceError("请求地址必须以 http(s):// 开头", 400)
    fixed_temperature = payload.temperature
    if fixed_temperature is not None:
        upper = 1 if row.provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC else 2
        if not 0 <= fixed_temperature <= upper:
            raise ServiceError(f"温度必须在 0 到 {upper} 之间", 400)
    max_tokens = payload.max_tokens
    if max_tokens is not None:
        if max_tokens < 0 or max_tokens > 10_000_000:
            raise ServiceError("最大输出 token 不合法", 400)
        if max_tokens == 0:
            max_tokens = None
    raw_level = (payload.reasoning_level or "").strip()
    level = reasoning.normalize_level(raw_level)
    if raw_level and not level:
        raise ServiceError(
            f"思考强度必须为 {'/'.join(reasoning.REASONING_LEVELS)}", 400
        )
    if payload.reasoning_param_style is None:
        style_override = row.reasoning_param_style
    else:
        style_override = payload.reasoning_param_style.strip()
        if style_override and style_override not in reasoning.REASONING_STYLES:
            raise ServiceError(
                f"思考参数格式必须为 {'/'.join(reasoning.REASONING_STYLES)}", 400
            )
    style = reasoning.style_for(
        model_prices.vendor_for_base_url(base_url), style_override, model_name
    )
    reasoning_extra = reasoning.build_reasoning_extra(style, level)
    extra_body = {**reasoning_extra, **(row.extra_body or {})}
    try:
        api_key = decrypt_secret(row.api_key_cipher)
    except SecretCodecError as exc:
        raise ServiceError(redact_secret_text(str(exc)), 400) from exc
    model = get_direct_chat_model(
        base_url=base_url,
        api_key=api_key,
        model=model_name,
        temperature=settings.llm_temperature,
        provider_type=row.provider_type,
        fixed_temperature=fixed_temperature,
        max_tokens=max_tokens,
        extra_body=extra_body or None,
        streaming=True,
    )
    return PreparedDebugChat(model=model, messages=messages, model_name=model_name)


async def stream_debug_chat(
    prepared: PreparedDebugChat,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    started = time.monotonic()
    accumulator = UsageAccumulator()
    content_parts: list[str] = []
    thinking_parts: list[str] = []
    try:
        stream = prepared.model.astream(prepared.messages)
        async with aclosing(stream) as chunks:
            async for chunk in chunks:
                accumulator.add(chunk)
                thought = extract_reasoning(chunk)
                if thought:
                    thinking_parts.append(thought)
                    yield "thinking", {"text": thought}
                text = _content_text(getattr(chunk, "content", ""))
                if text:
                    content_parts.append(text)
                    yield "delta", {"text": text}
        delta = accumulator.finish()
        yield "done", {
            "content": "".join(content_parts),
            "thinking": "".join(thinking_parts),
            "latency_ms": int((time.monotonic() - started) * 1000),
            "model": prepared.model_name,
            "input_tokens": int(delta.input_tokens),
            "output_tokens": int(delta.output_tokens),
            "reasoning_tokens": int(delta.reasoning_tokens),
            "total_tokens": int(delta.total_tokens),
            "usage_missing": bool(delta.usage_missing),
        }
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - headers already sent; report in-band
        yield "error", {"message": redact_secret_text(str(exc))[:500]}
