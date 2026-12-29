from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return ""


def _reasoning_of(item: Any) -> str:
    """Provider reasoning on this message/chunk (DeepSeek/Qwen ``reasoning_content``
    or Anthropic ``thinking`` blocks); empty when the provider sent none."""
    kwargs = getattr(item, "additional_kwargs", None) or {}
    text = kwargs.get("reasoning_content")
    if isinstance(text, str) and text:
        return text
    content = getattr(item, "content", None)
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") in ("thinking", "reasoning", "reasoning_content")
            ):
                value = (
                    block.get("thinking")
                    or block.get("reasoning")
                    or block.get("text")
                    or ""
                )
                if value:
                    parts.append(str(value))
        return "".join(parts)
    return ""


def _thinking_blocks(item: Any) -> list[dict[str, Any]]:
    """Anthropic ``thinking`` content blocks carried by the message, in order."""
    blocks: list[dict[str, Any]] = []
    content = getattr(item, "content", None)
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") not in (
                "thinking",
                "reasoning",
            ):
                continue
            text = str(
                block.get("thinking") or block.get("reasoning") or block.get("text") or ""
            )
            if not text:
                continue
            out: dict[str, Any] = {"type": "thinking", "thinking": text}
            signature = block.get("signature")
            if isinstance(signature, str) and signature:
                out["signature"] = signature
            blocks.append(out)
    if not blocks:
        text = _reasoning_of(item)
        if text:
            blocks.append({"type": "thinking", "thinking": text})
    return blocks


def _openai_usage(metadata: Any) -> dict[str, int]:
    meta = metadata if isinstance(metadata, dict) else {}
    prompt = int(meta.get("input_tokens") or 0)
    completion = int(meta.get("output_tokens") or 0)
    total = int(meta.get("total_tokens") or prompt + completion)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def _tool_pieces(item: Any) -> list[dict[str, Any]]:
    """Normalize tool deltas; non-streaming fallbacks yield AIMessage (no chunks)."""
    pieces = getattr(item, "tool_call_chunks", None)
    if pieces is not None:
        return list(pieces)
    fallback: list[dict[str, Any]] = []
    for index, call in enumerate(getattr(item, "tool_calls", None) or []):
        fallback.append(
            {
                "index": index,
                "id": call.get("id"),
                "name": call.get("name"),
                "args": json.dumps(call.get("args") or {}, ensure_ascii=False),
            }
        )
    return fallback


def _anthropic_usage(metadata: Any) -> dict[str, int]:
    meta = metadata if isinstance(metadata, dict) else {}
    return {
        "input_tokens": int(meta.get("input_tokens") or 0),
        "output_tokens": int(meta.get("output_tokens") or 0),
    }


def _finish_reason_of(message: Any) -> str:
    """Normalized upstream finish reason; empty when unknown.

    OpenAI-compatible adapters report ``finish_reason``; the Anthropic adapter
    reports ``stop_reason``. Both are folded to the OpenAI vocabulary so a turn
    truncated at ``max_tokens`` is never mistaken for a complete one.
    """
    meta = getattr(message, "response_metadata", None) or {}
    raw = str(meta.get("finish_reason") or meta.get("stop_reason") or "")
    if raw == "max_tokens":
        return "length"
    if raw in ("end_turn", "stop_sequence"):
        return "stop"
    if raw == "tool_use":
        return "tool_calls"
    return raw


def render_openai_completion(message: AIMessage, model: str) -> dict[str, Any]:
    text = _text_of(message.content)
    upstream = _finish_reason_of(message)
    # A turn cut off at max_tokens carries partial tool arguments. Report the
    # truncation instead of a complete call: the agent must retry the turn, not
    # execute garbage and loop on the same command.
    truncated = upstream == "length"
    tool_calls = []
    if not truncated:
        for index, call in enumerate(message.tool_calls or []):
            tool_calls.append(
                {
                    "id": call.get("id") or f"call_{index}",
                    "type": "function",
                    "function": {
                        "name": call.get("name") or "",
                        "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False),
                    },
                }
            )
    reply: dict[str, Any] = {"role": "assistant", "content": text or None}
    reasoning = _reasoning_of(message)
    if reasoning:
        reply["reasoning_content"] = reasoning
    if tool_calls:
        reply["tool_calls"] = tool_calls
    if truncated:
        finish_reason = "length"
    elif tool_calls:
        finish_reason = "tool_calls"
    else:
        finish_reason = upstream if upstream in ("stop", "length") else "stop"
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": reply,
                "finish_reason": finish_reason,
            }
        ],
        "usage": _openai_usage(message.usage_metadata),
    }


def render_anthropic_message(message: AIMessage, model: str) -> dict[str, Any]:
    text = _text_of(message.content)
    upstream = _finish_reason_of(message)
    truncated = upstream == "length"
    blocks: list[dict[str, Any]] = list(_thinking_blocks(message))
    if text:
        blocks.append({"type": "text", "text": text})
    if not truncated:
        for index, call in enumerate(message.tool_calls or []):
            blocks.append(
                {
                    "type": "tool_use",
                    "id": call.get("id") or f"toolu_{index}",
                    "name": call.get("name") or "",
                    "input": call.get("args") or {},
                }
            )
    if truncated:
        stop_reason = "max_tokens"
    elif message.tool_calls:
        stop_reason = "tool_use"
    else:
        stop_reason = "end_turn"
    return {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": _anthropic_usage(message.usage_metadata),
    }


def _openai_frame(payload: dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _anthropic_event(name: str, payload: dict[str, Any]) -> str:
    return (
        f"event: {name}\n"
        + "data: "
        + json.dumps(payload, ensure_ascii=False)
        + "\n\n"
    )


def upstream_stream_error(exc: Exception) -> tuple[str, str]:
    body = getattr(exc, "body", None)
    if isinstance(body, str):
        # An HTTP error can carry SSE even though the SDK expects a JSON body.
        for event in body.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(
                line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")
            )
            if not data:
                continue
            try:
                payload = json.loads(data)
            except ValueError:
                continue
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                body = payload["error"]
                break
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict):
            message = error.get("message")
            code = error.get("code")
            if isinstance(message, str) and message.strip():
                return message[:300], code[:80] if isinstance(code, str) and code else "api_error"
    return str(exc)[:300], "api_error"


def error_frame(protocol: str, message: str, *, code: str = "api_error") -> str:
    # ACP forwards the message but drops the structured provider code.
    if code != "api_error":
        message = f"{message} [{code}]"
    if protocol == "anthropic":
        body = {"type": "error", "error": {"type": "api_error", "message": message}}
        return "event: error\ndata: " + json.dumps(body, ensure_ascii=False) + "\n\n"
    if protocol == "responses":
        body = {
            "type": "response.failed",
            "response": {
                "id": f"resp_{uuid.uuid4().hex}",
                "object": "response",
                "status": "failed",
                "error": {"code": code if code != "api_error" else "server_error", "message": message},
            },
        }
        return (
            "event: response.failed\ndata: "
            + json.dumps(body, ensure_ascii=False)
            + "\n\n"
        )
    body = {
        "error": {
            "message": message,
            "type": "api_error",
            "param": None,
            "code": code,
        }
    }
    return "data: " + json.dumps(body, ensure_ascii=False) + "\n\n"


async def openai_stream_frames(
    chunks: AsyncIterator[AIMessageChunk], model: str, include_usage: bool
) -> AsyncIterator[str]:
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    sent_role = False
    finish_reason = "stop"
    usage: dict[str, int] | None = None
    # Tool-call fragments are buffered until the turn is known to be complete.
    # A response truncated at max_tokens must never hand the client half a call:
    # the agent would parse-fail and replay the same command forever.
    buffered_calls: list[dict[str, Any]] = []

    def chunk(delta: dict[str, Any], reason: str | None = None) -> str:
        return _openai_frame(
            {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": reason}
                ],
            }
        )

    async for item in chunks:
        if item.usage_metadata:
            usage = _openai_usage(item.usage_metadata)
        if _finish_reason_of(item) == "length":
            finish_reason = "length"
        delta: dict[str, Any] = {}
        if not sent_role:
            delta["role"] = "assistant"
            sent_role = True
        text = _text_of(item.content)
        if text:
            delta["content"] = text
        reasoning = _reasoning_of(item)
        if reasoning:
            delta["reasoning_content"] = reasoning
        for index, piece in enumerate(_tool_pieces(item)):
            call: dict[str, Any] = {
                "index": int(piece.get("index") if piece.get("index") is not None else index),
                "type": "function",
                "function": {},
            }
            if piece.get("id"):
                call["id"] = piece.get("id")
            if piece.get("name"):
                call["function"]["name"] = piece.get("name")
            call["function"]["arguments"] = piece.get("args") or ""
            buffered_calls.append(call)
        if delta:
            yield chunk(delta)

    truncated = finish_reason == "length"
    if not truncated:
        for call in buffered_calls:
            delta = {"tool_calls": [call]}
            if not sent_role:
                delta["role"] = "assistant"
                sent_role = True
            yield chunk(delta)

    yield chunk({}, "tool_calls" if (buffered_calls and not truncated) else finish_reason)
    if include_usage and usage is not None:
        yield _openai_frame(
            {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [],
                "usage": usage,
            }
        )
    yield "data: [DONE]\n\n"


def _responses_usage(metadata: Any) -> dict[str, Any]:
    meta = metadata if isinstance(metadata, dict) else {}
    prompt = int(meta.get("input_tokens") or 0)
    completion = int(meta.get("output_tokens") or 0)
    total = int(meta.get("total_tokens") or prompt + completion)
    input_details = meta.get("input_token_details") if isinstance(meta, dict) else None
    output_details = meta.get("output_token_details") if isinstance(meta, dict) else None
    cached = 0
    if isinstance(input_details, dict):
        cached = int(input_details.get("cache_read") or 0)
    reasoning_tokens = 0
    if isinstance(output_details, dict):
        reasoning_tokens = int(output_details.get("reasoning") or 0)
    return {
        "input_tokens": prompt,
        "output_tokens": completion,
        "total_tokens": total,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens_details": {"reasoning_tokens": reasoning_tokens},
    }


def _responses_call_name(
    name: str, namespaces: dict[str, dict[str, str]] | None
) -> tuple[str, str | None]:
    info = (namespaces or {}).get(name)
    if not info:
        return name, None
    return info["name"], info.get("namespace")


def _responses_output_items(
    message: AIMessage,
    *,
    truncated: bool,
    namespaces: dict[str, dict[str, str]] | None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    reasoning = _reasoning_of(message)
    if reasoning:
        items.append(
            {
                "type": "reasoning",
                "id": f"rs_{uuid.uuid4().hex}",
                "summary": [{"type": "summary_text", "text": reasoning}],
            }
        )
    text = _text_of(message.content)
    if text:
        items.append(
            {
                "type": "message",
                "id": f"msg_{uuid.uuid4().hex}",
                "role": "assistant",
                "status": "incomplete" if truncated else "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        )
    # A turn cut off at max_tokens carries partial arguments; withhold the
    # call so the agent retries instead of executing an incomplete command.
    if not truncated:
        for index, call in enumerate(message.tool_calls or []):
            name, namespace = _responses_call_name(
                call.get("name") or "", namespaces
            )
            item: dict[str, Any] = {
                "type": "function_call",
                "id": f"fc_{uuid.uuid4().hex}",
                "call_id": call.get("id") or f"call_{index}",
                "name": name,
                "arguments": json.dumps(
                    call.get("args") or {}, ensure_ascii=False
                ),
                "status": "completed",
            }
            if namespace:
                item["namespace"] = namespace
            items.append(item)
    return items


def _responses_payload(
    *,
    response_id: str,
    created: int,
    model: str,
    items: list[dict[str, Any]],
    usage: dict[str, Any] | None,
    status: str,
    incomplete_reason: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": response_id,
        "object": "response",
        "created_at": created,
        "status": status,
        "model": model,
        "output": items,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "error": None,
        "incomplete_details": (
            {"reason": incomplete_reason} if incomplete_reason else None
        ),
        "usage": usage,
    }
    return payload


def render_responses_response(
    message: AIMessage,
    model: str,
    namespaces: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    truncated = _finish_reason_of(message) == "length"
    items = _responses_output_items(
        message, truncated=truncated, namespaces=namespaces
    )
    return _responses_payload(
        response_id=f"resp_{uuid.uuid4().hex}",
        created=int(time.time()),
        model=model,
        items=items,
        usage=_responses_usage(message.usage_metadata),
        status="incomplete" if truncated else "completed",
        incomplete_reason="max_output_tokens" if truncated else None,
    )


def _responses_event(name: str, payload: dict[str, Any], seq: int) -> str:
    body = {"type": name, "sequence_number": seq, **payload}
    return (
        f"event: {name}\n"
        + "data: "
        + json.dumps(body, ensure_ascii=False)
        + "\n\n"
    )


async def responses_stream_events(
    chunks: AsyncIterator[AIMessageChunk],
    model: str,
    namespaces: dict[str, dict[str, str]] | None = None,
) -> AsyncIterator[str]:
    response_id = f"resp_{uuid.uuid4().hex}"
    created = int(time.time())
    seq = 0
    output_index = 0
    usage: dict[str, Any] | None = None
    truncated = False
    created_response = _responses_payload(
        response_id=response_id,
        created=created,
        model=model,
        items=[],
        usage=None,
        status="in_progress",
    )

    def emit(name: str, payload: dict[str, Any]) -> str:
        nonlocal seq
        seq += 1
        return _responses_event(name, payload, seq)

    yield emit("response.created", {"response": created_response})
    yield emit("response.in_progress", {"response": created_response})

    reasoning_item_id = f"rs_{uuid.uuid4().hex}"
    reasoning_index: int | None = None
    reasoning_parts: list[str] = []
    message_item_id = f"msg_{uuid.uuid4().hex}"
    message_index: int | None = None
    message_parts: list[str] = []
    buffered_calls: list[dict[str, Any]] = []

    async for item in chunks:
        if item.usage_metadata:
            usage = _responses_usage(item.usage_metadata)
        if _finish_reason_of(item) == "length":
            truncated = True
        reasoning = _reasoning_of(item)
        if reasoning:
            if reasoning_index is None:
                reasoning_index = output_index
                output_index += 1
                yield emit(
                    "response.output_item.added",
                    {
                        "output_index": reasoning_index,
                        "item": {
                            "type": "reasoning",
                            "id": reasoning_item_id,
                            "summary": [],
                        },
                    },
                )
                yield emit(
                    "response.reasoning_summary_part.added",
                    {
                        "item_id": reasoning_item_id,
                        "output_index": reasoning_index,
                        "summary_index": 0,
                        "part": {"type": "summary_text", "text": ""},
                    },
                )
            reasoning_parts.append(reasoning)
            yield emit(
                "response.reasoning_summary_text.delta",
                {
                    "item_id": reasoning_item_id,
                    "output_index": reasoning_index,
                    "summary_index": 0,
                    "delta": reasoning,
                },
            )
        text = _text_of(item.content)
        if text:
            if message_index is None:
                message_index = output_index
                output_index += 1
                yield emit(
                    "response.output_item.added",
                    {
                        "output_index": message_index,
                        "item": {
                            "type": "message",
                            "id": message_item_id,
                            "role": "assistant",
                            "status": "in_progress",
                            "content": [],
                        },
                    },
                )
                yield emit(
                    "response.content_part.added",
                    {
                        "item_id": message_item_id,
                        "output_index": message_index,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": "", "annotations": []},
                    },
                )
            message_parts.append(text)
            yield emit(
                "response.output_text.delta",
                {
                    "item_id": message_item_id,
                    "output_index": message_index,
                    "content_index": 0,
                    "delta": text,
                },
            )
        for index, piece in enumerate(_tool_pieces(item)):
            call = {
                "index": int(
                    piece.get("index") if piece.get("index") is not None else index
                ),
                "id": piece.get("id") or f"call_{uuid.uuid4().hex}",
                "name": piece.get("name") or "",
                "args": piece.get("args") or "",
            }
            buffered_calls.append(call)

    final_items: list[dict[str, Any]] = []
    if reasoning_index is not None:
        reasoning_summary = [{"type": "summary_text", "text": "".join(reasoning_parts)}]
        done_reasoning = {
            "type": "reasoning",
            "id": reasoning_item_id,
            "summary": reasoning_summary,
        }
        yield emit(
            "response.reasoning_summary_text.done",
            {
                "item_id": reasoning_item_id,
                "output_index": reasoning_index,
                "summary_index": 0,
                "text": reasoning_summary[0]["text"],
            },
        )
        yield emit(
            "response.reasoning_summary_part.done",
            {
                "item_id": reasoning_item_id,
                "output_index": reasoning_index,
                "summary_index": 0,
                "part": reasoning_summary[0],
            },
        )
        yield emit(
            "response.output_item.done",
            {"output_index": reasoning_index, "item": done_reasoning},
        )
        final_items.append(done_reasoning)
    if message_index is not None:
        full_text = "".join(message_parts)
        part = {"type": "output_text", "text": full_text, "annotations": []}
        yield emit(
            "response.output_text.done",
            {
                "item_id": message_item_id,
                "output_index": message_index,
                "content_index": 0,
                "text": full_text,
            },
        )
        yield emit(
            "response.content_part.done",
            {
                "item_id": message_item_id,
                "output_index": message_index,
                "content_index": 0,
                "part": part,
            },
        )
        done_message = {
            "type": "message",
            "id": message_item_id,
            "role": "assistant",
            "status": "incomplete" if truncated else "completed",
            "content": [part],
        }
        yield emit(
            "response.output_item.done",
            {"output_index": message_index, "item": done_message},
        )
        final_items.append(done_message)

    if buffered_calls and not truncated:
        merged: dict[int, dict[str, Any]] = {}
        for call in buffered_calls:
            entry = merged.setdefault(
                call["index"],
                {"id": call["id"], "name": call["name"], "args": ""},
            )
            if call.get("name") and not entry["name"]:
                entry["name"] = call["name"]
            entry["args"] += call["args"]
        for index in sorted(merged):
            call = merged[index]
            item_index = output_index
            output_index += 1
            name, namespace = _responses_call_name(call["name"], namespaces)
            item_id = f"fc_{uuid.uuid4().hex}"
            started = {
                "type": "function_call",
                "id": item_id,
                "call_id": call["id"],
                "name": name,
                "arguments": "",
                "status": "in_progress",
            }
            if namespace:
                started["namespace"] = namespace
            yield emit(
                "response.output_item.added",
                {"output_index": item_index, "item": started},
            )
            yield emit(
                "response.function_call_arguments.delta",
                {
                    "item_id": item_id,
                    "output_index": item_index,
                    "delta": call["args"],
                },
            )
            yield emit(
                "response.function_call_arguments.done",
                {
                    "item_id": item_id,
                    "output_index": item_index,
                    "arguments": call["args"],
                },
            )
            done_call = {**started, "arguments": call["args"], "status": "completed"}
            yield emit(
                "response.output_item.done",
                {"output_index": item_index, "item": done_call},
            )
            final_items.append(done_call)

    status = "incomplete" if truncated else "completed"
    completed_response = _responses_payload(
        response_id=response_id,
        created=created,
        model=model,
        items=final_items,
        usage=usage,
        status=status,
        incomplete_reason="max_output_tokens" if truncated else None,
    )
    if truncated:
        yield emit("response.incomplete", {"response": completed_response})
    else:
        yield emit("response.completed", {"response": completed_response})


async def anthropic_stream_events(
    chunks: AsyncIterator[AIMessageChunk], model: str
) -> AsyncIterator[str]:
    message_id = f"msg_{uuid.uuid4().hex}"
    next_index = 0
    text_index: int | None = None
    thinking_index: int | None = None
    tool_states: dict[int, dict[str, Any]] = {}
    usage = {"input_tokens": 0, "output_tokens": 0}
    truncated = False

    yield _anthropic_event(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )

    async for item in chunks:
        if item.usage_metadata:
            usage = _anthropic_usage(item.usage_metadata)
        if _finish_reason_of(item) == "length":
            truncated = True
        for block in item.content if isinstance(item.content, list) else []:
            if not isinstance(block, dict) or block.get("type") not in (
                "thinking",
                "reasoning",
            ):
                continue
            piece = str(
                block.get("thinking") or block.get("reasoning") or block.get("text") or ""
            )
            signature = block.get("signature")
            if not piece and not signature:
                continue
            if thinking_index is None:
                thinking_index = next_index
                next_index += 1
                yield _anthropic_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": thinking_index,
                        "content_block": {"type": "thinking", "thinking": ""},
                    },
                )
            if piece:
                yield _anthropic_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": thinking_index,
                        "delta": {"type": "thinking_delta", "thinking": piece},
                    },
                )
            if isinstance(signature, str) and signature:
                yield _anthropic_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": thinking_index,
                        "delta": {"type": "signature_delta", "signature": signature},
                    },
                )
        text = _text_of(item.content)
        if text:
            if text_index is None:
                text_index = next_index
                next_index += 1
                yield _anthropic_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": text_index,
                        "content_block": {"type": "text", "text": ""},
                    },
                )
            yield _anthropic_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": text_index,
                    "delta": {"type": "text_delta", "text": text},
                },
            )
        for index, piece in enumerate(_tool_pieces(item)):
            tool_index = int(
                piece.get("index") if piece.get("index") is not None else index
            )
            state = tool_states.get(tool_index)
            if state is None:
                state = {
                    "index": next_index,
                    "id": piece.get("id") or f"toolu_{uuid.uuid4().hex}",
                    "name": piece.get("name") or "",
                }
                next_index += 1
                tool_states[tool_index] = state
                yield _anthropic_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": state["index"],
                        "content_block": {
                            "type": "tool_use",
                            "id": state["id"],
                            "name": state["name"],
                            "input": {},
                        },
                    },
                )
            elif piece.get("name") and not state["name"]:
                state["name"] = piece.get("name")
            args = piece.get("args") or ""
            if args:
                yield _anthropic_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": state["index"],
                        "delta": {"type": "input_json_delta", "partial_json": args},
                    },
                )

    for index in sorted(
        ([thinking_index] if thinking_index is not None else [])
        + ([text_index] if text_index is not None else [])
        + [state["index"] for state in tool_states.values()]
    ):
        yield _anthropic_event(
            "content_block_stop",
            {"type": "content_block_stop", "index": index},
        )

    yield _anthropic_event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": (
                    "max_tokens"
                    if truncated
                    else ("tool_use" if tool_states else "end_turn")
                ),
                "stop_sequence": None,
            },
            "usage": usage,
        },
    )
    yield _anthropic_event("message_stop", {"type": "message_stop"})
