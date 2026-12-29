"""租户插件加载器：安装/版本化加载/原子指针切换/启停/卸载/导出/启动扫描。

安装事实源 = 目录 + manifest.yaml + active.json（零新表）；
进程内 _loaded 是运行态真相，启动时全量扫描重建。
不做进程内卸载：旧版本模块常驻 sys.modules 直至进程重启。
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import types
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from app.core.config import settings
from app.core.errors import ServiceError
from app.mcp.models import (
    ORIGIN_TENANT_PLUGIN,
    McpToolDefinition,
)
from app.mcp.tools.pipeline_plugin_common import (
    PLUGIN_LOOSE_INPUT_SCHEMA,
    PLUGIN_OUTPUT_SCHEMA,
    plugin_payload,
)
from app.tenant_plugins import rules_engine, scanner
from app.tenant_plugins.sdk import Pass, PluginContext, Reject, Verdict, Warn

_INSTALL_TIMEOUT_S = 30.0


@dataclass
class InstallResult:
    plugin_id: str
    version: str
    tool_id: str
    warnings: list[str]


@dataclass
class LoadedPlugin:
    agent_id: str
    plugin_id: str
    version: str
    tool_id: str
    manifest: dict
    hook: str
    entry: Any
    fail_mode: str
    timeout_ms: int
    rules_path: Any
    enabled: bool
    module_name: str


_loaded: dict[str, LoadedPlugin] = {}


def tool_id_for(agent_id: str, plugin_id: str) -> str:
    return f"tp_{agent_id}_{plugin_id}"


def validate_path_params(agent_id: str, plugin_id: str | None = None, version: str | None = None) -> None:
    if not scanner.AGENT_ID_RE.fullmatch(agent_id or ""):
        raise ServiceError(f"agent_id 格式非法（须为小写 UUID）：{agent_id}", 400)
    if plugin_id is not None and not scanner.PLUGIN_ID_RE.fullmatch(plugin_id):
        raise ServiceError(f"plugin_id 格式非法（[a-z0-9_]{{1,24}}）：{plugin_id}", 400)
    if version is not None and not scanner.VERSION_RE.fullmatch(version):
        raise ServiceError(f"version 格式非法（x.y.z）：{version}", 400)


def _root() -> Path:
    return Path(settings.tenant_plugin_dir)


def _plugin_dir(agent_id: str, plugin_id: str) -> Path:
    return _root() / agent_id / plugin_id


def _version_dir(agent_id: str, plugin_id: str, version: str) -> Path:
    return _plugin_dir(agent_id, plugin_id) / version


def _read_active(plugin_dir: Path) -> dict | None:
    path = plugin_dir / "active.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("[tenant-plugins] active.json 损坏，按未安装处理 {}: {}", path, exc)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("active_version"), str):
        logger.warning("[tenant-plugins] active.json 结构非法，按未安装处理 {}", path)
        return None
    return data


def _write_active(plugin_dir: Path, active_version: str, enabled: bool) -> None:
    payload = json.dumps({"active_version": active_version, "enabled": bool(enabled)})
    fd, tmp_path = tempfile.mkstemp(dir=plugin_dir, prefix=".active-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, plugin_dir / "active.json")
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_manifest(version_dir: Path) -> dict:
    try:
        manifest = yaml.safe_load((version_dir / "manifest.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ServiceError(f"manifest.yaml 读取失败：{exc}", 400)
    if not isinstance(manifest, dict):
        raise ServiceError("manifest.yaml 必须是键值映射", 400)
    return manifest


class _OfflineHttp:
    async def get_json(self, url: str, *, timeout: float = 2.0, cache_ttl: float = 0.0):
        return {"blocked": False, "selfcheck": True}


def _sample_context(agent_id: str, plugin_id: str) -> PluginContext:
    return PluginContext(
        tenant=agent_id,
        plugin_id=plugin_id,
        scenario_id="selfcheck",
        session_id="selfcheck",
        user_id="",
        user_message="selfcheck",
        history_messages=[],
        deadline=time.monotonic() + 5,
        secrets={},
        cache={},
        log=lambda level, msg: None,
        http=_OfflineHttp(),
    )


async def _load_version(
    agent_id: str, plugin_id: str, version: str, version_dir: Path, manifest: dict
) -> LoadedPlugin:
    """加载 + 离线自检；失败抛异常，调用方负责清理。不触碰现役注册表。"""
    hook = manifest["hook"]
    fail_mode = manifest["fail_mode"]
    timeout_ms = int(manifest.get("timeout_ms", settings.tenant_plugin_default_timeout_ms))
    rules_path = version_dir / "rules.yaml" if (version_dir / "rules.yaml").exists() else None
    tool_id = tool_id_for(agent_id, plugin_id)
    entry_spec = manifest.get("entry")

    if not entry_spec:
        if rules_path is None:
            raise ServiceError("纯 rules 包缺少 rules.yaml", 400)
        try:
            rules_engine.evaluate(rules_path, {"final_reply": "selfcheck", "user_message": "selfcheck"})
        except ValueError as exc:
            raise ServiceError(f"rules.yaml 自检失败：{exc}", 400)
        return LoadedPlugin(
            agent_id=agent_id, plugin_id=plugin_id, version=version, tool_id=tool_id,
            manifest=manifest, hook=hook, entry=None, fail_mode=fail_mode,
            timeout_ms=timeout_ms, rules_path=rules_path, enabled=True, module_name="",
        )

    pkg_name = f"oh_plugin_{agent_id.replace('-', '')}_{plugin_id}_v{version.replace('.', '_')}"
    entry_file, entry_func = entry_spec.split(":")
    mod_name = f"{pkg_name}.{entry_file[:-3]}"
    created: list[str] = []
    try:
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [str(version_dir)]
            sys.modules[pkg_name] = pkg
            created.append(pkg_name)
        if mod_name in sys.modules:
            mod = sys.modules[mod_name]
        else:
            spec = importlib.util.spec_from_file_location(mod_name, version_dir / entry_file)
            if spec is None or spec.loader is None:
                raise ServiceError(f"无法加载入口文件：{entry_file}", 400)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            created.append(mod_name)
            spec.loader.exec_module(mod)
        entry = getattr(mod, entry_func, None)
        if entry is None or not asyncio.iscoroutinefunction(entry):
            raise ServiceError(f"入口 {entry_spec} 必须是 async 函数", 400)
        verdict = await entry(_sample_context(agent_id, plugin_id))
        if not isinstance(verdict, (Pass, Warn, Reject)):
            raise ServiceError(f"自检返回非 Verdict 类型：{type(verdict).__name__}", 400)
    except BaseException:
        for name in created:
            sys.modules.pop(name, None)
        raise
    return LoadedPlugin(
        agent_id=agent_id, plugin_id=plugin_id, version=version, tool_id=tool_id,
        manifest=manifest, hook=hook, entry=entry, fail_mode=fail_mode,
        timeout_ms=timeout_ms, rules_path=rules_path, enabled=True, module_name=pkg_name,
    )


async def _placeholder_handler(arguments: dict | None) -> dict:
    return plugin_payload(False, None, "tenant plugin handler not wired")


def _definition(loaded: LoadedPlugin) -> McpToolDefinition:
    try:
        from app.tenant_plugins.adapter import make_handler

        handler = make_handler(loaded)
    except Exception as exc:  # noqa: BLE001 - T9 接线前/适配层故障时退回占位
        logger.warning("[tenant-plugins] adapter unavailable for {}: {}", loaded.tool_id, exc)
        handler = _placeholder_handler
    manifest = loaded.manifest
    return McpToolDefinition(
        id=loaded.tool_id,
        title=manifest.get("name", loaded.plugin_id),
        description=manifest.get("description", ""),
        remark=f"租户插件包 {loaded.plugin_id}@{loaded.version}（{loaded.hook}）",
        input_schema=PLUGIN_LOOSE_INPUT_SCHEMA,
        output_schema=PLUGIN_OUTPUT_SCHEMA,
        handler=handler,
        config_schema=manifest.get("config_schema"),
        capability_type="handler",
        plugin_type=loaded.hook,
        hidden_from_search=True,
        is_pipeline_default=False,
        output_channel="universal",
        origin=ORIGIN_TENANT_PLUGIN,
        origin_name=manifest.get("name", ""),
    )


def definitions() -> tuple[McpToolDefinition, ...]:
    items: list[McpToolDefinition] = []
    try:
        for loaded in list(_loaded.values()):
            if not loaded.enabled:
                continue
            items.append(_definition(loaded))
    except Exception as exc:  # noqa: BLE001 - 不得连坐 kb/ext 动态工具
        logger.warning("[tenant-plugins] definitions 部分失败：{}", exc)
    return tuple(items)


def is_loaded(tool_id: str) -> bool:
    loaded = _loaded.get(tool_id)
    return loaded is not None and loaded.enabled


def plugin_exists(agent_id: str, plugin_id: str) -> bool:
    validate_path_params(agent_id, plugin_id)
    return _plugin_dir(agent_id, plugin_id).is_dir()


def get_loaded(tool_id: str) -> LoadedPlugin | None:
    return _loaded.get(tool_id)


def _installed_versions(plugin_dir: Path) -> list[str]:
    if not plugin_dir.is_dir():
        return []
    versions = [
        child.name
        for child in plugin_dir.iterdir()
        if child.is_dir() and scanner.VERSION_RE.fullmatch(child.name)
    ]
    return sorted(versions, key=lambda v: tuple(int(p) for p in v.split(".")), reverse=True)


def _check_hook_consistency(agent_id: str, plugin_id: str, hook: str) -> None:
    plugin_dir = _plugin_dir(agent_id, plugin_id)
    for version in _installed_versions(plugin_dir):
        try:
            existing = _read_manifest(plugin_dir / version)
        except ServiceError:
            continue
        other = existing.get("hook")
        if other and other != hook:
            raise ServiceError(
                f"hook 与已装版本不一致：已装 {version} hook={other}，新包 hook={hook}（槽位不可变）",
                409,
            )
    current = _loaded.get(tool_id_for(agent_id, plugin_id))
    if current is not None and current.hook != hook:
        raise ServiceError(
            f"hook 与现役版本不一致：现役 {current.version} hook={current.hook}，新包 hook={hook}",
            409,
        )


async def _install_impl(agent_id: str, zip_bytes: bytes) -> InstallResult:
    scan = scanner.validate_zip(zip_bytes)
    manifest = scan.manifest
    plugin_id = manifest["id"]
    version = manifest["version"]
    validate_path_params(agent_id, plugin_id, version)
    plugin_dir = _plugin_dir(agent_id, plugin_id)
    version_dir = plugin_dir / version
    if version_dir.exists():
        raise ServiceError(f"版本已存在：{plugin_id}@{version}", 409)
    _check_hook_consistency(agent_id, plugin_id, manifest["hook"])

    plugin_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=plugin_dir, prefix=".staging-"))
    try:
        for name, content in scan.files.items():
            (staging / name).write_bytes(content)
        os.rename(staging, version_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    try:
        loaded = await _load_version(agent_id, plugin_id, version, version_dir, manifest)
    except asyncio.CancelledError:
        shutil.rmtree(version_dir, ignore_errors=True)
        raise
    except ServiceError:
        shutil.rmtree(version_dir, ignore_errors=True)
        raise
    except Exception as exc:  # noqa: BLE001 - 自检抛异常即安装失败
        shutil.rmtree(version_dir, ignore_errors=True)
        raise ServiceError(f"安装自检失败：{exc}", 400)

    _write_active(plugin_dir, version, True)
    _loaded[loaded.tool_id] = loaded
    return InstallResult(
        plugin_id=plugin_id, version=version, tool_id=loaded.tool_id, warnings=scan.warnings
    )


async def install(agent_id: str, zip_bytes: bytes) -> InstallResult:
    validate_path_params(agent_id)
    try:
        return await asyncio.wait_for(_install_impl(agent_id, zip_bytes), _INSTALL_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise ServiceError("安装超时（30s 上限），已按失败清理", 400)


async def activate(agent_id: str, plugin_id: str, version: str) -> dict:
    validate_path_params(agent_id, plugin_id, version)
    plugin_dir = _plugin_dir(agent_id, plugin_id)
    version_dir = plugin_dir / version
    if not plugin_dir.is_dir() or not version_dir.is_dir():
        raise ServiceError(f"包或版本不存在：{plugin_id}@{version}", 404)
    manifest = _read_manifest(version_dir)
    errors = scanner.validate_manifest(manifest, plugin_id)
    if errors:
        raise ServiceError("；".join(errors), 400)
    try:
        loaded = await _load_version(agent_id, plugin_id, version, version_dir, manifest)
    except ServiceError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ServiceError(f"版本加载自检失败（现役不变）：{exc}", 400)
    active = _read_active(plugin_dir) or {}
    enabled = bool(active.get("enabled", True))
    loaded.enabled = enabled
    _write_active(plugin_dir, version, enabled)
    if enabled:
        _loaded[loaded.tool_id] = loaded
    else:
        _loaded.pop(loaded.tool_id, None)
    return {"ok": True, "active_version": version}


async def toggle(agent_id: str, plugin_id: str, enabled: bool) -> dict:
    validate_path_params(agent_id, plugin_id)
    plugin_dir = _plugin_dir(agent_id, plugin_id)
    active = _read_active(plugin_dir)
    if not plugin_dir.is_dir() or active is None:
        raise ServiceError(f"包不存在：{plugin_id}", 404)
    tool_id = tool_id_for(agent_id, plugin_id)
    version = active["active_version"]
    if not enabled:
        _loaded.pop(tool_id, None)
        _write_active(plugin_dir, version, False)
        return {"ok": True, "enabled": False}
    version_dir = plugin_dir / version
    if not version_dir.is_dir():
        raise ServiceError(f"active 版本目录缺失：{version}", 404)
    manifest = _read_manifest(version_dir)
    try:
        loaded = await _load_version(agent_id, plugin_id, version, version_dir, manifest)
    except Exception as exc:  # noqa: BLE001
        raise ServiceError(f"启用失败（加载自检未通过）：{exc}", 400)
    _write_active(plugin_dir, version, True)
    _loaded[tool_id] = loaded
    return {"ok": True, "enabled": True}


def uninstall(agent_id: str, plugin_id: str) -> dict:
    validate_path_params(agent_id, plugin_id)
    plugin_dir = _plugin_dir(agent_id, plugin_id)
    if not plugin_dir.is_dir():
        raise ServiceError(f"包不存在：{plugin_id}", 404)
    _loaded.pop(tool_id_for(agent_id, plugin_id), None)
    shutil.rmtree(plugin_dir)
    return {"ok": True}


def export(agent_id: str, plugin_id: str, version: str | None = None) -> bytes:
    validate_path_params(agent_id, plugin_id, version)
    plugin_dir = _plugin_dir(agent_id, plugin_id)
    if version is None:
        active = _read_active(plugin_dir)
        if active is None:
            raise ServiceError(f"包不存在：{plugin_id}", 404)
        version = active["active_version"]
    version_dir = plugin_dir / version
    if not version_dir.is_dir():
        raise ServiceError(f"版本不存在：{plugin_id}@{version}", 404)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for child in sorted(version_dir.iterdir()):
            if child.is_file():
                zf.writestr(child.name, child.read_bytes())
    return buf.getvalue()


def list_agent_plugins(agent_id: str) -> list[dict]:
    validate_path_params(agent_id)
    agent_dir = _root() / agent_id
    if not agent_dir.is_dir():
        return []
    items: list[dict] = []
    for plugin_dir in sorted(agent_dir.iterdir()):
        if not plugin_dir.is_dir() or not scanner.PLUGIN_ID_RE.fullmatch(plugin_dir.name):
            continue
        plugin_id = plugin_dir.name
        versions = _installed_versions(plugin_dir)
        if not versions:
            continue
        active = _read_active(plugin_dir) or {}
        active_version = active.get("active_version") or versions[0]
        manifest_dir = plugin_dir / active_version
        if not manifest_dir.is_dir():
            manifest_dir = plugin_dir / versions[0]
        try:
            manifest = _read_manifest(manifest_dir)
        except ServiceError:
            manifest = {}
        items.append(
            {
                "plugin_id": plugin_id,
                "name": manifest.get("name", plugin_id),
                "description": manifest.get("description", ""),
                "hook": manifest.get("hook", ""),
                "active_version": active.get("active_version", ""),
                "enabled": bool(active.get("enabled", False)),
                "fail_mode": manifest.get("fail_mode", ""),
                "timeout_ms": manifest.get("timeout_ms", settings.tenant_plugin_default_timeout_ms),
                "versions": [
                    {
                        "version": version,
                        "installed_at": time.strftime(
                            "%Y-%m-%dT%H:%M:%S", time.localtime(os.path.getmtime(plugin_dir / version))
                        ),
                    }
                    for version in versions
                ],
            }
        )
    return items


async def scan_on_startup() -> None:
    root = _root()
    if not root.is_dir():
        return
    for agent_dir in sorted(root.iterdir()):
        if not agent_dir.is_dir() or not scanner.AGENT_ID_RE.fullmatch(agent_dir.name):
            continue
        agent_id = agent_dir.name
        for plugin_dir in sorted(agent_dir.iterdir()):
            if not plugin_dir.is_dir() or not scanner.PLUGIN_ID_RE.fullmatch(plugin_dir.name):
                continue
            plugin_id = plugin_dir.name
            active = _read_active(plugin_dir)
            if active is None or not active.get("enabled", False):
                continue
            version = active["active_version"]
            version_dir = plugin_dir / version
            if not scanner.VERSION_RE.fullmatch(version) or not version_dir.is_dir():
                logger.warning("[tenant-plugins] 启动扫描跳过 {}@{}：版本目录缺失", plugin_id, version)
                continue
            try:
                manifest = _read_manifest(version_dir)
                loaded = await _load_version(agent_id, plugin_id, version, version_dir, manifest)
                _loaded[loaded.tool_id] = loaded
            except Exception as exc:  # noqa: BLE001 - 单包失败不阻塞启动
                logger.warning("[tenant-plugins] 启动加载失败 {}@{}：{}", plugin_id, version, exc)