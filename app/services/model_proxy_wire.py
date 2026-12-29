from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from app.core.errors import ServiceError


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (
                "text",
                "input_text",
                "output_text",
                "summary_text",
            ):
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return ""


def _parse_args(value: Any) -> dict[str, Any]:
    """Parse assistant tool-call arguments strictly.

    A malformed payload used to become ``{}``, so a truncated historical call
    looked like a deliberate no-argument call and the model replayed it. Reject
    it instead: the client must resend a well-formed history.
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise ServiceError(
                "assistant tool_call arguments are not valid JSON", 400
            ) from exc
        if parsed is None:
            return {}
        if not isinstance(parsed, dict):
            raise ServiceError(
                "assistant tool_call arguments must be a JSON object", 400
            )
        return parsed
    return {}


def reasoning_level_from_body(body: dict[str, Any]) -> str:
    """The reasoning level a client explicitly requested, or "" when it did not.

    Accepted spellings: OpenAI ``reasoning_effort``, Responses ``reasoning.effort``,
    DashScope ``enable_thinking``, Anthropic ``thinking``. Folded to
    off/low/medium/high and applied only for keys allowed to control reasoning.
    """
    effort = body.get("reasoning_effort")
    if not isinstance(effort, str):
        reasoning = body.get("reasoning")
        if isinstance(reasoning, dict):
            effort = reasoning.get("effort")
    if isinstance(effort, str):
        level = {
            "none": "off",
            "minimal": "off",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "high",
            "max": "high",
        }.get(effort.strip().lower(), "")
        if level:
            return level
    enable = body.get("enable_thinking")
    if isinstance(enable, bool):
        return "medium" if enable else "off"
    thinking = body.get("thinking")
    if isinstance(thinking, dict):
        kind = str(thinking.get("type") or "")
        if kind == "disabled":
            return "off"
        if kind in ("enabled", "adaptive"):
            try:
                budget = int(thinking.get("budget_tokens") or 0)
            except (TypeError, ValueError):
                budget = 0
            if budget >= 8192:
                return "high"
            return "medium" if budget >= 4096 else "low"
    return ""


def _lc_content(parts: list[dict[str, Any]]) -> Any:
    if len(parts) == 1 and parts[0].get("type") == "text":
        return str(parts[0].get("text") or "")
    return parts


def _openai_parts(content: Any) -> Any:
    if isinstance(content, str) or content is None:
        return content or ""
    parts: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("text", "input_text"):
            parts.append({"type": "text", "text": str(part.get("text") or "")})
        elif kind in ("image_url", "input_image"):
            raw = part.get("image_url") or part.get("image") or ""
            url = raw.get("url") if isinstance(raw, dict) else raw
            if not url and part.get("data"):
                media = part.get("media_type") or "image/png"
                url = f"data:{media};base64,{part.get('data')}"
            if url:
                parts.append({"type": "image_url", "image_url": {"url": url}})
    return _lc_content(parts) if parts else ""


def _openai_tools(tools: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in tools or []:
        fn = (item or {}).get("function") or {}
        name = str(fn.get("name") or "")
        if not name:
            continue
        result.append(
            {
                "name": name,
                "description": fn.get("description") or "",
                "parameters": fn.get("parameters")
                or {"type": "object", "properties": {}},
            }
        )
    return result


def _anthropic_tools(tools: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in tools or []:
        name = str((item or {}).get("name") or "")
        if not name:
            continue
        result.append(
            {
                "name": name,
                "description": item.get("description") or "",
                "parameters": item.get("input_schema")
                or {"type": "object", "properties": {}},
            }
        )
    return result


def lc_tool_choice(choice: Any, provider_type: str) -> Any:
    if not choice:
        return None
    anthropic = provider_type == "anthropic_compatible"
    if isinstance(choice, str):
        if anthropic:
            return {"auto": "auto", "any": "any", "required": "any", "none": "none"}.get(
                choice, None
            )
        return {"auto": "auto", "required": "required", "any": "required", "none": "none"}.get(
            choice, None
        )
    if isinstance(choice, dict):
        kind = choice.get("type")
        name = str(choice.get("name") or (choice.get("function") or {}).get("name") or "")
        if kind in ("auto",):
            return "auto"
        if kind in ("any", "required"):
            return "any" if anthropic else "required"
        if kind in ("none",):
            return "none"
        if name:
            if anthropic:
                return {"type": "tool", "name": name}
            return {"type": "function", "function": {"name": name}}
    return None


def _has_image(messages: list[BaseMessage]) -> bool:
    for message in messages:
        content = message.content
        if isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") == "image_url"
            for block in content
        ):
            return True
    return False


def parse_openai_request(body: dict[str, Any]) -> dict[str, Any]:
    model = str(body.get("model") or "").strip()
    if not model:
        raise ServiceError("model is required", 400)
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ServiceError("messages is required", 400)

    messages: list[BaseMessage] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            raise ServiceError("messages must be objects", 400)
        role = item.get("role")
        if role in ("system", "developer"):
            messages.append(SystemMessage(content=_text_of(item.get("content"))))
        elif role == "user":
            messages.append(HumanMessage(content=_openai_parts(item.get("content"))))
        elif role == "assistant":
            tool_calls: list[dict[str, Any]] = []
            for call in item.get("tool_calls") or []:
                fn = (call or {}).get("function") or {}
                name = str(fn.get("name") or "")
                if not name:
                    continue
                tool_calls.append(
                    {
                        "name": name,
                        "args": _parse_args(fn.get("arguments")),
                        "id": str(call.get("id") or ""),
                    }
                )
            messages.append(
                AIMessage(
                    content=_text_of(item.get("content")),
                    tool_calls=tool_calls,
                )
            )
        elif role == "tool":
            messages.append(
                ToolMessage(
                    content=_text_of(item.get("content")),
                    tool_call_id=str(item.get("tool_call_id") or ""),
                )
            )
        else:
            raise ServiceError(f"unsupported message role: {role}", 400)

    stream_options = body.get("stream_options") or {}
    max_tokens = body.get("max_tokens")
    if max_tokens is None:
        max_tokens = body.get("max_completion_tokens")
    return {
        "model": model,
        "messages": messages,
        "tools": _openai_tools(body.get("tools")),
        "tool_choice_raw": body.get("tool_choice"),
        "temperature": body.get("temperature"),
        "max_tokens": int(max_tokens) if max_tokens is not None else None,
        "stream": bool(body.get("stream")),
        "include_usage": bool(
            isinstance(stream_options, dict) and stream_options.get("include_usage")
        ),
        "n": int(body.get("n") or 1),
        "has_image": _has_image(messages),
        "reasoning_override": reasoning_level_from_body(body),
    }


_NAMESPACE_SEP = "__"


def _responses_tools(
    tools: Any,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """Flatten Responses tool definitions (function / namespace) for the model.

    Namespaced tools (e.g. Codex's ``message_user``) have no counterpart in
    OpenAI function calling, so their names are flattened to
    ``namespace__name``. The reverse map lets the renderer restore the
    original ``name`` + ``namespace`` on the emitted ``function_call`` item;
    Codex routes by that pair and rejects the flattened name.
    """
    result: list[dict[str, Any]] = []
    namespaces: dict[str, dict[str, str]] = {}
    seen: set[str] = set()

    def add_function(item: dict[str, Any], namespace: str = "") -> None:
        name = str(item.get("name") or "")
        if not name:
            return
        flat = f"{namespace}{_NAMESPACE_SEP}{name}" if namespace else name
        if flat in seen:
            return
        seen.add(flat)
        if namespace:
            namespaces[flat] = {"namespace": namespace, "name": name}
        result.append(
            {
                "name": flat,
                "description": item.get("description") or "",
                "parameters": item.get("parameters")
                or {"type": "object", "properties": {}},
            }
        )

    for item in tools or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "function":
            add_function(item)
        elif kind == "namespace":
            namespace = str(item.get("name") or "")
            if not namespace:
                continue
            for sub in item.get("tools") or []:
                if isinstance(sub, dict) and sub.get("type") == "function":
                    add_function(sub, namespace)
        # Built-in hosted tools (web_search, file_search, ...) have no
        # equivalent here; dropping them simply leaves the model unaware of them.
    return result, namespaces


def _responses_output_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return _text_of(value)
    if isinstance(value, dict):
        return _text_of([value])
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False)


def _responses_input_messages(
    raw_input: Any, namespaces: dict[str, dict[str, str]]
) -> list[BaseMessage]:
    if isinstance(raw_input, str):
        return [HumanMessage(content=raw_input)] if raw_input else []
    if not isinstance(raw_input, list):
        raise ServiceError("input is required", 400)

    messages: list[BaseMessage] = []
    pending_calls: list[dict[str, Any]] = []
    pending_reasoning = ""
    call_namespace: dict[str, str] = {}
    for flat, info in namespaces.items():
        call_namespace[info["name"]] = flat

    def flush_calls() -> None:
        nonlocal pending_reasoning
        if not pending_calls:
            return
        kwargs: dict[str, Any] = {}
        if pending_reasoning:
            kwargs["additional_kwargs"] = {"reasoning_content": pending_reasoning}
            pending_reasoning = ""
        messages.append(
            AIMessage(content="", tool_calls=list(pending_calls), **kwargs)
        )
        pending_calls.clear()

    for item in raw_input:
        if not isinstance(item, dict):
            raise ServiceError("input items must be objects", 400)
        kind = item.get("type")
        if kind == "message" or (kind is None and "role" in item):
            flush_calls()
            role = item.get("role")
            content = item.get("content")
            text_only = _text_of(content)
            if role in ("system", "developer"):
                messages.append(SystemMessage(content=text_only))
            elif role == "user":
                messages.append(HumanMessage(content=_openai_parts(content)))
            elif role == "assistant":
                if pending_reasoning:
                    messages.append(
                        AIMessage(
                            content=_text_of(content),
                            additional_kwargs={"reasoning_content": pending_reasoning},
                        )
                    )
                    pending_reasoning = ""
                else:
                    messages.append(AIMessage(content=_text_of(content)))
            else:
                raise ServiceError(f"unsupported message role: {role}", 400)
        elif kind == "function_call":
            name = str(item.get("name") or "")
            namespace = str(item.get("namespace") or "")
            if namespace:
                name = f"{namespace}{_NAMESPACE_SEP}{name}"
            elif name in call_namespace:
                name = call_namespace[name]
            if not name:
                continue
            pending_calls.append(
                {
                    "name": name,
                    "args": _parse_args(item.get("arguments")),
                    "id": str(item.get("call_id") or item.get("id") or ""),
                }
            )
        elif kind == "function_call_output":
            flush_calls()
            messages.append(
                ToolMessage(
                    content=_responses_output_text(item.get("output")),
                    tool_call_id=str(item.get("call_id") or ""),
                )
            )
        elif kind == "reasoning":
            flush_calls()
            summary = item.get("summary")
            text = _text_of(summary) if isinstance(summary, list) else ""
            if not text:
                text = _text_of(item.get("content"))
            if text:
                pending_reasoning += text
        elif kind in (
            "item_reference",
            "web_search_call",
            "file_search_call",
            "computer_call",
            "local_shell_call",
            "tool_search_call",
            "tool_search_output",
            "image_generation_call",
            "compaction",
            "context_compaction",
            "compaction_trigger",
            "configuration_update",
            "agent_message",
            "additional_tools",
            "other",
        ):
            # Server-side state references, hosted-tool calls and mid-turn tool
            # declarations are not messages; additional_tools is merged into
            # the request's tool list by parse_responses_request.
            continue
        elif kind == "custom_tool_call":
            name = str(item.get("name") or "")
            if not name:
                continue
            raw = item.get("input")
            pending_calls.append(
                {
                    "name": name,
                    "args": {"input": raw} if not isinstance(raw, dict) else raw,
                    "id": str(item.get("call_id") or item.get("id") or ""),
                }
            )
        elif kind == "custom_tool_call_output":
            flush_calls()
            messages.append(
                ToolMessage(
                    content=_responses_output_text(item.get("output")),
                    tool_call_id=str(item.get("call_id") or ""),
                )
            )
        else:
            raise ServiceError(f"unsupported input item type: {kind}", 400)
    flush_calls()
    return messages


def parse_responses_request(body: dict[str, Any]) -> dict[str, Any]:
    model = str(body.get("model") or "").strip()
    if not model:
        raise ServiceError("model is required", 400)
    if body.get("previous_response_id"):
        raise ServiceError("previous_response_id is not supported", 400)
    raw_input = body.get("input")
    if raw_input is None:
        raise ServiceError("input is required", 400)
    tool_sources: list[Any] = list(body.get("tools") or [])
    if isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, dict) and item.get("type") == "additional_tools":
                tool_sources.extend(item.get("tools") or [])
    tools, namespaces = _responses_tools(tool_sources)
    messages: list[BaseMessage] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append(SystemMessage(content=instructions))
    elif isinstance(instructions, list) and instructions:
        messages.append(SystemMessage(content=_text_of(instructions)))
    messages.extend(_responses_input_messages(raw_input, namespaces))
    if not messages:
        raise ServiceError("input is required", 400)

    max_tokens = body.get("max_output_tokens")
    return {
        "model": model,
        "messages": messages,
        "tools": tools,
        "tool_namespaces": namespaces,
        "tool_choice_raw": body.get("tool_choice"),
        "temperature": body.get("temperature"),
        "max_tokens": int(max_tokens) if max_tokens is not None else None,
        "stream": bool(body.get("stream")),
        "include_usage": True,
        "n": 1,
        "has_image": _has_image(messages),
        "reasoning_override": reasoning_level_from_body(body),
    }


def parse_anthropic_request(body: dict[str, Any]) -> dict[str, Any]:
    model = str(body.get("model") or "").strip()
    if not model:
        raise ServiceError("model is required", 400)
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ServiceError("messages is required", 400)

    messages: list[BaseMessage] = []
    system = body.get("system")
    if system:
        text = system if isinstance(system, str) else _text_of(system)
        if text:
            messages.append(SystemMessage(content=text))

    for item in raw_messages:
        if not isinstance(item, dict):
            raise ServiceError("messages must be objects", 400)
        role = item.get("role")
        content = item.get("content")
        if isinstance(content, str):
            messages.append(
                HumanMessage(content=content) if role == "user" else AIMessage(content=content)
            )
            continue
        text_parts: list[str] = []
        image_parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        tool_results: list[dict[str, Any]] = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                text_parts.append(str(block.get("text") or ""))
            elif kind == "image":
                source = block.get("source") or {}
                if source.get("type") == "base64":
                    media = source.get("media_type") or "image/png"
                    data = source.get("data") or ""
                    image_parts.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{media};base64,{data}"},
                        }
                    )
                elif source.get("type") == "url" and source.get("url"):
                    image_parts.append(
                        {"type": "image_url", "image_url": {"url": source.get("url")}}
                    )
            elif kind == "tool_use":
                tool_calls.append(
                    {
                        "name": str(block.get("name") or ""),
                        "args": block.get("input") or {},
                        "id": str(block.get("id") or ""),
                    }
                )
            elif kind == "tool_result":
                tool_results.append(block)

        if role == "assistant":
            parts = (
                [{"type": "text", "text": "".join(text_parts)}] if text_parts else []
            ) + image_parts
            messages.append(
                AIMessage(content=_lc_content(parts) if parts else "", tool_calls=tool_calls)
            )
        else:
            for result in tool_results:
                messages.append(
                    ToolMessage(
                        content=_text_of(result.get("content")),
                        tool_call_id=str(result.get("tool_use_id") or ""),
                    )
                )
            parts = (
                [{"type": "text", "text": "".join(text_parts)}] if text_parts else []
            ) + image_parts
            if parts:
                messages.append(HumanMessage(content=_lc_content(parts)))

    max_tokens = body.get("max_tokens")
    return {
        "model": model,
        "messages": messages,
        "tools": _anthropic_tools(body.get("tools")),
        "tool_choice_raw": body.get("tool_choice"),
        "temperature": body.get("temperature"),
        "max_tokens": int(max_tokens) if max_tokens is not None else None,
        "stream": bool(body.get("stream")),
        "include_usage": True,
        "n": 1,
        "has_image": _has_image(messages),
        "reasoning_override": reasoning_level_from_body(body),
    }
