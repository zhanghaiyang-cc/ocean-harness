"""Encrypted, admin-managed runtime settings for MCP tools.

A tool declares ``config_schema`` on its definition; this service stores the
values for that schema. Secret fields are AES-GCM encrypted at rest and are
never returned to the admin UI in plaintext.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.core.secret_codec import (
    SecretCodecError,
    decrypt_secret,
    encrypt_secret,
    mask_api_key,
)
from app.models.tool_config import McpToolConfig


def _definition(tool_id: str):
    # Imported lazily: the tool registry imports tool modules which depend on
    # this service, so a module-level import would be circular.
    from app.mcp.registry import MCP_TOOLS

    return MCP_TOOLS.get_definition(tool_id)


def _config_key(tool_id: str) -> str:
    definition = _definition(tool_id)
    if definition is None:
        raise ServiceError("工具不存在", 404)
    return (definition.config_key or definition.id).strip() or definition.id


def _properties(schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    return {str(name): value for name, value in properties.items() if isinstance(value, dict)}


def _secret_fields(schema: dict[str, Any]) -> set[str]:
    return {
        name
        for name, prop in _properties(schema).items()
        if bool(prop.get("secret"))
    }


def _required_fields(schema: dict[str, Any]) -> list[str]:
    return [str(item) for item in schema.get("required") or []]


class McpToolConfigService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_values(self, tool_id: str) -> dict[str, Any]:
        key = _config_key(tool_id)
        row = await self.session.get(McpToolConfig, key)
        if row is None and key != tool_id:
            # Backward compatibility: settings saved before a tool switched to a
            # shared config key still live under the tool id.
            row = await self.session.get(McpToolConfig, tool_id)
        if row is None or not (row.values_cipher or "").strip():
            return {}
        try:
            values = json.loads(decrypt_secret(row.values_cipher))
        except (SecretCodecError, ValueError) as exc:
            raise ServiceError(f"工具配置无法解密：{str(exc)[:120]}", 500) from exc
        return values if isinstance(values, dict) else {}

    async def configured_ids(self, tool_ids: list[str]) -> set[str]:
        if not tool_ids:
            return set()
        keys: dict[str, str] = {}
        for tool_id in tool_ids:
            try:
                keys[tool_id] = _config_key(tool_id)
            except ServiceError:
                continue
        query_ids = sorted(set(keys.values()) | set(keys))
        rows = (
            await self.session.execute(
                select(McpToolConfig).where(McpToolConfig.tool_id.in_(query_ids))
            )
        ).scalars().all()
        values_by_key: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                values = json.loads(decrypt_secret(row.values_cipher))
            except (SecretCodecError, ValueError):
                continue
            if isinstance(values, dict):
                values_by_key[row.tool_id] = values
        configured: set[str] = set()
        for tool_id, key in keys.items():
            values = values_by_key.get(key) or values_by_key.get(tool_id)
            try:
                schema = self._require_schema(tool_id)
            except ServiceError:
                continue
            if values is not None and self._is_configured(schema, values):
                configured.add(tool_id)
        return configured

    async def get_public(self, tool_id: str) -> dict[str, Any]:
        schema = self._require_schema(tool_id)
        values = await self.get_values(tool_id)
        return {
            "tool_id": tool_id,
            "configured": self._is_configured(schema, values),
            "config_schema": schema,
            "hint": self._hint(schema, values),
            "values": {
                name: value
                for name, value in values.items()
                if name not in _secret_fields(schema)
            },
        }

    async def save(self, tool_id: str, incoming: dict[str, Any] | None) -> dict[str, Any]:
        schema = self._require_schema(tool_id)
        existing = await self.get_values(tool_id)
        merged = dict(existing)
        for name, prop in _properties(schema).items():
            if name not in (incoming or {}):
                continue
            value = (incoming or {}).get(name)
            if bool(prop.get("secret")):
                # Empty secret means "keep the current value"; the UI never
                # receives the ciphertext and cannot echo it back.
                if str(value or "").strip():
                    merged[name] = str(value).strip()
                continue
            merged[name] = value

        missing = [name for name in _required_fields(schema) if not str(merged.get(name) or "").strip()]
        if missing:
            raise ServiceError(f"工具配置缺少必填项：{', '.join(missing)}", 400)

        cif = encrypt_secret(json.dumps(merged, ensure_ascii=False))
        key = _config_key(tool_id)
        row = await self.session.get(McpToolConfig, key)
        if row is None:
            row = McpToolConfig(tool_id=key, values_cipher=cif, values_hint="")
            self.session.add(row)
        else:
            row.values_cipher = cif
        row.values_hint = self._hint(schema, merged)
        await self.session.flush()
        return await self.get_public(tool_id)

    def _require_schema(self, tool_id: str) -> dict[str, Any]:
        definition = _definition(tool_id)
        if definition is None:
            raise ServiceError("工具不存在", 404)
        schema = definition.config_schema or {}
        if not isinstance(schema, dict) or not _properties(schema):
            raise ServiceError("该工具没有可配置项", 400)
        return schema

    @staticmethod
    def _is_configured(schema: dict[str, Any], values: dict[str, Any]) -> bool:
        return all(str(values.get(name) or "").strip() for name in _required_fields(schema))

    @staticmethod
    def _hint(schema: dict[str, Any], values: dict[str, Any]) -> str:
        properties = _properties(schema)
        parts: list[str] = []
        for name in sorted(_secret_fields(schema)):
            value = str(values.get(name) or "").strip()
            if value:
                label = str(properties.get(name, {}).get("title") or name)
                parts.append(f"{label}: {mask_api_key(value)}")
        return "；".join(parts)[:500]
