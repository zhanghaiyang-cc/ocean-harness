"""External MCP server registry: connectivity-checked rows plus tool snapshots.

A server is only persisted after ``tools/list`` succeeds, so the admin UI can
never hold an endpoint the runtime cannot speak to. The one exception is an
OAuth challenge (401 + discoverable metadata, no static Authorization header):
that row is stored as pending so the operator can authorize in a browser.
Discovered tools land as disabled rows and an operator enables the ones worth
exposing to scenarios.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ServiceError
from app.core.secret_codec import (
    SecretCodecError,
    decrypt_secret,
    encrypt_secret,
    mask_api_key,
    redact_secret_text,
)
from app.mcp import ext_tools, oauth
from app.mcp.ext_client import (
    McpExtError,
    is_oauth_challenge,
    probe_tools,
    validate_base_url,
)
from app.mcp.oauth import OAuthError
from app.models.base import new_id, utcnow
from app.models.mcp_server import McpServer, McpServerTool
from app.services.audit import current_actor, record_change

_oauth_locks: dict[str, asyncio.Lock] = {}
_ZIPKIT_MARKER = re.compile(r"\[zipkit:([a-z0-9_]+)\]")
ZIPKIT_MARKER_PREFIX = "[zipkit:"


def _state_hash(state: str) -> str:
    return hashlib.sha256((state or "").encode("utf-8")).hexdigest()


def _oauth_lock(server_id: str) -> asyncio.Lock:
    lock = _oauth_locks.get(server_id)
    if lock is None:
        lock = asyncio.Lock()
        _oauth_locks[server_id] = lock
    return lock


class McpServerService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------------ reads
    @staticmethod
    def normalize_url(url: str) -> str:
        return (url or "").strip().rstrip("/").lower()

    @classmethod
    def is_zipkit(cls, server: McpServer) -> bool:
        """Tool-package services are marked ``[zipkit:<pkg_id>]`` in description."""
        if (getattr(server, "transport", "streamable_http") or "") != "streamable_http":
            return False
        if _ZIPKIT_MARKER.search(server.description or "") is None:
            return False
        try:
            host = urlparse(server.base_url or "").hostname
        except ValueError:
            return False
        return host == "127.0.0.1"

    @classmethod
    def is_builtin(cls, server: McpServer) -> bool:
        if cls.is_zipkit(server):
            return False
        # OH Hub 拆分为多端点后，每个内置服务是 /mcp/<service>；旧聚合地址
        # /mcp 不再提供服务，但仍作为前缀判定基准保留在配置里。
        if getattr(server, "transport", "streamable_http") == "sse":
            return False
        hub_url = cls.normalize_url(get_settings().hub_mcp_url)
        if not hub_url:
            return False
        url = cls.normalize_url(server.base_url)
        return url == hub_url or url.startswith(hub_url + "/")

    async def list_servers(self, scope: str | None = None) -> list[McpServer]:
        rows = (await self.session.execute(select(McpServer).order_by(McpServer.name))).scalars().all()
        if scope == "builtin":
            return [row for row in rows if self.is_builtin(row)]
        if scope == "external":
            return [row for row in rows if not self.is_builtin(row) and not self.is_zipkit(row)]
        if scope == "zipkit":
            return [row for row in rows if self.is_zipkit(row)]
        return list(rows)

    async def get_server(self, server_id: str) -> McpServer:
        server = await self.session.get(McpServer, server_id)
        if server is None:
            raise ServiceError("外部 MCP 服务不存在", 404)
        return server

    async def list_tools(self, server_id: str) -> list[McpServerTool]:
        rows = (
            await self.session.execute(
                select(McpServerTool)
                .where(McpServerTool.server_id == server_id)
                .order_by(McpServerTool.tool_id)
            )
        ).scalars().all()
        return list(rows)

    # ----------------------------------------------------------------- writes
    async def create(
        self,
        *,
        name: str,
        base_url: str,
        description: str = "",
        display_name: str = "",
        headers: dict[str, Any] | None = None,
        transport: str = "streamable_http",
        redirect_uri: str = "",
    ) -> McpServer:
        cleaned_name = (name or "").strip()
        if not cleaned_name:
            raise ServiceError("服务名称必填", 400)
        if await self._find_by_name(cleaned_name) is not None:
            raise ServiceError("服务名称已存在", 409)
        transport = self._validate_transport(transport)
        auth_type, tools = await self._initial_probe(base_url, headers, transport)
        server = McpServer(
            id=new_id(),
            name=cleaned_name,
            display_name=(display_name or "").strip()[:80],
            tool_slug=secrets.token_hex(3),
            description=(description or "").strip(),
            base_url=validate_base_url(base_url),
            transport=transport,
            headers_cipher=self._encrypt_headers(headers),
            headers_hint=self._hint(headers),
            auth_type=auth_type,
            is_active=True,
        )
        self.session.add(server)
        await self.session.flush()
        await self._store_tools(server, tools)
        if auth_type == "oauth":
            await self._start_authorization(server, redirect_uri)
        return server

    async def update(
        self, server_id: str, changes: dict[str, Any], *, redirect_uri: str = ""
    ) -> McpServer:
        server = await self.get_server(server_id)
        cleaned_name = ""
        if changes.get("name") is not None:
            cleaned_name = str(changes["name"]).strip()
            if not cleaned_name:
                raise ServiceError("服务名称必填", 400)
            other = await self._find_by_name(cleaned_name)
            if other is not None and other.id != server.id:
                raise ServiceError("服务名称已存在", 409)

        base_url = server.base_url
        transport = server.transport or "streamable_http"
        headers_cipher = server.headers_cipher
        headers_hint = server.headers_hint
        if changes.get("base_url") is not None:
            base_url = validate_base_url(str(changes["base_url"]))
        if changes.get("transport") is not None:
            transport = self._validate_transport(str(changes["transport"]))
        if changes.get("headers") is not None:
            headers_cipher = self._encrypt_headers(changes["headers"])
            headers_hint = self._hint(changes["headers"])

        # 连接参数变了就先探活：探不通不改库，避免留下运行时调不通的服务。
        tools: list[dict[str, Any]] | None = None
        auth_type: str | None = None
        connection_changed = (
            base_url != server.base_url
            or headers_cipher != server.headers_cipher
            or transport != (server.transport or "streamable_http")
        )
        if connection_changed:
            auth_type, tools = await self._initial_probe(
                base_url, self._decode(headers_cipher), transport
            )

        if cleaned_name:
            server.name = cleaned_name
        if changes.get("display_name") is not None:
            server.display_name = str(changes["display_name"]).strip()[:80]
        if changes.get("description") is not None:
            server.description = str(changes["description"]).strip()
        if changes.get("is_active") is not None:
            server.is_active = bool(changes["is_active"])
        if connection_changed:
            # 端点/认证方式变了，旧授权（client、token、进行中的 state）全部作废。
            server.auth_type = auth_type or ""
            server.oauth_client_id = ""
            server.oauth_state_hash = ""
            server.oauth_pending_cipher = ""
            server.oauth_token_cipher = ""
        server.base_url = base_url
        server.transport = transport
        server.headers_cipher = headers_cipher
        server.headers_hint = headers_hint
        if tools is not None:
            server.last_error = ""
            await self._store_tools(server, tools)
        await self.session.flush()
        if connection_changed and auth_type == "oauth":
            await self._start_authorization(server, redirect_uri)
        return server

    async def delete(self, server_id: str) -> None:
        server = await self.get_server(server_id)
        tool_count = len(
            (
                await self.session.execute(
                    select(McpServerTool.id).where(McpServerTool.server_id == server.id)
                )
            ).scalars().all()
        )
        await record_change(
            self.session,
            actor=current_actor(),
            action="bulk_delete",
            resource_type="McpServerTool",
            resource_id=server.id,
            label=server.name,
            changes={"count": {"old": 0, "new": tool_count}},
            source="bulk",
        )
        await self.session.execute(delete(McpServerTool).where(McpServerTool.server_id == server.id))
        await self.session.delete(server)
        await self.session.flush()

    async def sync(self, server_id: str) -> McpServer:
        server = await self.get_server(server_id)
        if self.auth_status(server) == "pending":
            raise ServiceError("尚未完成授权，请先发起授权", 409)
        transport = server.transport or "streamable_http"
        try:
            headers = await self.resolve_headers(server)
            try:
                tools = await probe_tools(server.base_url, headers, transport=transport)
            except McpExtError as exc:
                if (server.auth_type or "") != "oauth" or exc.status_code != 401:
                    raise
                # OAuth 服务 401：强制刷新 token 后重试一次。
                headers = await self.resolve_headers(server, force_refresh=True)
                tools = await probe_tools(server.base_url, headers, transport=transport)
        except McpExtError as exc:
            message = f"外部 MCP 服务连接失败：{exc}"
            await self._record_error(server, message)
            raise ServiceError(message, 401 if exc.status_code == 401 else 400) from exc
        except ServiceError as exc:
            await self._record_error(server, exc.message)
            raise
        server.last_error = ""
        await self._store_tools(server, tools)
        await self.session.flush()
        return server

    async def set_tool_enabled(self, server_id: str, tool_row_id: int, enabled: bool) -> McpServerTool:
        return await self.set_tool_flags(server_id, tool_row_id, enabled=enabled)

    async def set_tool_flags(
        self,
        server_id: str,
        tool_row_id: int,
        *,
        enabled: bool | None = None,
        parallel_safe: bool | None = None,
    ) -> McpServerTool:
        tool = await self.session.get(McpServerTool, tool_row_id)
        if tool is None or tool.server_id != server_id:
            raise ServiceError("外部工具不存在", 404)
        if enabled:
            if tool.stale:
                raise ServiceError("远端已不再提供该工具，请先重新同步", 400)
            tool.enabled = True
        elif enabled is not None:
            tool.enabled = False
        if parallel_safe is not None:
            tool.parallel_safe = bool(parallel_safe)
        await self.session.flush()
        return tool

    # ---------------------------------------------------------------- helpers
    async def _find_by_name(self, name: str) -> McpServer | None:
        return (
            await self.session.execute(select(McpServer).where(McpServer.name == name))
        ).scalar_one_or_none()

    async def _record_error(self, server: McpServer, message: str) -> None:
        server.last_error = redact_secret_text(message, 500)
        await self.session.flush()
        await self.session.commit()

    @staticmethod
    def _validate_transport(transport: str) -> str:
        if transport not in {"streamable_http", "sse"}:
            raise ServiceError("传输协议只支持 streamable_http 或 sse", 400)
        return transport

    @staticmethod
    def _encrypt_headers(headers: dict[str, Any] | None) -> str:
        cleaned = {str(key): str(value) for key, value in (headers or {}).items() if str(key).strip()}
        if not cleaned:
            return ""
        return encrypt_secret(json.dumps(cleaned, ensure_ascii=False))

    @staticmethod
    def _hint(headers: dict[str, Any] | None) -> str:
        cleaned = {str(key): str(value) for key, value in (headers or {}).items() if str(key).strip()}
        if not cleaned:
            return ""
        parts = [f"{name}: {mask_api_key(value)}" for name, value in sorted(cleaned.items())]
        return "；".join(parts)[:200]

    @staticmethod
    def _decode(cipher: str) -> dict[str, str]:
        if not (cipher or "").strip():
            return {}
        try:
            value = json.loads(decrypt_secret(cipher))
        except (SecretCodecError, ValueError) as exc:
            raise ServiceError(f"请求头无法解密：{str(exc)[:120]}", 400) from exc
        return value if isinstance(value, dict) else {}

    async def _initial_probe(
        self, base_url: str, headers: dict[str, Any] | None, transport: str
    ) -> tuple[str, list[dict[str, Any]]]:
        """Probe once; an OAuth challenge turns the server into a pending-auth row.

        This is the only place where "persist only after a successful probe" is
        relaxed: no static Authorization header and a discoverable OAuth
        challenge means the operator still has to authorize in a browser.
        """
        try:
            tools = await probe_tools(base_url, headers or {}, transport=transport)
            return "", tools
        except McpExtError as exc:
            if is_oauth_challenge(exc) and not self._has_authorization_header(headers):
                return "oauth", []
            raise ServiceError(f"外部 MCP 服务连接失败：{exc}", 400) from exc

    async def _start_authorization(self, server: McpServer, redirect_uri: str) -> str:
        try:
            url = await self.begin_authorization(server.id, redirect_uri)
        except (ServiceError, OAuthError) as exc:
            message = exc.message if isinstance(exc, ServiceError) else str(exc)
            server.last_error = redact_secret_text(message, 500)
            await self.session.flush()
            return ""
        server.authorize_url = url  # 瞬态字段，仅用于本次响应
        return url

    # ------------------------------------------------------------------- oauth
    @staticmethod
    def _encode_oauth(payload: dict[str, Any]) -> str:
        return encrypt_secret(json.dumps(payload, ensure_ascii=False))

    @staticmethod
    def _decode_oauth(cipher: str) -> dict[str, Any]:
        raw = (cipher or "").strip()
        if not raw:
            return {}
        try:
            value = json.loads(decrypt_secret(raw))
        except (SecretCodecError, ValueError) as exc:
            logger.warning("[mcp_oauth] stored oauth payload undecryptable: {}", str(exc)[:120])
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _has_authorization_header(headers: dict[str, Any] | None) -> bool:
        return any(str(key).lower() == "authorization" for key in (headers or {}))

    @classmethod
    def auth_status(cls, server: McpServer) -> str:
        if (server.auth_type or "") != "oauth":
            return "static" if (server.headers_hint or "") else "none"
        pending = cls._decode_oauth(server.oauth_pending_cipher or "")
        if (
            pending
            and server.oauth_state_hash
            and time.time() - float(pending.get("issued_at") or 0)
            <= get_settings().mcp_oauth_state_ttl_seconds
        ):
            return "pending"
        token = cls._decode_oauth(server.oauth_token_cipher or "")
        if token.get("access_token"):
            return "authorized" if float(token.get("expires_at") or 0) > time.time() else "expired"
        return "none"

    @classmethod
    def oauth_token_info(cls, server: McpServer) -> dict[str, Any]:
        if (server.auth_type or "") != "oauth":
            return {}
        return cls._decode_oauth(server.oauth_token_cipher or "")

    @classmethod
    def oauth_expires_at(cls, server: McpServer) -> datetime | None:
        expires = float(cls.oauth_token_info(server).get("expires_at") or 0)
        if expires <= 0:
            return None
        return datetime.fromtimestamp(expires, tz=timezone.utc)

    async def resolve_headers(
        self, server: McpServer, *, force_refresh: bool = False
    ) -> dict[str, str]:
        headers = {
            str(key): str(value) for key, value in self._decode(server.headers_cipher or "").items()
        }
        if (server.auth_type or "") != "oauth":
            return headers
        token = await self.ensure_oauth_token(server, force=force_refresh)
        if token.get("access_token"):
            headers["Authorization"] = f"Bearer {token['access_token']}"
        return headers

    async def ensure_oauth_token(
        self, server: McpServer, *, force: bool = False
    ) -> dict[str, Any]:
        """Return a live token, refreshing shortly before expiry.

        Refreshes are serialized per server in-process; across processes the
        cipher is written back with compare-and-set, so a concurrent winner's
        token is reused instead of being overwritten.
        """
        async with _oauth_lock(server.id):
            fresh = await self.session.get(McpServer, server.id)
            if fresh is None:
                raise ServiceError("外部 MCP 服务不存在", 404)
            server = fresh
            old_cipher = server.oauth_token_cipher or ""
            token = self._decode_oauth(old_cipher)
            skew = float(get_settings().mcp_oauth_refresh_skew_seconds)
            if (
                token.get("access_token")
                and not force
                and float(token.get("expires_at") or 0) - skew > time.time()
            ):
                return token
            refresh_token = str(token.get("refresh_token") or "")
            try:
                bundle = await oauth.refresh_access_token(
                    token_endpoint=str(token.get("token_endpoint") or ""),
                    client_id=str(token.get("client_id") or server.oauth_client_id or ""),
                    refresh_token=refresh_token,
                )
            except OAuthError as exc:
                await self.session.refresh(server)
                latest = self._decode_oauth(server.oauth_token_cipher or "")
                if latest.get("access_token") and latest.get("access_token") != token.get(
                    "access_token"
                ):
                    return latest
                server.oauth_token_cipher = ""
                server.last_error = "授权已失效，请重新授权"
                await self.session.commit()
                if exc.code == "invalid_grant" or not refresh_token:
                    raise ServiceError("授权已失效，请重新授权", 401) from exc
                raise ServiceError(f"OAuth token 刷新失败：{exc}", 400) from exc

            payload = {
                "access_token": bundle.access_token,
                "refresh_token": bundle.refresh_token,
                "token_type": bundle.token_type,
                "scope": bundle.scope or str(token.get("scope") or ""),
                "expires_at": bundle.expires_at,
                "client_id": bundle.client_id,
                "token_endpoint": bundle.token_endpoint,
            }
            new_cipher = self._encode_oauth(payload)
            result = await self.session.execute(
                update(McpServer)
                .where(
                    McpServer.id == server.id,
                    McpServer.oauth_token_cipher == old_cipher,
                )
                .values(oauth_token_cipher=new_cipher, last_error="")
            )
            await self.session.commit()
            if result.rowcount == 0:
                await self.session.refresh(server)
                latest = self._decode_oauth(server.oauth_token_cipher or "")
                if latest.get("access_token"):
                    return latest
                raise ServiceError("OAuth token 刷新冲突，请重试", 409)
            server.oauth_token_cipher = new_cipher
            return payload

    async def begin_authorization(self, server_id: str, redirect_uri: str) -> str:
        server = await self.get_server(server_id)
        cleaned_redirect = (redirect_uri or "").strip()
        if not cleaned_redirect:
            raise ServiceError(
                "未配置 OAuth 回调地址（OH_MCP_OAUTH_CALLBACK_BASE_URL）", 400
            )
        transport = server.transport or "streamable_http"
        challenge = ""
        try:
            await probe_tools(
                server.base_url,
                self._decode(server.headers_cipher or ""),
                transport=transport,
            )
        except McpExtError as exc:
            if exc.status_code != 401:
                raise ServiceError(f"外部 MCP 服务连接失败：{exc}", 400) from exc
            challenge = exc.www_authenticate or ""
        try:
            discovery = await oauth.discover(server.base_url, challenge_header=challenge)
            client_id = server.oauth_client_id or await oauth.register_client(
                discovery,
                cleaned_redirect,
                client_name=get_settings().mcp_oauth_client_name,
            )
        except OAuthError as exc:
            raise ServiceError(f"OAuth 授权发起失败：{exc}", 400) from exc

        verifier, code_challenge = oauth.make_pkce()
        state = secrets.token_urlsafe(32)
        pending = {
            "code_verifier": verifier,
            "redirect_uri": cleaned_redirect,
            "issued_at": time.time(),
            "scope": discovery.scope,
            "authorization_endpoint": discovery.authorization_endpoint,
            "token_endpoint": discovery.token_endpoint,
            "resource": discovery.resource,
        }
        server.auth_type = "oauth"
        server.oauth_client_id = client_id
        server.oauth_state_hash = _state_hash(state)
        server.oauth_pending_cipher = self._encode_oauth(pending)
        await self.session.flush()
        return oauth.build_authorization_url(
            discovery,
            client_id=client_id,
            redirect_uri=cleaned_redirect,
            state=state,
            code_challenge=code_challenge,
        )

    async def complete_authorization(
        self, *, state: str, code: str, error: str = ""
    ) -> McpServer:
        state_hash = _state_hash(state) if (state or "").strip() else ""
        if not state_hash:
            raise ServiceError("授权回调缺少 state", 400)
        row = (
            await self.session.execute(
                select(McpServer).where(McpServer.oauth_state_hash == state_hash)
            )
        ).scalar_one_or_none()
        if row is None:
            raise ServiceError("授权请求已失效或已使用，请重新发起授权", 400)
        pending = self._decode_oauth(row.oauth_pending_cipher or "")
        # 先原子消费 state，重复回调/重放直接失败。
        consumed = await self.session.execute(
            update(McpServer)
            .where(McpServer.id == row.id, McpServer.oauth_state_hash == state_hash)
            .values(oauth_state_hash="", oauth_pending_cipher="")
        )
        if consumed.rowcount == 0:
            raise ServiceError("授权请求已失效或已使用，请重新发起授权", 400)
        issued_at = float(pending.get("issued_at") or 0)
        expired = time.time() - issued_at > get_settings().mcp_oauth_state_ttl_seconds
        if not pending or expired:
            await self.session.commit()
            raise ServiceError("授权请求已过期，请重新发起授权", 400)
        if error:
            await self.session.execute(
                update(McpServer)
                .where(McpServer.id == row.id)
                .values(last_error=redact_secret_text(f"授权被拒绝：{error}", 500))
            )
            await self.session.commit()
            raise ServiceError(f"授权被拒绝：{error}", 400)

        try:
            bundle = await oauth.exchange_code(
                token_endpoint=str(pending.get("token_endpoint") or ""),
                client_id=row.oauth_client_id or "",
                code=code,
                redirect_uri=str(pending.get("redirect_uri") or ""),
                code_verifier=str(pending.get("code_verifier") or ""),
            )
        except OAuthError as exc:
            await self.session.execute(
                update(McpServer)
                .where(McpServer.id == row.id)
                .values(last_error=redact_secret_text(f"换取 token 失败：{exc}", 500))
            )
            await self.session.commit()
            raise ServiceError(f"换取 token 失败：{exc}", 400) from exc

        token_payload = {
            "access_token": bundle.access_token,
            "refresh_token": bundle.refresh_token,
            "token_type": bundle.token_type,
            "scope": bundle.scope or str(pending.get("scope") or ""),
            "expires_at": bundle.expires_at,
            "client_id": bundle.client_id or row.oauth_client_id,
            "token_endpoint": bundle.token_endpoint,
            "resource": str(pending.get("resource") or ""),
        }
        await self.session.execute(
            update(McpServer)
            .where(McpServer.id == row.id)
            .values(
                auth_type="oauth",
                oauth_token_cipher=self._encode_oauth(token_payload),
                last_error="",
            )
        )
        await self.session.commit()
        await self.session.refresh(row)
        try:
            tools = await probe_tools(
                row.base_url,
                await self.resolve_headers(row),
                transport=row.transport or "streamable_http",
            )
            await self._store_tools(row, tools)
            row.last_error = ""
        except (McpExtError, ServiceError) as exc:
            # 授权本身已成功；工具探测失败只记录，不撤销 token。
            row.last_error = redact_secret_text(str(exc), 500)
        await self.session.flush()
        return row

    async def _store_tools(self, server: McpServer, tools: list[dict[str, Any]]) -> None:
        existing = {row.remote_name: row for row in await self.list_tools(server.id)}
        used_ids = {row.tool_id for row in existing.values()}
        seen: set[str] = set()
        for tool in tools:
            remote_name = str(tool.get("name") or "").strip()
            if not remote_name or remote_name in seen:
                continue
            seen.add(remote_name)
            schema = tool.get("inputSchema")
            row = existing.get(remote_name)
            if row is None:
                tool_id = ext_tools.build_tool_id(server.tool_slug, remote_name)
                # 纯中文名清洗后可能同名（如"快递查询V2"与"快递网点查询V2"），撞车时按原始名加哈希后缀。
                if tool_id in used_ids:
                    digest = hashlib.sha1(remote_name.encode("utf-8")).hexdigest()[:6]
                    tool_id = f"{tool_id}_{digest}"
                used_ids.add(tool_id)
                row = McpServerTool(
                    server_id=server.id,
                    remote_name=remote_name,
                    tool_id=tool_id,
                    enabled=False,
                )
                self.session.add(row)
            row.title = str(tool.get("title") or remote_name)[:128]
            row.description = str(tool.get("description") or "")
            row.input_schema = schema if isinstance(schema, dict) else {}
            annotations = tool.get("annotations")
            merged = dict(annotations) if isinstance(annotations, dict) else {}
            remote_meta = tool.get("_meta")
            if isinstance(remote_meta, dict):
                oh_meta = remote_meta.get("oh")
                if isinstance(oh_meta, dict):
                    merged.update(oh_meta)
            row.annotations = merged
            row.stale = False
        for remote_name, row in existing.items():
            if remote_name not in seen:
                row.stale = True
                row.enabled = False
        await self.session.flush()
        server.tool_count = len(seen)
        server.last_sync_at = utcnow()
