"""On-disk layout and atomic state for tool packages.

Layout::

    <root>/packages/<pkg_id>/
        package.json
        state.json
        .staging-<version>/
        <version>/...
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from app.core.errors import ServiceError

STATE_STATUSES = frozenset({"installed", "installing", "failed", "stopped", "draining"})


def _root(root: Path | str) -> Path:
    return Path(root)


def packages_dir(root: Path | str) -> Path:
    return _root(root) / "packages"


def package_dir(root: Path | str, pkg_id: str) -> Path:
    return packages_dir(root) / pkg_id


def version_dir(root: Path | str, pkg_id: str, version: str) -> Path:
    return package_dir(root, pkg_id) / version


def venv_dir(root: Path | str, pkg_id: str, version: str) -> Path:
    return version_dir(root, pkg_id, version) / "venv"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def read_package(root: Path | str, pkg_id: str) -> dict[str, Any] | None:
    data = _read_json(package_dir(root, pkg_id) / "package.json")
    if data is None:
        return None
    data.setdefault("pkg_id", pkg_id)
    versions = data.get("versions")
    if not isinstance(versions, list):
        data["versions"] = []
    return data


def write_package(root: Path | str, pkg_id: str, payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload["pkg_id"] = pkg_id
    versions = payload.get("versions")
    if not isinstance(versions, list):
        payload["versions"] = []
    else:
        payload["versions"] = sorted({str(item) for item in versions}, key=_semver_key)
    _write_json_atomic(package_dir(root, pkg_id) / "package.json", payload)


def read_state(root: Path | str, pkg_id: str) -> dict[str, Any]:
    data = _read_json(package_dir(root, pkg_id) / "state.json") or {}
    data.setdefault("active_version", "")
    data.setdefault("enabled", False)
    data.setdefault("status", "stopped")
    data.setdefault("port", 0)
    data.setdefault("pid", 0)
    data.setdefault("started_at", "")
    data.setdefault("last_error", "")
    data.setdefault("restart_count", 0)
    data.setdefault("last_call_at", "")
    return data


def write_state(root: Path | str, pkg_id: str, payload: dict[str, Any]) -> None:
    data = dict(payload)
    if data.get("status") not in STATE_STATUSES:
        data["status"] = "stopped"
    _write_json_atomic(package_dir(root, pkg_id) / "state.json", data)


def _semver_key(version: str) -> tuple[int, int, int]:
    parts = str(version).split(".")
    try:
        return tuple(int(part) for part in parts[:3])  # type: ignore[return-value]
    except ValueError:
        return (0, 0, 0)


def list_versions(root: Path | str, pkg_id: str) -> list[str]:
    base = package_dir(root, pkg_id)
    if not base.is_dir():
        return []
    versions = [
        child.name
        for child in base.iterdir()
        if child.is_dir()
        and not child.name.startswith(".")
        and len(child.name.split(".")) == 3
        and all(part.isdigit() for part in child.name.split("."))
    ]
    return sorted(versions, key=_semver_key, reverse=True)


def prune_versions(root: Path | str, pkg_id: str, keep: int, active_version: str = "") -> list[str]:
    keep = max(1, int(keep))
    versions = list_versions(root, pkg_id)
    removed: list[str] = []
    protected = {active_version} if active_version else set()
    for version in versions[keep:]:
        if version in protected:
            continue
        shutil.rmtree(version_dir(root, pkg_id, version), ignore_errors=True)
        removed.append(version)
    return removed


def atomic_place(staging_dir: Path, target_dir: Path) -> None:
    if target_dir.exists():
        raise ServiceError(f"版本目录已存在：{target_dir.name}", 409)
    os.rename(staging_dir, target_dir)