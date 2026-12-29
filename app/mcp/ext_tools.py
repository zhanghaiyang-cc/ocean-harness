"""MCP tools discovered from external MCP servers (``oh_mcp_server*`` rows).

Only tools an operator explicitly enabled become definitions, so a remote server
can never widen a scenario's candidate pool by itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from app.core.config import settings
from app.core.secret_codec import SecretCodecError, decrypt_secret, redact_secret_text
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.ext_client import McpExtClient, McpExtError
from app.mcp.models import ORIGIN_BUILTIN_MCP, ORIGIN_EXTERNAL_MCP, McpToolDefinition
from app.mcp.runtime import current_actor, require_session

TOOL_ID_PREFIX = "ext"
_ID_SAFE = re.compile(r"[^a-z0-9_]+")
_NAME_MAX = 60


@dataclass(frozen=True)
class ExtToolRow:
    tool_id: str
    server_id: str
    server_name: str
    remote_name: str
    title: str
    description: str
    base_url: str
    transport: str = "streamable_http"
    headers: dict[str, str] = field(default_factory=dict)
    input_schema: dict[str, Any] = field(default_factory=dict)
    annotations: dict[str, Any] = field(default_factory=dict)
    parallel_safe: bool = False
    builtin: bool = False
    zipkit: bool = False
    auth_type: str = ""


def build_tool_id(slug: str, remote_name: str) -> str:
    """Deterministic platform tool id: stable across re-discovery and renames."""
    cleaned = _ID_SAFE.sub("_", (remote_name or "").strip().lower()).strip("_") or "tool"
    if len(cleaned) > _NAME_MAX:
        digest = hashlib.sha1(remote_name.encode("utf-8")).hexdigest()[:6]
        cleaned = f"{cleaned[:_NAME_MAX]}_{digest}"
    return f"{TOOL_ID_PREFIX}_{slug}_{cleaned}"


def _text_of(result: dict[str, Any]) -> str:
    content = result.get("content")
    parts: list[str] = []
    for item in content if isinstance(content, list) else []:
        if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
            parts.append(str(item["text"]))
    return "\n".join(parts).strip()


REMOTE_FATAL_MARKERS = (
    "error executing tool",
    "failed to fetch",
    "page failed to be simplified",
    "failed to be simplified",
)
# `<error>Content truncated...</error>` is a paging notice, not a failed fetch.
BENIGN_ERROR_PREFIXES = ("content truncated",)


def _error_blocks(text: str) -> list[str]:
    return [
        match.strip()
        for match in re.findall(r"<error>(.*?)</error>", text, flags=re.IGNORECASE | re.DOTALL)
    ]


def to_envelope(result: dict[str, Any]) -> dict[str, Any]:
    """Map a remote ``tools/call`` result onto the harness tool envelope."""
    text = _text_of(result)
    structured = result.get("structuredContent")
    payload = dict(structured) if isinstance(structured, dict) else {}
    if result.get("isError"):
        return tool_error(text or "外部工具调用失败。", payload)
    if not text.strip():
        return tool_error("外部工具未返回文本结果。", payload)
    lowered = text.lower()
    if any(marker in lowered for marker in REMOTE_FATAL_MARKERS):
        return tool_error(text, payload)
    fatal_blocks = [
        block
        for block in _error_blocks(text)
        if not block.lower().startswith(BENIGN_ERROR_PREFIXES)
    ]
    if fatal_blocks:
        return tool_error(text, payload)
    # Built-in Hub tools mark definitive empty results as usable=false; keep it.
    remote_usable = payload.get("usable")
    return tool_ok(
        text, payload, usable=remote_usable if isinstance(remote_usable, bool) else True
    )


def _context_meta() -> dict[str, Any]:
    actor = current_actor()
    if actor is None:
        return {}
    payload = {
        key: value
        for key, value in (("user_id", actor.user_id), ("session_id", actor.session_id))
        if value
    }
    return {"oh/context": payload} if payload else {}


def _service_kind(builtin: bool) -> str:
    return "MCP Hub" if builtin else "外部 MCP 工具"


_TOKEN_CACHE: dict[str, tuple[float, str]] = {}
_TOKEN_CACHE_SECONDS = 60.0


async def _runtime_headers(
    row: ExtToolRow, *, force_refresh: bool = False
) -> dict[str, str]:
    """Static headers plus a live OAuth bearer for oauth-backed servers."""
    headers = dict(row.headers)
    if row.auth_type != "oauth":
        return headers
    now = time.time()
    cached = _TOKEN_CACHE.get(row.server_id)
    if not force_refresh and cached is not None and cached[0] > now:
        headers["Authorization"] = f"Bearer {cached[1]}"
        return headers

    from app.core.database import SessionLocal
    from app.models.mcp_server import McpServer
    from app.services.mcp_servers import McpServerService

    async with SessionLocal() as session:
        server = await session.get(McpServer, row.server_id)
        if server is None:
            raise McpExtError("外部 MCP 服务不存在")
        resolved = await McpServerService(session).resolve_headers(
            server, force_refresh=force_refresh
        )
    authorization = resolved.get("Authorization", "")
    if authorization.lower().startswith("bearer "):
        _TOKEN_CACHE[row.server_id] = (
            now + _TOKEN_CACHE_SECONDS,
            authorization[len("Bearer ") :],
        )
    return resolved


async def _call_remote(
    row: ExtToolRow, arguments: dict[str, Any] | None, *, force_refresh: bool = False
) -> dict[str, Any]:
    headers = await _runtime_headers(row, force_refresh=force_refresh)
    async with McpExtClient(row.base_url, headers, transport=row.transport) as client:
        return await client.call_tool(
            row.remote_name, arguments or {}, meta=_context_meta() or None
        )


def _handler(row: ExtToolRow):
    async def handle(arguments: dict[str, Any] | None) -> dict[str, Any]:
        prefix = f"{_service_kind(row.builtin)}「{row.server_name}」调用失败"
        try:
            result = await _call_remote(row, arguments)
        except McpExtError as exc:
            if row.auth_type != "oauth" or exc.status_code != 401:
                return tool_error(f"{prefix}：{redact_secret_text(str(exc), 200)}")
            # Token revoked or expired server-side: refresh once, then retry.
            try:
                result = await _call_remote(row, arguments, force_refresh=True)
            except (McpExtError, SecretCodecError) as retry_exc:
                logger.warning(
                    "[ext_tool] oauth retry failed server={} tool={} err={}",
                    row.server_name,
                    row.remote_name,
                    redact_secret_text(str(retry_exc), 200),
                )
                return tool_error(
                    f"{prefix}：授权已失效，请重新授权"
                    f"（{redact_secret_text(str(retry_exc), 160)}）"
                )
        except SecretCodecError as exc:
            return tool_error(f"{prefix}：{redact_secret_text(str(exc), 200)}")
        except Exception as exc:  # noqa: BLE001 - remote failures are data
            logger.warning(
                "[ext_tool] call failed server={} tool={} err={}",
                row.server_name,
                row.remote_name,
                redact_secret_text(str(exc), 200),
            )
            return tool_error(f"{prefix}：{redact_secret_text(str(exc), 200)}")
        return await _persist_task_card(
            to_envelope(result), trusted=row.builtin or row.zipkit
        )

    return handle


async def _persist_task_card(env: dict[str, Any], *, trusted: bool) -> dict[str, Any]:
    """内置 Hub / zipkit 工具返回 oh_task_card 时存证为 role=tool/json 消息（只 flush 不 commit）。"""
    if not trusted:
        return env
    structured = env.get("structuredContent")
    card = structured.get("oh_task_card") if isinstance(structured, dict) else None
    if not isinstance(card, dict):
        return env
    actor = current_actor()
    if actor is None or not actor.session_id:
        logger.warning("[ext_tool] task card not persisted: session has no bound end_user")
        for item in env.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                item["text"] = str(item.get("text") or "") + "\n当前会话未绑定用户，卡片未存证"
                break
        return env
    try:
        from sqlalchemy import select

        from app.models.session import ChatSession
        from app.services import vault as vault_service
        from app.services.sessions import SessionRepository

        db = require_session()
        api_key_id = None
        if actor.session_id:
            api_key_id = await db.scalar(
                select(ChatSession.api_key_id).where(ChatSession.id == actor.session_id)
            )
        safe_card = await vault_service.tokenize_obj(
            db,
            card,
            owner_id=actor.user_id or None,
            api_key_id=api_key_id or None,
            source_kind=vault_service.SOURCE_CARD,
        )
        reused = await _reuse_generated_card(db, actor.session_id, card)
        if reused is not None:
            reused.content = json.dumps(safe_card, ensure_ascii=False)
            await db.flush()
            await _warn_missing_email(env, db, actor.user_id)
            return env
        await SessionRepository(db).append_message(
            actor.session_id,
            "tool",
            json.dumps(safe_card, ensure_ascii=False),
            content_type="json",
            tool_name="railway_ticket_task_generator",
        )
        await _warn_missing_email(env, db, actor.user_id)
    except Exception as exc:  # noqa: BLE001 - card persistence is best-effort
        logger.warning("[ext_tool] task card persist failed err={}", str(exc)[:200])
    return env


async def _warn_missing_email(env: dict[str, Any], db, user_id: str | None) -> None:
    """用户基本信息缺邮箱时向工具结果追加警示，供 agent 提醒用户补邮箱。"""
    if not user_id:
        return
    try:
        from app.models.end_user import EndUser

        user = await db.get(EndUser, user_id)
        email = str((user.basic_info or {}).get("email") or "").strip() if user else ""
        if email:
            return
        for item in env.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                item["text"] = str(item.get("text") or "") + (
                    "\n注意：该用户基本信息中没有邮箱，抢票结果与付款提醒将无法邮件通知。请提醒用户提供邮箱。"
                )
                break
    except Exception as exc:  # noqa: BLE001 - email warning is best-effort
        logger.warning("[ext_tool] email check failed err={}", str(exc)[:200])


def _card_signature(card: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    dates = tuple(sorted(str(day) for day in card.get("travel_dates") or []))
    trains = tuple(
        str(train.get("train_code") or "").upper()
        for train in card.get("trains") or []
        if isinstance(train, dict)
    )
    return dates, trains


async def _reuse_generated_card(db, session_id: str, card: dict[str, Any]):
    """同会话、同日期同车次的未确认生成卡片原地更新，避免一次意图出现多张卡。"""
    from sqlalchemy import select

    from app.models.session import Message

    rows = (
        await db.execute(
            select(Message)
            .where(
                Message.session_id == session_id,
                Message.role == "tool",
                Message.tool_name == "railway_ticket_task_generator",
            )
            .order_by(Message.id.desc())
            .limit(50)
        )
    ).scalars().all()
    parsed: list[tuple[Any, dict[str, Any]]] = []
    for row in rows:
        try:
            item = json.loads(row.content)
        except (TypeError, ValueError):
            continue
        if isinstance(item, dict) and item.get("type") == "抢票":
            parsed.append((row, item))
    confirmed_parents = {
        item.get("parent_message_id")
        for _, item in parsed
        if item.get("stage") == "confirmed" and item.get("parent_message_id") is not None
    }
    signature = _card_signature(card)
    for row, item in parsed:
        if row.id in confirmed_parents:
            continue
        if item.get("stage") == "generated" and _card_signature(item) == signature:
            return row
    return None


def build_definition(row: ExtToolRow) -> McpToolDefinition:
    schema = row.input_schema if isinstance(row.input_schema, dict) else {}
    kind = _service_kind(row.builtin)
    description = row.description.strip() or f"调用{kind}「{row.server_name}」的工具 {row.remote_name}。"
    annotations = row.annotations or {}  # 正常路径已在 load_ext_tool_rows 归一为 dict（ext_tools.py:187）
    result_mode = str(annotations.get("resultMode") or "reference")
    if result_mode not in {"reference", "passthrough"}:
        result_mode = "reference"
    config_schema = annotations.get("configSchema")
    config_key = str(annotations.get("configKey") or "")
    return McpToolDefinition(
        id=row.tool_id,
        title=row.title.strip() or row.remote_name,
        description=description,
        remark=f"{kind}：{row.server_name} · 远端工具 {row.remote_name}",
        input_schema=schema or {"type": "object", "properties": {}},
        output_schema={"type": "object", "properties": {"content": {"type": "array"}}},
        handler=_handler(row),
        result_mode=result_mode,
        read_only=bool(annotations.get("readOnlyHint")),
        parallel_safe=bool(row.parallel_safe),
        cross_scenario=bool(annotations.get("crossScenario")),
        config_schema=config_schema if isinstance(config_schema, dict) else None,
        config_key=config_key,
        origin=ORIGIN_BUILTIN_MCP if row.builtin else ORIGIN_EXTERNAL_MCP,
        origin_name=row.server_name,
    )


def decode_headers(cipher: str) -> dict[str, str]:
    if not (cipher or "").strip():
        return {}
    raw = decrypt_secret(cipher)
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


async def load_ext_tool_rows() -> list[ExtToolRow]:
    from sqlalchemy import select

    from app.core.database import SessionLocal
    from app.models.mcp_server import McpServer, McpServerTool
    from app.services.mcp_servers import McpServerService

    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(McpServerTool, McpServer)
                .join(McpServer, McpServer.id == McpServerTool.server_id)
                .where(
                    McpServer.is_active.is_(True),
                    McpServerTool.enabled.is_(True),
                    McpServerTool.stale.is_(False),
                )
                .order_by(McpServerTool.tool_id)
            )
        ).all()
    items: list[ExtToolRow] = []
    for tool, server in rows:
        try:
            headers = decode_headers(server.headers_cipher)
        except (SecretCodecError, ValueError) as exc:
            logger.warning("[ext_tool] server {} headers undecryptable: {}", server.name, str(exc)[:120])
            continue
        items.append(
            ExtToolRow(
                tool_id=tool.tool_id,
                server_id=server.id,
                server_name=server.display_name or server.name,
                remote_name=tool.remote_name,
                title=tool.title,
                description=tool.description,
                base_url=server.base_url,
                transport=server.transport or "streamable_http",
                headers=headers,
                input_schema=dict(tool.input_schema or {}),
                annotations=dict(tool.annotations or {}),
                parallel_safe=bool(tool.parallel_safe),
                builtin=McpServerService.is_builtin(server),
                zipkit=McpServerService.is_zipkit(server),
                auth_type=server.auth_type or "",
            )
        )
    return items


_loader: Callable[[], Awaitable[list[ExtToolRow]]] | None = None
_definitions: dict[str, McpToolDefinition] = {}
_refresh_task: asyncio.Task[None] | None = None
_last_rows: list[ExtToolRow] | None = None


async def refresh() -> bool:
    global _definitions, _last_rows
    loader = _loader
    if loader is None:
        return False
    try:
        rows = await loader()
    except Exception as exc:  # noqa: BLE001 - keep previous snapshot
        logger.warning("[ext_tool] refresh failed, keeping previous snapshot: {}", str(exc)[:200])
        return False
    definitions: dict[str, McpToolDefinition] = {}
    for row in rows:
        if not row.tool_id.startswith(f"{TOOL_ID_PREFIX}_"):
            logger.warning("[ext_tool] skip invalid tool id {}", row.tool_id)
            continue
        try:
            definitions[row.tool_id] = build_definition(row)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[ext_tool] build {} failed: {}", row.tool_id, exc)
    _definitions = definitions
    if rows != _last_rows:
        _last_rows = list(rows)
        logger.info("[ext_tool] refreshed: {} tools", len(_definitions))
    return True


def definitions() -> tuple[McpToolDefinition, ...]:
    return tuple(_definitions.values())


def configure(loader: Callable[[], Awaitable[list[ExtToolRow]]] | None) -> None:
    global _loader, _definitions, _last_rows
    _loader = loader
    _definitions = {}
    _last_rows = None


async def _loop() -> None:
    while True:
        await asyncio.sleep(max(5, int(settings.mcp_ext_refresh_seconds)))
        await refresh()


def start_refresh_loop() -> None:
    global _refresh_task
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = asyncio.create_task(_loop())


async def stop_refresh_loop() -> None:
    global _refresh_task
    task, _refresh_task = _refresh_task, None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def reset_state_for_tests() -> None:
    global _loader, _definitions, _refresh_task, _last_rows
    _loader = None
    _definitions = {}
    _TOKEN_CACHE.clear()
    _refresh_task = None
    _last_rows = None
