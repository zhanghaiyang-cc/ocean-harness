from typing import Any

from fastmcp.tools import ToolResult


def to_tool_result(envelope: dict[str, Any]) -> ToolResult:
    content = envelope.get("content") or []
    text = "\n".join(
        str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") == "text"
    )
    structured = envelope.get("structuredContent")
    payload = dict(structured) if isinstance(structured, dict) else {}
    is_error = bool(envelope.get("isError"))
    if is_error:
        payload.setdefault("usable", False)
    return ToolResult(content=text, structured_content=payload, is_error=is_error)