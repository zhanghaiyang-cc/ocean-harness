"""Create a per-version venv and install runtime + package dependencies with uv."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from loguru import logger

from app.core.errors import ServiceError
from zipkit import store
from zipkit.settings import RUNTIME_REQUIREMENTS, resolve_python311, resolve_uv

_RUNNER_SOURCE = Path(__file__).resolve().parent / "runner.py"
_PIP_LOG_LIMIT = 8192


async def _run(cmd: list[str], *, timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise ServiceError(f"依赖安装超时（{int(timeout)}s）", 400) from None
    text = (stdout or b"").decode("utf-8", "replace")
    return proc.returncode or 0, text[-_PIP_LOG_LIMIT:]


async def ensure_venv(
    root: Path | str,
    pkg_id: str,
    version: str,
    *,
    pip_index_url: str,
    timeout: float,
) -> Path:
    uv = resolve_uv()
    if uv is None:
        raise ServiceError("uv 不可执行，无法创建工具包运行环境", 500)
    python = resolve_python311()
    if python is None:
        raise ServiceError("未找到可用的 Python 3.11 解释器", 500)

    target = store.venv_dir(root, pkg_id, version)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)

    code, log = await _run([uv, "venv", "--python", python, str(target)], timeout=timeout)
    if code != 0:
        _cleanup(target)
        raise ServiceError(f"创建 venv 失败：{_redact(log, pip_index_url)}", 400)

    version_path = store.version_dir(root, pkg_id, version)
    pip_cmd = [
        uv,
        "pip",
        "install",
        "--python",
        str(target / "bin" / "python"),
        "-i",
        pip_index_url,
    ]
    requirements = version_path / "requirements.txt"
    if requirements.is_file():
        pip_cmd += ["-r", str(requirements)]
    pip_cmd += list(RUNTIME_REQUIREMENTS)

    code, log = await _run(pip_cmd, timeout=timeout)
    if code != 0:
        _cleanup(target)
        raise ServiceError(f"安装依赖失败：{_redact(log, pip_index_url)}", 400)

    code, log = await _run(
        [str(target / "bin" / "python"), "-c", "import fastmcp, yaml"],
        timeout=60,
    )
    if code != 0:
        _cleanup(target)
        raise ServiceError(f"运行环境自检失败：{_redact(log, pip_index_url)}", 400)

    copy_runner(version_path)
    logger.info("[zipkit] venv ready pkg={} version={}", pkg_id, version)
    return target


def copy_runner(version_path: Path) -> Path:
    dest = version_path / "runner.py"
    shutil.copyfile(_RUNNER_SOURCE, dest)
    return dest


def _cleanup(venv: Path) -> None:
    shutil.rmtree(venv, ignore_errors=True)


def _redact(text: str, secret: str) -> str:
    cleaned = text or ""
    if secret:
        cleaned = cleaned.replace(secret, "***")
    return cleaned.replace(os.environ.get("UV_INDEX_URL", "") or "\x00", "***")