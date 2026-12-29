from typing import Any


def tool_ok(
    text: str,
    structured: dict[str, Any] | None = None,
    *,
    usable: bool | None = None,
) -> dict[str, Any]:
    payload = dict(structured or {})
    if usable is not None:
        payload["usable"] = usable
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": False,
    }


def tool_error(message: str, structured: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(structured or {})
    payload.setdefault("usable", False)
    return {
        "content": [{"type": "text", "text": message}],
        "structuredContent": payload,
        "isError": True,
    }
