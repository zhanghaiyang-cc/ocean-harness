from __future__ import annotations

import hashlib
import time
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass, field

from loguru import logger

from app.core.config import settings

EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()


@dataclass
class ReqCtx:
    request_id: str
    started_at: float = field(default_factory=time.monotonic)
    method: str = ""
    raw_path: str = ""
    query: str = ""
    path: str = ""
    ip: str = ""
    user_agent: str = ""
    terminal: str = ""
    auth_method: str = ""
    is_api_key: bool = False
    device_id: str = ""
    account_user_id: str = ""
    api_key_id: str = ""
    api_key_prefix: str = ""
    signed: bool = False
    auth_error: str = ""
    stream: bool = False
    status_code: int = 0
    route: str = ""
    model_name: str = ""
    provider_key: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


_ctx_var: ContextVar[ReqCtx | None] = ContextVar("oh_request_ctx", default=None)


def current() -> ReqCtx | None:
    return _ctx_var.get()


def current_request_id() -> str:
    ctx = _ctx_var.get()
    return ctx.request_id if ctx is not None else ""


def current_device_id() -> str:
    ctx = _ctx_var.get()
    return ctx.device_id if ctx is not None else ""


def set_auth(
    *,
    auth_method: str = "",
    terminal: str = "",
    device_id: str = "",
    account_user_id: str = "",
    api_key_id: str = "",
    api_key_prefix: str = "",
    is_api_key: bool = False,
    signed: bool = False,
) -> None:
    ctx = _ctx_var.get()
    if ctx is None:
        return
    ctx.auth_method = auth_method
    if terminal:
        ctx.terminal = terminal
    ctx.device_id = device_id
    ctx.account_user_id = account_user_id
    ctx.api_key_id = api_key_id
    ctx.api_key_prefix = api_key_prefix
    ctx.is_api_key = is_api_key
    if signed:
        ctx.signed = True


def set_terminal(terminal: str) -> None:
    ctx = _ctx_var.get()
    if ctx is not None and terminal:
        ctx.terminal = terminal


def set_auth_error(code: str) -> None:
    ctx = _ctx_var.get()
    if ctx is not None and code:
        ctx.auth_error = code[:64]


def note_model(model_name: str, provider_key: str = "") -> None:
    ctx = _ctx_var.get()
    if ctx is None:
        return
    if model_name:
        ctx.model_name = model_name[:128]
    if provider_key:
        ctx.provider_key = provider_key[:64]


def note_usage(*, input_tokens: int = 0, output_tokens: int = 0, total_tokens: int = 0) -> None:
    ctx = _ctx_var.get()
    if ctx is None:
        return
    ctx.input_tokens += max(0, int(input_tokens or 0))
    ctx.output_tokens += max(0, int(output_tokens or 0))
    ctx.total_tokens += max(0, int(total_tokens or 0))


def _prefixes() -> list[str]:
    return [
        item.strip().rstrip("/")
        for item in (settings.api_request_log_prefixes or "").split(",")
        if item.strip()
    ]


def _matches(path: str, prefixes: list[str]) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


class RequestContextMiddleware:
    """Create a request context and incrementally hash the request body.

    Pure ASGI: the body is never buffered, so streaming uploads and SSE are
    unaffected; the digest is published to ``scope["state"]`` for signature
    verification once the body has been read.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path") or ""
        if not settings.api_request_log_enabled or not _matches(path, _prefixes()):
            return await self.app(scope, receive, send)

        headers = {k: v for k, v in (scope.get("headers") or [])}
        raw_path = scope.get("raw_path")
        raw_path_text = raw_path.decode("latin-1") if isinstance(raw_path, (bytes, bytearray)) else path
        query = (scope.get("query_string") or b"").decode("latin-1")
        client = scope.get("client") or ("", 0)
        ctx = ReqCtx(
            request_id=uuid.uuid4().hex,
            method=(scope.get("method") or "").upper(),
            raw_path=raw_path_text,
            query=query,
            path=path,
            ip=str(client[0] or "")[:64],
            user_agent=headers.get(b"user-agent", b"").decode("latin-1", "ignore")[:256],
        )
        state = scope.setdefault("state", {})
        state["request_ctx"] = ctx
        state["body_sha256"] = EMPTY_BODY_SHA256
        state["body_hashed"] = False

        hasher = hashlib.sha256()
        body_seen = False

        async def receive_wrapper():
            nonlocal body_seen
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                if chunk:
                    hasher.update(chunk)
                    body_seen = True
                if not message.get("more_body", False):
                    if body_seen:
                        state["body_sha256"] = hasher.hexdigest()
                    state["body_hashed"] = True
            return message

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                ctx.status_code = int(message.get("status") or 0)
                for key, value in message.get("headers") or []:
                    if key.lower() == b"content-type" and b"text/event-stream" in value.lower():
                        ctx.stream = True
                        break
            await send(message)

        token: Token = _ctx_var.set(ctx)
        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        finally:
            route = scope.get("route")
            ctx.route = (
                getattr(route, "path_format", "")
                or getattr(route, "path", "")
                or ""
            )[:200]
            _ctx_var.reset(token)
            try:
                from app.services import api_request_log

                api_request_log.enqueue(ctx)
            except Exception as exc:  # noqa: BLE001 - logging must never break requests
                logger.warning("[reqlog] enqueue failed: {}", str(exc)[:160])
