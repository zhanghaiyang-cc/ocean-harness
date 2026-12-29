"""zipkit management-plane API (loopback only).

Endpoints:
  POST /internal/packages/install            multipart zip → {task_id}
  GET  /internal/tasks/{task_id}             安装进度
  GET  /internal/packages                    全量状态
  GET  /internal/packages/{pkg}              详情 + state
  POST /internal/packages/{pkg}/activate     {version}
  POST /internal/packages/{pkg}/toggle       {enabled}
  POST /internal/packages/{pkg}/restart
  GET  /internal/packages/{pkg}/config       runner 专用（per-pkg derived token）
  GET  /internal/packages/{pkg}/logs
  DELETE /internal/packages/{pkg}            ?purge=true
  GET  /internal/check-slug?slug=            安装期回调 harness
  GET  /healthz                              免鉴权
"""

from __future__ import annotations

import asyncio
import io
import json
import secrets
import shutil
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import Depends, FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from loguru import logger

from app.core.errors import ServiceError
from zipkit import archive, builder, runtime_api, store
from zipkit import manifest as manifest_mod
from zipkit.settings import ZipkitSettings, get_settings
from zipkit.supervisor import Supervisor, derived_token

_TASKS: dict[str, dict[str, Any]] = {}
_PKG_LOCKS: dict[str, asyncio.Lock] = {}
_drain_tasks: set[asyncio.Task[None]] = set()


def _lock(pkg_id: str) -> asyncio.Lock:
    lock = _PKG_LOCKS.get(pkg_id)
    if lock is None:
        lock = asyncio.Lock()
        _PKG_LOCKS[pkg_id] = lock
    return lock


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": message})


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[len("Bearer "):] if header.lower().startswith("bearer ") else ""


def _core_version() -> str:
    try:
        from app.core.version import CORE_VERSION

        return CORE_VERSION
    except Exception:  # noqa: BLE001
        return "1.0.0"


class Registry:
    """Shared state for the API app."""

    def __init__(self, settings: ZipkitSettings, supervisor: Supervisor) -> None:
        self.settings = settings
        self.supervisor = supervisor

    # ------------------------------------------------------------ master auth
    def require_master(self, request: Request) -> None:
        expected = self.settings.token
        provided = _bearer(request)
        if not expected or not provided or not secrets.compare_digest(provided, expected):
            raise ServiceError("unauthorized", 401)

    def require_runner(self, request: Request, pkg_id: str) -> None:
        provided = _bearer(request)
        expected = derived_token(self.settings.token, pkg_id)
        if not provided or not secrets.compare_digest(provided, expected):
            raise ServiceError("unauthorized", 401)

    # --------------------------------------------------------------- helpers
    def task(self, task_id: str) -> dict[str, Any] | None:
        return _TASKS.get(task_id)

    def set_task(self, task_id: str, **fields: Any) -> None:
        task = _TASKS.setdefault(task_id, {})
        task.update(fields)
        task["updated_at"] = time.time()

    async def check_slug(self, slug: str, pkg_id: str) -> None:
        """Fail-closed slug uniqueness check against harness."""
        url = self.settings.check_slug_url
        if not url:
            return
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    url,
                    params={"slug": slug},
                    headers={"Authorization": f"Bearer {self.settings.token}"},
                )
        except httpx.HTTPError as exc:
            raise ServiceError(f"无法校验 slug 唯一性：{exc}", 502) from exc
        if resp.status_code >= 500 or resp.status_code == 401:
            raise ServiceError("无法校验 slug 唯一性（harness 回调失败）", 502)
        if resp.status_code >= 400:
            raise ServiceError("无法校验 slug 唯一性", 502)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ServiceError("无法校验 slug 唯一性（响应非法）", 502) from exc
        if not payload.get("available", False):
            owner = payload.get("owner_pkg") or ""
            if owner and owner != pkg_id:
                raise ServiceError(f"slug 已被其他工具包占用：{owner}", 409)
            raise ServiceError("slug 已被占用", 409)


def create_api(
    settings: ZipkitSettings | None = None,
    supervisor: Supervisor | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    supervisor = supervisor or Supervisor(settings)
    registry = Registry(settings, supervisor)
    runtime_api.configure(settings.db_url or "")
    app = FastAPI(title="Ocean Harness MCP Zipkit", docs_url=None, redoc_url=None)

    @app.exception_handler(ServiceError)
    async def _service_error(_request: Request, exc: ServiceError) -> JSONResponse:
        return _error(exc.message, exc.status_code)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        packages = []
        for pkg_id in store.packages_dir(settings.root).glob("*") if store.packages_dir(settings.root).is_dir() else []:
            if not pkg_id.is_dir() or pkg_id.name.startswith("."):
                continue
            state = store.read_state(settings.root, pkg_id.name)
            packages.append(
                {
                    "pkg_id": pkg_id.name,
                    "status": state.get("status", ""),
                    "pid": state.get("pid", 0),
                    "port": state.get("port", 0),
                }
            )
        return {"status": "ok", "packages": packages}

    # ------------------------------------------------------------- packages
    @app.get("/internal/packages", dependencies=[Depends(registry.require_master)])
    async def list_packages() -> dict[str, Any]:
        items = []
        base = store.packages_dir(settings.root)
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                items.append(_package_view(settings, child.name))
        return {"items": items}

    @app.get("/internal/packages/{pkg_id}", dependencies=[Depends(registry.require_master)])
    async def get_package(pkg_id: str) -> dict[str, Any]:
        _require_pkg(settings, pkg_id)
        return _package_view(settings, pkg_id)

    @app.post("/internal/packages/install", dependencies=[Depends(registry.require_master)])
    async def install(file: UploadFile = File(...), remark: str = Form("")) -> dict[str, Any]:
        zip_bytes = await file.read()
        task_id = uuid.uuid4().hex[:16]
        registry.set_task(task_id, status="installing", pkg_id="", tool_ids=[], warnings=[], error="")
        asyncio.create_task(_install_task(registry, task_id, zip_bytes, remark))
        return {"task_id": task_id, "status": "installing"}

    @app.get("/internal/tasks/{task_id}", dependencies=[Depends(registry.require_master)])
    async def get_task(task_id: str) -> dict[str, Any]:
        task = registry.task(task_id)
        if task is None:
            raise ServiceError("任务不存在", 404)
        return {
            "task_id": task_id,
            "status": task.get("status", ""),
            "pkg_id": task.get("pkg_id", ""),
            "slug": task.get("slug", ""),
            "name": task.get("name", ""),
            "version": task.get("version", ""),
            "port": task.get("port", 0),
            "auto_enable": task.get("auto_enable", True),
            "tool_ids": task.get("tool_ids", []),
            "warnings": task.get("warnings", []),
            "error": task.get("error", ""),
        }

    @app.post(
        "/internal/packages/{pkg_id}/activate",
        dependencies=[Depends(registry.require_master)],
    )
    async def activate(pkg_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        version = str(body.get("version") or "").strip()
        _require_version(settings, pkg_id, version)
        async with _lock(pkg_id):
            state = await supervisor.start(pkg_id, version)
            state["enabled"] = True
            store.write_state(settings.root, pkg_id, state)
        store.prune_versions(settings.root, pkg_id, settings.keep_versions, version)
        _schedule_drain(registry, pkg_id, version)
        return {"ok": True, "active_version": version, "port": state.get("port", 0)}

    @app.post(
        "/internal/packages/{pkg_id}/toggle",
        dependencies=[Depends(registry.require_master)],
    )
    async def toggle(pkg_id: str, request: Request) -> dict[str, Any]:
        _require_pkg(settings, pkg_id)
        body = await _json_body(request)
        enabled = bool(body.get("enabled"))
        state = store.read_state(settings.root, pkg_id)
        state["enabled"] = enabled
        if enabled:
            version = state.get("active_version") or ""
            if not version:
                raise ServiceError("尚未安装任何版本", 404)
            async with _lock(pkg_id):
                state = await supervisor.start(pkg_id, version)
            state["enabled"] = True
            store.write_state(settings.root, pkg_id, state)
        else:
            await supervisor.stop(pkg_id)
            state["status"] = "stopped"
            state["pid"] = 0
            store.write_state(settings.root, pkg_id, state)
        return {"ok": True, "enabled": enabled, "port": state.get("port", 0)}

    @app.post(
        "/internal/packages/{pkg_id}/restart",
        dependencies=[Depends(registry.require_master)],
    )
    async def restart(pkg_id: str) -> dict[str, Any]:
        _require_pkg(settings, pkg_id)
        state = await supervisor.restart(pkg_id)
        return {"ok": True, "port": state.get("port", 0)}

    @app.get("/internal/packages/{pkg_id}/config")
    async def runner_config(pkg_id: str, request: Request) -> dict[str, Any]:
        registry.require_runner(request, pkg_id)
        values = await runtime_api.get_config(pkg_id)
        return {"pkg_id": pkg_id, "values": values}

    @app.get(
        "/internal/packages/{pkg_id}/logs",
        dependencies=[Depends(registry.require_master)],
    )
    async def logs(pkg_id: str, limit: int = Query(200)) -> dict[str, Any]:
        _require_pkg(settings, pkg_id)
        return {"items": supervisor.logs(pkg_id, limit)}

    @app.get(
        "/internal/packages/{pkg_id}/export",
        dependencies=[Depends(registry.require_master)],
    )
    async def export(pkg_id: str, version: str = Query("")) -> Response:
        _require_pkg(settings, pkg_id)
        state = store.read_state(settings.root, pkg_id)
        target = version or state.get("active_version") or ""
        if not target:
            raise ServiceError("尚未安装任何版本", 404)
        _require_version(settings, pkg_id, target)
        payload = _pack_version(settings, pkg_id, target)
        return Response(
            content=payload,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{pkg_id}-{target}.zip"'},
        )

    @app.delete(
        "/internal/packages/{pkg_id}",
        dependencies=[Depends(registry.require_master)],
    )
    async def uninstall(pkg_id: str, purge: bool = Query(False)) -> dict[str, Any]:
        _require_pkg(settings, pkg_id)
        async with _lock(pkg_id):
            await supervisor.stop(pkg_id, drain_seconds=5.0)
            if purge:
                shutil.rmtree(store.package_dir(settings.root, pkg_id), ignore_errors=True)
            else:
                state = store.read_state(settings.root, pkg_id)
                state["enabled"] = False
                state["status"] = "stopped"
                state["pid"] = 0
                store.write_state(settings.root, pkg_id, state)
        return {"ok": True, "purged": purge}

    @app.get("/internal/check-slug")
    async def check_slug(slug: str = Query(...)) -> dict[str, Any]:
        # zipkit 内部不需要该端点，但保留以便 harness 调试；实际回调是反向的。
        return {"available": True, "slug": slug}

    @app.on_event("shutdown")
    async def _shutdown() -> None:  # pragma: no cover - 进程退出路径
        if settings.keep_runners_on_shutdown:
            # Blue-green handoff: runners stay alive and the next slot adopts
            # them from state.json.
            supervisor.release_runners()
        else:
            await supervisor.shutdown()
        await runtime_api.dispose()

    return app


def in_flight_ops() -> int:
    """Install tasks still running plus pending auto-drain timers."""
    installing = sum(1 for task in _TASKS.values() if task.get("status") == "installing")
    draining = sum(1 for task in _drain_tasks if not task.done())
    return installing + draining


def _schedule_drain(registry: Registry, pkg_id: str, keep_version: str) -> None:
    """Stop every other running version after the caller had time to switch."""

    async def _drain() -> None:
        await asyncio.sleep(35)
        for (pkg, version), managed in list(registry.supervisor._procs.items()):
            if pkg == pkg_id and version != keep_version and managed.alive:
                await registry.supervisor.stop_version(pkg_id, version, drain_seconds=30.0)

    task = asyncio.create_task(_drain())
    _drain_tasks.add(task)
    task.add_done_callback(_drain_tasks.discard)


def _pack_version(settings: ZipkitSettings, pkg_id: str, version: str) -> bytes:
    base = store.version_dir(settings.root, pkg_id, version)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(base).as_posix()
            if rel == "runner.py" or rel.startswith("venv/"):
                continue
            archive.write(path, rel)
    return buffer.getvalue()


def _require_pkg(settings: ZipkitSettings, pkg_id: str) -> None:
    if not store.package_dir(settings.root, pkg_id).is_dir():
        raise ServiceError("工具包不存在", 404)


def _require_version(settings: ZipkitSettings, pkg_id: str, version: str) -> None:
    _require_pkg(settings, pkg_id)
    if not store.version_dir(settings.root, pkg_id, version).is_dir():
        raise ServiceError(f"版本不存在：{version}", 404)


def _package_view(settings: ZipkitSettings, pkg_id: str) -> dict[str, Any]:
    package = store.read_package(settings.root, pkg_id) or {}
    state = store.read_state(settings.root, pkg_id)
    return {
        "pkg_id": pkg_id,
        "slug": package.get("slug", ""),
        "name": package.get("name", ""),
        "active_version": state.get("active_version", ""),
        "enabled": bool(state.get("enabled")),
        "status": state.get("status", ""),
        "port": state.get("port", 0),
        "pid": state.get("pid", 0),
        "last_error": state.get("last_error", ""),
        "versions": [
            {"version": version, "installed_at": _installed_at(settings, pkg_id, version)}
            for version in store.list_versions(settings.root, pkg_id)
        ],
    }


def _installed_at(settings: ZipkitSettings, pkg_id: str, version: str) -> str:
    path = store.version_dir(settings.root, pkg_id, version)
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(path.stat().st_mtime))
    except OSError:
        return ""


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except (ValueError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


# ------------------------------------------------------------------ install
async def _install_task(
    registry: Registry, task_id: str, zip_bytes: bytes, remark: str
) -> None:
    settings = registry.settings
    pkg_id = ""
    archive_warnings: list[str] = []
    try:
        scan = archive.validate_zip(
            zip_bytes,
            max_bytes=settings.zip_max_bytes,
            max_file_bytes=settings.file_max_bytes,
            max_files=settings.file_count_max,
        )
        if scan.wrapper_removed:
            archive_warnings.append(
                f"检测到外层目录 {scan.wrapper_removed}/，已自动去除"
            )
        if scan.junk_skipped:
            archive_warnings.append(
                f"已忽略 {len(scan.junk_skipped)} 个系统垃圾文件（__MACOSX/.DS_Store 等）"
            )
        try:
            raw_manifest = yaml.safe_load(scan.files["manifest.yaml"].decode("utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            raise ServiceError(f"manifest.yaml 解析失败：{exc}", 400) from exc
        if not isinstance(raw_manifest, dict):
            raise ServiceError("manifest.yaml 必须是键值映射", 400)
        pkg_id = str(raw_manifest.get("id") or "").strip()
        registry.set_task(task_id, pkg_id=pkg_id)
        version = str(raw_manifest.get("version") or "").strip()

        previous = store.read_package(settings.root, pkg_id)
        prev_slug = str(previous.get("slug") or "") if previous else None
        errors = manifest_mod.validate(
            raw_manifest, pkg_id, prev_slug, core_version=_core_version()
        )
        if errors:
            raise ServiceError("；".join(errors), 400)

        requirements_text = scan.files.get("requirements.txt", b"").decode("utf-8", "replace")
        req_errors = manifest_mod.validate_requirements(requirements_text)
        if req_errors:
            raise ServiceError("；".join(req_errors), 400)

        slug = str(raw_manifest.get("slug") or "")
        await registry.check_slug(slug, pkg_id)

        async with _lock(pkg_id):
            version_dir = store.version_dir(settings.root, pkg_id, version)
            if version_dir.exists():
                raise ServiceError(f"版本已存在：{pkg_id}@{version}", 409)

            package_dir = store.package_dir(settings.root, pkg_id)
            package_dir.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(dir=package_dir, prefix=f".staging-{version}-"))
            try:
                for name, content in scan.files.items():
                    target = staging / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                store.atomic_place(staging, version_dir)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise

            package = previous or {
                "pkg_id": pkg_id,
                "slug": slug,
                "name": str(raw_manifest.get("name") or pkg_id),
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "versions": [],
            }
            package["slug"] = slug
            package["name"] = str(raw_manifest.get("name") or package.get("name") or pkg_id)
            versions = list(package.get("versions") or [])
            if version not in versions:
                versions.append(version)
            package["versions"] = versions
            store.write_package(settings.root, pkg_id, package)

            state = store.read_state(settings.root, pkg_id)
            state.update({"status": "installing", "last_error": ""})
            was_enabled = bool(state.get("enabled"))
            state["enabled"] = was_enabled or True
            store.write_state(settings.root, pkg_id, state)

            try:
                await builder.ensure_venv(
                    settings.root,
                    pkg_id,
                    version,
                    pip_index_url=settings.pip_index_url,
                    timeout=settings.install_timeout_seconds,
                )
                new_state = await registry.supervisor.start(pkg_id, version)
            except Exception:
                shutil.rmtree(version_dir, ignore_errors=True)
                package["versions"] = [v for v in versions if v != version]
                store.write_package(settings.root, pkg_id, package)
                state = store.read_state(settings.root, pkg_id)
                state["enabled"] = was_enabled
                state["status"] = "failed" if not was_enabled else state.get("status", "installed")
                store.write_state(settings.root, pkg_id, state)
                raise

            tools = await _self_check(registry, pkg_id, version, new_state)
            new_state["enabled"] = True
            new_state["status"] = "installed"
            store.write_state(settings.root, pkg_id, new_state)
            store.prune_versions(settings.root, pkg_id, settings.keep_versions, version)
            _schedule_drain(registry, pkg_id, version)

        registry.set_task(
            task_id,
            status="installed",
            pkg_id=pkg_id,
            slug=slug,
            name=str(raw_manifest.get("name") or pkg_id),
            version=version,
            port=new_state.get("port", 0),
            auto_enable=bool(raw_manifest.get("auto_enable", True)),
            tool_names=[str(item.get("name") or "") for item in raw_manifest.get("tools") or []],
            warnings=archive_warnings + list(tools.get("warnings") or []),
            error="",
        )
    except ServiceError as exc:
        _record_failure(registry, task_id, pkg_id, exc.message)
    except Exception as exc:  # noqa: BLE001 - surface to task
        logger.warning("[zipkit] install failed pkg={} err={}", pkg_id, exc)
        _record_failure(registry, task_id, pkg_id, f"安装失败：{str(exc)[:300]}")


async def _self_check(
    registry: Registry, pkg_id: str, version: str, state: dict[str, Any]
) -> dict[str, Any]:
    from app.mcp.ext_client import McpExtClient

    warnings: list[str] = []
    port = int(state.get("port") or 0)
    url = registry.supervisor.base_url(pkg_id, port)
    try:
        async with McpExtClient(url, timeout=10.0) as client:
            tools = await client.list_tools()
    except Exception as exc:  # noqa: BLE001
        raise ServiceError(f"安装自检失败：工具列表不可用（{str(exc)[:160]}）", 400) from exc
    if not tools:
        raise ServiceError("安装自检失败：工具列表为空", 400)
    for tool in tools:
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            warnings.append(f"工具 {tool.get('name')} 的 inputSchema 不是 object")
    return {"warnings": warnings}


def _record_failure(registry: Registry, task_id: str, pkg_id: str, message: str) -> None:
    registry.set_task(task_id, status="failed", pkg_id=pkg_id, error=message)
    if pkg_id:
        try:
            state = store.read_state(registry.settings.root, pkg_id)
            state["last_error"] = message[:500]
            if not state.get("active_version"):
                state["status"] = "failed"
            store.write_state(registry.settings.root, pkg_id, state)
        except Exception:  # noqa: BLE001
            pass