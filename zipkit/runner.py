"""Self-contained package runner.

Copied verbatim into each version directory by ``zipkit.builder`` and executed
by that version's venv. It may only depend on ``fastmcp``, ``httpx``, ``yaml``
and the standard library — all three are pinned in ``settings.RUNTIME_REQUIREMENTS``
and installed into every package venv.

Usage::

    python runner.py --pkg <pkg_id> --version <version> --port <port> \
        --admin-url <url>

The runner loads ``manifest.yaml``, imports each tool's ``entry`` and exposes
them over streamable HTTP at ``/mcp/<pkg_id>``.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
import time
import traceback
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

CONFIG_TTL_SECONDS = 30.0
LOG_PREFIX = "OHLOG "


def _emit_log(payload: dict[str, Any]) -> None:
    try:
        sys.stderr.write(LOG_PREFIX + json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 - logging must never break a tool
        pass


def _tool_error(message: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": message}],
        "structuredContent": {"usable": False},
        "isError": True,
    }


def _load_manifest(version_dir: Path) -> dict[str, Any]:
    raw = yaml.safe_load((version_dir / "manifest.yaml").read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit("manifest.yaml 必须是键值映射")
    return raw


def _import_entry(entry: str) -> Callable[..., Awaitable[Any]]:
    module_path, _, func_name = entry.partition(":")
    module = importlib.import_module(module_path)
    func = getattr(module, func_name, None)
    if func is None or not callable(func):
        raise SystemExit(f"entry 指向的函数不存在：{entry}")
    if not asyncio.iscoroutinefunction(func):
        raise SystemExit(f"entry 函数必须是 async def：{entry}")
    return func


class ConfigClient:
    def __init__(self, admin_url: str, pkg_id: str, token: str) -> None:
        self.admin_url = admin_url.rstrip("/")
        self.pkg_id = pkg_id
        self.token = token
        self._cache: dict[str, Any] = {}
        self._expires_at = 0.0

    async def get(self) -> dict[str, Any]:
        now = time.monotonic()
        if now < self._expires_at:
            return self._cache
        try:
            values = await asyncio.to_thread(self._fetch)
        except Exception as exc:  # noqa: BLE001 - config failures degrade to {}
            _emit_log({"kind": "config_error", "error": str(exc)[:200]})
            return self._cache
        self._cache = values
        self._expires_at = now + CONFIG_TTL_SECONDS
        return values

    def _fetch(self) -> dict[str, Any]:
        import httpx

        url = f"{self.admin_url}/internal/packages/{self.pkg_id}/config"
        response = httpx.get(
            url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=5.0,
        )
        if response.status_code >= 400:
            return {}
        payload = response.json()
        values = payload.get("values") if isinstance(payload, dict) else None
        return values if isinstance(values, dict) else {}


def _build_app(pkg: str, manifest: dict[str, Any], version_dir: Path, admin_url: str, token: str):
    from fastmcp import FastMCP
    from fastmcp.tools import ToolResult
    from fastmcp.tools.base import Tool
    from pydantic import Field

    timeout_ms = int(manifest.get("timeout_ms") or 15000)
    config_client = ConfigClient(admin_url, pkg, token) if manifest.get("config_schema") else None
    config_meta = {
        "configKey": f"zipkit_{pkg}",
        **({"configSchema": manifest["config_schema"]} if manifest.get("config_schema") else {}),
    }

    class PackageTool(Tool):
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] = Field(exclude=True)
        tool_name: str = Field(exclude=True)

        async def run(self, arguments: dict[str, Any]) -> ToolResult:
            started = time.monotonic()
            status = "ok"
            error = ""
            try:
                result = await self.handler(arguments or {})
            except Exception as exc:  # noqa: BLE001 - errors become envelopes
                status = "error"
                error = str(exc)[:500]
                _emit_log(
                    {
                        "kind": "tool",
                        "tool": self.tool_name,
                        "status": status,
                        "duration_ms": int((time.monotonic() - started) * 1000),
                        "error": error,
                        "trace": traceback.format_exc()[-800:],
                    }
                )
                return ToolResult(
                    content=f"工具执行异常：{error}",
                    structured_content={"usable": False},
                    is_error=True,
                )
            _emit_log(
                {
                    "kind": "tool",
                    "tool": self.tool_name,
                    "status": status,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "error": "",
                }
            )
            if isinstance(result, dict):
                is_error = bool(result.get("isError"))
                return _to_tool_result(result, is_error)
            return _to_tool_result(
                {
                    "content": [{"type": "text", "text": str(result)}],
                    "structuredContent": {},
                    "isError": False,
                },
                False,
            )

    def _to_tool_result(envelope: dict[str, Any], is_error: bool) -> ToolResult:
        content = envelope.get("content") or []
        text = "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
        structured = envelope.get("structuredContent")
        payload = dict(structured) if isinstance(structured, dict) else {}
        if is_error:
            payload.setdefault("usable", False)
        return ToolResult(content=text, structured_content=payload, is_error=is_error)

    mcp = FastMCP("zipkit-" + pkg)
    for tool in manifest.get("tools") or []:
        func = _import_entry(str(tool["entry"]))
        name = str(tool["name"])
        config_key = config_meta["configKey"]

        async def handler(
            arguments: dict[str, Any],
            _func: Callable[..., Awaitable[Any]] = func,
            _config_client=config_client,
            _name=name,
        ) -> dict[str, Any]:
            secrets = await _config_client.get() if _config_client is not None else {}
            try:
                result = await asyncio.wait_for(_func(dict(arguments or {}), secrets), timeout_ms / 1000)
            except TimeoutError:
                return _tool_error(f"工具 {_name} 执行超时（>{timeout_ms}ms）")
            if isinstance(result, dict):
                return result
            return {
                "content": [{"type": "text", "text": str(result)}],
                "structuredContent": {},
                "isError": False,
            }

        oh_meta: dict[str, Any] = {"configKey": config_key}
        if manifest.get("config_schema"):
            oh_meta["configSchema"] = manifest["config_schema"]
        oh_meta["resultMode"] = str(tool.get("result_mode") or "reference")

        mcp.add_tool(
            PackageTool(
                name=name,
                title=str(tool.get("title") or name),
                description=str(tool.get("description") or ""),
                parameters=tool.get("input_schema") or {"type": "object", "properties": {}},
                annotations={"readOnlyHint": bool(tool.get("read_only"))},
                meta={"oh": oh_meta},
                handler=handler,
                tool_name=name,
            )
        )
    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ocean Harness zipkit package runner")
    parser.add_argument("--pkg", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--admin-url", default=os.environ.get("OH_ZIPKIT_ADMIN_URL", ""))
    args = parser.parse_args(argv)

    version_dir = Path(__file__).resolve().parent
    manifest = _load_manifest(version_dir)
    token = os.environ.get("OH_ZIPKIT_PKG_TOKEN", "")
    app = _build_app(args.pkg, manifest, version_dir, args.admin_url, token)

    import uvicorn

    asgi = app.http_app(path=f"/mcp/{args.pkg}")
    print(f"READY port={args.port} tools={len(manifest.get('tools') or [])}", flush=True)
    uvicorn.run(
        asgi,
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
        timeout_graceful_shutdown=30,
    )


if __name__ == "__main__":
    main()