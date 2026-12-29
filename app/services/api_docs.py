from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute, iter_route_contexts
from starlette.routing import WebSocketRoute

from app.core.config import settings
from app.core.timeutils import utc_iso
from app.models.base import utcnow

DOC_TAGS = [
    {"name": "Health", "description": "无需 API Key 的服务健康检查"},
    {"name": "客户端版本", "description": "App / 工作站最新版本查询与固定下载地址（无需 API Key）"},
    {"name": "Agent", "description": "Agent 对话（非流式 / SSE / WebSocket）"},
    {"name": "Catalog", "description": "按 API Key 查询可用的 Agent 与场景"},
    {"name": "Session", "description": "会话与消息查询"},
    {"name": "Memory", "description": "终端用户记忆的查看与删除"},
    {"name": "Enterprise", "description": "企业客户初始化与联系人绑定"},
    {"name": "User", "description": "终端用户身份解析"},
    {"name": "定时任务", "description": "定时任务、执行结果与结果事件推送"},
    {"name": "模型转发", "description": "OpenAI Chat / Responses / Anthropic 兼容协议转发，Bearer 鉴权"},
]

HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete"})
RELAY_PREFIX = "/v1"
RELAY_SECURITY_SCHEME = {
    "type": "http",
    "scheme": "bearer",
    "bearerFormat": "API Key",
    "description": "Authorization: Bearer <API Key>；同时兼容 x-api-key 请求头",
}


def _is_under(path: str, prefix: str) -> bool:
    prefix = prefix.rstrip("/")
    return bool(prefix) and (path == prefix or path.startswith(f"{prefix}/"))


def public_route_contexts(app: FastAPI, prefix: str):
    http_contexts: list[Any] = []
    ws_contexts: list[Any] = []
    for ctx in iter_route_contexts(app.routes):
        path = getattr(ctx, "path_format", "") or ""
        if not path.startswith(prefix):
            continue
        original = getattr(ctx, "original_route", None)
        if isinstance(original, APIRoute):
            if getattr(original, "include_in_schema", True):
                http_contexts.append(ctx)
        elif isinstance(original, WebSocketRoute):
            ws_contexts.append(ctx)
    return http_contexts, ws_contexts


def _ws_meta(ctx: Any) -> dict[str, Any]:
    original = getattr(ctx, "original_route", None)
    endpoint = getattr(original, "endpoint", None)
    meta = getattr(endpoint, "__oh_ws_doc__", None)
    if isinstance(meta, dict):
        return meta
    doc = (getattr(endpoint, "__doc__", "") or "").strip()
    return {
        "operation_id": getattr(original, "name", "") or "",
        "summary": doc.splitlines()[0] if doc else "",
        "description": doc,
    }


def _http_operations(
    openapi: dict[str, Any], *, relay_prefix: str
) -> list[dict[str, Any]]:
    operations: list[dict[str, Any]] = []
    for path, methods in (openapi.get("paths") or {}).items():
        for method, operation in methods.items():
            if method.lower() not in HTTP_METHODS:
                continue
            responses = operation.get("responses") or {}
            success = responses.get("200") or responses.get(200) or {}
            content = success.get("content") or {}
            operations.append(
                {
                    "operationId": operation.get("operationId", ""),
                    "method": method.upper(),
                    "path": path,
                    "summary": operation.get("summary", ""),
                    "description": operation.get("description", ""),
                    "tags": operation.get("tags", []),
                    "authScheme": (
                        "none"
                        if not operation.get("security")
                        else "bearer"
                        if _is_under(path, relay_prefix)
                        else "apiKey"
                    ),
                    "requiresAgent": bool(operation.get("x-requires-agent", False)),
                    "requiresRole": bool(operation.get("x-requires-role", False)),
                    "streaming": "text/event-stream" in content,
                    "sseEvents": operation.get("x-sse-events", []),
                }
            )
    return operations


def _websocket_operations(ws_contexts: list[Any]) -> list[dict[str, Any]]:
    operations: list[dict[str, Any]] = []
    for ctx in ws_contexts:
        meta = _ws_meta(ctx)
        original = getattr(ctx, "original_route", None)
        path = getattr(ctx, "path_format", "") or getattr(original, "path", "")
        operation_id = meta.get("operation_id") or getattr(original, "name", "") or path
        operations.append(
            {
                "operationId": operation_id,
                "path": path,
                "summary": meta.get("summary", ""),
                "description": meta.get("description", ""),
                "requiresAgent": bool(meta.get("requires_agent", True)),
                "requiresRole": bool(meta.get("requires_role", True)),
                "handshake": meta.get("handshake", {}),
                "clientFrame": meta.get("client_frame", {}),
                "serverEvents": meta.get("server_events", []),
                "closeCodes": meta.get("close_codes", []),
            }
        )
    return operations


def build_api_docs(
    app: FastAPI, *, prefix: str, relay_prefix: str = RELAY_PREFIX
) -> dict[str, Any]:
    http_contexts, ws_contexts = public_route_contexts(app, prefix)
    relay_contexts: list[Any] = []
    if relay_prefix and relay_prefix.rstrip("/") != prefix.rstrip("/"):
        relay_contexts, _ = public_route_contexts(app, relay_prefix)
    openapi = get_openapi(
        title=f"{app.title} 对外 API",
        version=app.version,
        description=(
            "对外 API 文档，由后端实时扫描 /open/v1 与 /v1 路由生成。"
            "除 GET /open/v1/health 外，/open/v1 接口使用 X-API-Key 鉴权，"
            "/v1 转发接口使用 Authorization: Bearer 鉴权。"
        ),
        routes=http_contexts + relay_contexts,
        tags=DOC_TAGS,
        separate_input_output_schemas=False,
    )
    if settings.open_api_base_url:
        openapi["servers"] = [{"url": settings.open_api_base_url.rstrip("/")}]

    if relay_contexts:
        components = openapi.setdefault("components", {})
        components.setdefault("securitySchemes", {})["BearerAuth"] = dict(
            RELAY_SECURITY_SCHEME
        )
        for path, methods in (openapi.get("paths") or {}).items():
            if not _is_under(path, relay_prefix):
                continue
            for method, operation in methods.items():
                if method in HTTP_METHODS:
                    operation["security"] = [{"BearerAuth": []}]

    http_ops = _http_operations(openapi, relay_prefix=relay_prefix)
    ws_ops = _websocket_operations(ws_contexts)

    def summary_of(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "operationId": item["operationId"],
            "method": item["method"],
            "path": item["path"],
            "summary": item["summary"],
            "description": item["description"],
            "tags": item["tags"],
            "authScheme": item["authScheme"],
            "requiresAgent": item["requiresAgent"],
            "requiresRole": item["requiresRole"],
            "streaming": item["streaming"],
            "sseEvents": item["sseEvents"],
        }

    operations = [
        summary_of(item) for item in http_ops if item["authScheme"] != "bearer"
    ]
    operations.extend(
        {
            "operationId": item["operationId"],
            "method": "WS",
            "path": item["path"],
            "summary": item["summary"],
            "description": item["description"],
            "tags": ["Agent"],
            "authScheme": "apiKey",
            "requiresAgent": item["requiresAgent"],
            "requiresRole": item["requiresRole"],
            "streaming": True,
            "sseEvents": [],
        }
        for item in ws_ops
    )
    operations.sort(key=lambda item: ((item["tags"] or [""])[0], item["path"]))

    relay_operations = [
        summary_of(item) for item in http_ops if item["authScheme"] == "bearer"
    ]
    relay_operations.sort(key=lambda item: ((item["tags"] or [""])[0], item["path"]))

    base_url = (settings.open_api_base_url or "").rstrip("/") or prefix
    return {
        "generatedAt": utc_iso(utcnow()),
        "basePath": prefix,
        "baseUrl": base_url,
        "auth": {
            "header": "X-API-Key",
            "queryParam": "apiKey",
            "scheme": "ApiKeyAuth",
        },
        "relayPrefix": relay_prefix,
        "relayAuth": {
            "header": "Authorization",
            "scheme": "Bearer",
            "schemeName": "BearerAuth",
        },
        "openapi": openapi,
        "operations": operations,
        "relayOperations": relay_operations,
        "websockets": ws_ops,
    }