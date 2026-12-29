from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

_TYPE_MAP = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    409: "invalid_request_error",
    429: "rate_limit_error",
}


def is_anthropic_path(path: str) -> bool:
    return path.startswith("/v1/messages")


def protocol_for_path(path: str) -> str:
    return "anthropic" if is_anthropic_path(path) else "openai"


def error_payload(
    status_code: int, message: str, *, code: str = "", protocol: str = "openai"
) -> dict[str, Any]:
    kind = _TYPE_MAP.get(status_code, "api_error")
    if protocol == "anthropic":
        return {"type": "error", "error": {"type": kind, "message": message}}
    return {
        "error": {
            "message": message,
            "type": kind,
            "param": None,
            "code": code or kind,
        }
    }


def error_response(
    status_code: int, message: str, *, code: str = "", protocol: str = "openai"
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=error_payload(status_code, message, code=code, protocol=protocol),
    )
