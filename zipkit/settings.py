from __future__ import annotations

import os
import shutil
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_PIP_INDEX_URL = "https://mirrors.aliyun.com/pypi/simple/"
FASTMCP_PIN = "fastmcp==4.1.8"
PYYAML_PIN = "pyyaml>=6.0.3"
# runner 自身的 ConfigClient 需要 httpx；fastmcp 4.x 已不再传递依赖它，
# 不能指望包 venv 里“自带”，必须显式装。
HTTPX_PIN = "httpx>=0.27"
RUNTIME_REQUIREMENTS: tuple[str, ...] = (FASTMCP_PIN, PYYAML_PIN, HTTPX_PIN)


class ZipkitSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OH_ZIPKIT_", env_file=".env.zipkit", extra="ignore"
    )

    admin_url: str = "http://127.0.0.1:8091"
    admin_port: int = 8091
    host: str = "127.0.0.1"
    token: str = ""

    check_slug_url: str = "http://127.0.0.1:8000/api/internal/zipkit/check-slug"

    install_timeout_seconds: float = 600.0
    shutdown_drain_seconds: float = 620.0
    # Blue-green: leave package runners running on management-plane shutdown so
    # the next slot adopts them instead of interrupting tool calls.
    keep_runners_on_shutdown: bool = False

    dir: str = "./var/zipkit"
    port_min: int = 18000
    port_max: int = 18999
    max_running: int = 8
    idle_stop_seconds: int = 0

    zip_max_bytes: int = 10485760
    file_max_bytes: int = 2097152
    file_count_max: int = 50
    keep_versions: int = 5
    pip_index_url: str = DEFAULT_PIP_INDEX_URL

    db_url: str = ""
    secret_key: str = ""
    log_level: str = "INFO"

    @property
    def root(self) -> Path:
        return Path(self.dir).expanduser()

    @property
    def packages_dir(self) -> Path:
        return self.root / "packages"

    def validate_startup(self) -> list[str]:
        errors: list[str] = []
        if not (self.token or "").strip():
            errors.append("OH_ZIPKIT_TOKEN 未配置，拒绝启动")
        if not (self.secret_key or os.environ.get("OH_SECRET_KEY") or "").strip():
            errors.append("OH_SECRET_KEY 未配置，无法解密工具配置")
        root_real = os.path.realpath(self.root)
        data_real = os.path.realpath("./data")
        if root_real == data_real or root_real.startswith(data_real + os.sep):
            errors.append(f"OH_ZIPKIT_DIR 不允许位于 data/ 下：{self.root}")
        try:
            self.packages_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            errors.append(f"OH_ZIPKIT_DIR 不可写：{exc}")
        if resolve_uv() is None:
            errors.append("uv 不可执行：请安装 uv 或放到 /opt/ocean_harness/.venv/bin/uv")
        if "CHANGE_ME" in (self.db_url or ""):
            errors.append("OH_ZIPKIT_DB_URL 仍为占位口令，拒绝启动")
        if self.port_min > self.port_max:
            errors.append("OH_ZIPKIT_PORT_MIN 不能大于 OH_ZIPKIT_PORT_MAX")
        return errors


def resolve_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    for candidate in ("/opt/ocean_harness/.venv/bin/uv",):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def resolve_python311() -> str | None:
    for name in ("python3.11", "python3"):
        found = shutil.which(name)
        if found:
            return found
    return None


@lru_cache
def get_settings() -> ZipkitSettings:
    return ZipkitSettings()