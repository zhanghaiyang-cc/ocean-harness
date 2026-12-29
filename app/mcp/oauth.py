"""Minimal MCP OAuth 2.1 client: discovery, dynamic registration, PKCE.

Only public clients (``token_endpoint_auth_method="none"``) are supported. Every
endpoint we contact must share the MCP server's host and speak https, so a
malicious challenge header cannot redirect credentials elsewhere.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from app.core.config import settings
from app.core.secret_codec import redact_secret_text
from app.mcp.ext_client import McpExtError

DEFAULT_SCOPE = "mcp:tools"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class OAuthError(McpExtError):
    """OAuth discovery / registration / token failure."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        status_code: int | None = None,
        www_authenticate: str = "",
    ) -> None:
        super().__init__(
            message, status_code=status_code, www_authenticate=www_authenticate
        )
        self.code = code


@dataclass(frozen=True)
class OAuthDiscovery:
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    scope: str
    resource: str


@dataclass(frozen=True)
class TokenBundle:
    access_token: str
    refresh_token: str
    token_type: str
    scope: str
    expires_at: float
    client_id: str = ""
    token_endpoint: str = ""


def parse_bearer_challenge(header: str) -> dict[str, str]:
    """Parse ``Bearer error="...", resource_metadata="..."`` into lowercase keys."""
    value = (header or "").strip()
    if value.lower().startswith("bearer "):
        value = value[len("bearer ") :]
    params: dict[str, str] = {}
    for part in value.split(","):
        key, _, raw = part.strip().partition("=")
        if not key:
            continue
        text = raw.strip()
        if len(text) >= 2 and text[0] == text[-1] == '"':
            text = text[1:-1]
        params[key.strip().lower()] = text
    return params


def _is_local(host: str | None) -> bool:
    return (host or "") in _LOCAL_HOSTS


def _assert_endpoint(base_url: str, url: str, what: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if not cleaned or not parsed.netloc:
        raise OAuthError(f"{what}缺失或不是完整地址")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and _is_local(parsed.hostname)
    ):
        raise OAuthError(f"{what}必须是 https 地址")
    if parsed.hostname != urlparse(base_url).hostname:
        raise OAuthError(f"{what}与 MCP 端点不同源，已拒绝")
    return cleaned


def _client(http_transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=settings.mcp_ext_timeout_seconds,
        trust_env=settings.llm_trust_env,
        follow_redirects=False,
        transport=http_transport,
    )


def _payload(response: httpx.Response) -> dict[str, Any]:
    text = response.text
    try:
        data = response.json()
    except ValueError as exc:
        raise OAuthError(
            f"HTTP {response.status_code}：{redact_secret_text(text, 160)}",
            status_code=response.status_code,
        ) from exc
    if not isinstance(data, dict):
        raise OAuthError(f"HTTP {response.status_code}：远端响应不是 JSON 对象")
    if response.status_code >= 400:
        code = str(data.get("error") or "")
        detail = str(data.get("error_description") or "") or redact_secret_text(text, 160)
        raise OAuthError(
            f"{code or 'OAuth 请求失败'}：{detail}"[:300],
            code=code,
            status_code=response.status_code,
        )
    return data


async def _fetch_json(
    url: str,
    *,
    method: str = "GET",
    json_body: dict[str, Any] | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    try:
        async with _client(http_transport) as client:
            response = await client.request(
                method, url, json=json_body, headers={"Accept": "application/json"}
            )
    except httpx.HTTPError as exc:
        raise OAuthError(f"连接失败：{redact_secret_text(str(exc), 160)}") from exc
    return _payload(response)


async def _post_form(
    url: str,
    form: dict[str, str],
    *,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    try:
        async with _client(http_transport) as client:
            response = await client.post(
                url,
                data=form,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise OAuthError(f"连接失败：{redact_secret_text(str(exc), 160)}") from exc
    return _payload(response)


async def discover(
    base_url: str,
    *,
    challenge_header: str = "",
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> OAuthDiscovery:
    challenge = parse_bearer_challenge(challenge_header)
    metadata_url = challenge.get("resource_metadata", "")
    if not metadata_url:
        parsed = urlparse(base_url)
        metadata_url = (
            f"{parsed.scheme}://{parsed.netloc}"
            f"/.well-known/oauth-protected-resource{parsed.path}"
        )
    metadata_url = _assert_endpoint(base_url, metadata_url, "受保护资源元数据地址")
    resource_meta = await _fetch_json(metadata_url, http_transport=http_transport)

    servers = resource_meta.get("authorization_servers") or []
    if not isinstance(servers, list) or not servers:
        raise OAuthError("资源元数据未声明授权服务器")
    issuer = _assert_endpoint(base_url, str(servers[0]), "授权服务器地址")

    as_meta: dict[str, Any] = {}
    last_error: OAuthError | None = None
    for well_known in ("oauth-authorization-server", "openid-configuration"):
        try:
            as_meta = await _fetch_json(
                f"{issuer.rstrip('/')}/.well-known/{well_known}",
                http_transport=http_transport,
            )
            break
        except OAuthError as exc:
            last_error = exc
    if not as_meta:
        raise last_error or OAuthError("授权服务器元数据不可用")

    authorization_endpoint = _assert_endpoint(
        base_url, str(as_meta.get("authorization_endpoint") or ""), "授权端点"
    )
    token_endpoint = _assert_endpoint(
        base_url, str(as_meta.get("token_endpoint") or ""), "token 端点"
    )
    registration_endpoint = _assert_endpoint(
        base_url, str(as_meta.get("registration_endpoint") or ""), "动态注册端点"
    )
    methods = as_meta.get("code_challenge_methods_supported") or []
    if "S256" not in methods:
        raise OAuthError("授权服务器不支持 PKCE S256")
    grants = as_meta.get("grant_types_supported") or []
    if grants and "authorization_code" not in grants:
        raise OAuthError("授权服务器不支持授权码模式")

    scopes = resource_meta.get("scopes_supported") or as_meta.get("scopes_supported") or []
    scope = " ".join(str(item) for item in scopes if item) if isinstance(scopes, list) else ""
    return OAuthDiscovery(
        authorization_endpoint=authorization_endpoint,
        token_endpoint=token_endpoint,
        registration_endpoint=registration_endpoint,
        scope=scope or DEFAULT_SCOPE,
        resource=str(resource_meta.get("resource") or ""),
    )


async def register_client(
    discovery: OAuthDiscovery,
    redirect_uri: str,
    *,
    client_name: str,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    data = await _fetch_json(
        discovery.registration_endpoint,
        method="POST",
        json_body={
            "client_name": client_name,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        http_transport=http_transport,
    )
    client_id = str(data.get("client_id") or "")
    if not client_id:
        raise OAuthError("动态注册未返回 client_id")
    if str(data.get("client_secret") or ""):
        raise OAuthError("该授权服务器要求客户端密钥，当前仅支持公共客户端")
    return client_id


def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def build_authorization_url(
    discovery: OAuthDiscovery,
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "scope": discovery.scope,
    }
    if discovery.resource:
        params["resource"] = discovery.resource
    separator = "&" if "?" in discovery.authorization_endpoint else "?"
    return discovery.authorization_endpoint + separator + urlencode(params)


def _token_bundle(
    data: dict[str, Any],
    *,
    client_id: str,
    token_endpoint: str,
    previous_refresh: str = "",
) -> TokenBundle:
    access_token = str(data.get("access_token") or "")
    if not access_token:
        raise OAuthError("token 端点未返回 access_token")
    try:
        lifetime = float(data.get("expires_in"))
    except (TypeError, ValueError):
        lifetime = 3600.0
    if lifetime <= 0:
        lifetime = 3600.0
    return TokenBundle(
        access_token=access_token,
        refresh_token=str(data.get("refresh_token") or previous_refresh),
        token_type=str(data.get("token_type") or "Bearer"),
        scope=str(data.get("scope") or ""),
        expires_at=time.time() + lifetime,
        client_id=client_id,
        token_endpoint=token_endpoint,
    )


async def exchange_code(
    *,
    token_endpoint: str,
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> TokenBundle:
    data = await _post_form(
        token_endpoint,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": code_verifier,
        },
        http_transport=http_transport,
    )
    return _token_bundle(data, client_id=client_id, token_endpoint=token_endpoint)


async def refresh_access_token(
    *,
    token_endpoint: str,
    client_id: str,
    refresh_token: str,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> TokenBundle:
    if not refresh_token:
        raise OAuthError("缺少 refresh_token，需要重新授权", code="invalid_grant")
    data = await _post_form(
        token_endpoint,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
        http_transport=http_transport,
    )
    return _token_bundle(
        data,
        client_id=client_id,
        token_endpoint=token_endpoint,
        previous_refresh=refresh_token,
    )