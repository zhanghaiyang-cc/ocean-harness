"""Zip safety validation for tool packages.

Copied (not imported) from ``app/tenant_plugins/scanner.py`` and relaxed: tool
packages may contain sub-directories, but never symlinks, absolute paths or
``..`` traversal. No AST lint here — packages may depend on arbitrary PyPI code.
"""

from __future__ import annotations

import io
import os
import stat
import tempfile
import zipfile
from dataclasses import dataclass, field

from app.core.errors import ServiceError

FORBIDDEN_SEGMENTS = frozenset(
    {"venv", "__pycache__", ".git", "node_modules"}
)
# Finder / Explorer 打文件夹时夹带的元数据文件，不属于包内容。
JUNK_SEGMENTS = frozenset({"__MACOSX"})
JUNK_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


@dataclass
class ScanResult:
    files: dict[str, bytes]
    symlinks_skipped: list[str] = field(default_factory=list)
    junk_skipped: list[str] = field(default_factory=list)
    wrapper_removed: str = ""


def _forbidden(name: str) -> bool:
    parts = [part for part in name.split("/") if part]
    for part in parts:
        if part in FORBIDDEN_SEGMENTS:
            return True
        if part.startswith(".staging-") or part == "package.json" or part == "state.json":
            return True
    return False


def _is_junk(name: str) -> bool:
    parts = [part for part in name.split("/") if part]
    if any(part in JUNK_SEGMENTS for part in parts):
        return True
    base = parts[-1] if parts else ""
    return base in JUNK_FILES or base.startswith("._")


def _strip_wrapper(files: dict[str, bytes]) -> tuple[dict[str, bytes], str]:
    """剥掉单一外层目录壳，兼容「右键压缩文件夹」的产物。

    当全部文件都在同一个顶层目录下、根上又没有 manifest.yaml 时，去掉那一层，
    让 ``manifest.yaml`` 回到根。返回 (归一化后的文件表, 被剥掉的目录名)。
    """
    stripped: dict[str, bytes] = {}
    for name, content in files.items():
        while name.startswith("./"):
            name = name[2:]
        stripped[name] = content
    if "manifest.yaml" in stripped:
        return stripped, ""
    tops = {name.split("/", 1)[0] for name in stripped if "/" in name}
    if len(tops) != 1:
        return stripped, ""
    top = next(iter(tops))
    if any("/" not in name for name in stripped):
        return stripped, ""
    prefix = f"{top}/"
    unwrapped = {
        name[len(prefix):]: content
        for name, content in stripped.items()
        if name.startswith(prefix)
    }
    return unwrapped, top


def validate_zip(
    zip_bytes: bytes,
    *,
    max_bytes: int,
    max_file_bytes: int,
    max_files: int,
) -> ScanResult:
    if len(zip_bytes) > max_bytes:
        raise ServiceError(f"zip 超过上限 {max_bytes} 字节", 400)
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ServiceError("上传文件不是合法 zip", 400) from exc

    dest = tempfile.mkdtemp(prefix="zipkit-scan-")
    files: dict[str, bytes] = {}
    symlinks: list[str] = []
    junk: list[str] = []
    try:
        members = archive.infolist()
        if len(members) > max_files:
            raise ServiceError(f"包内文件数超过上限 {max_files}", 400)
        dest_real = os.path.realpath(dest)
        for member in members:
            name = member.filename
            if not name:
                raise ServiceError("zip member 名称为空", 400)
            if name.endswith("/"):
                continue  # 目录项
            if _is_junk(name):
                junk.append(name)  # __MACOSX/.DS_Store 等系统垃圾，静默忽略
                continue
            if name.startswith("/") or os.path.isabs(name):
                raise ServiceError(f"zip member 绝对路径非法：{name}", 400)
            if "\\" in name:
                raise ServiceError(f"zip member 路径非法（反斜杠）：{name}", 400)
            if ".." in name.split("/"):
                raise ServiceError(f"zip member 路径穿越：{name}", 400)
            if stat.S_ISLNK(member.external_attr >> 16):
                symlinks.append(name)
                raise ServiceError(f"zip 禁止符号链接 member：{name}", 400)
            if _forbidden(name):
                raise ServiceError(f"zip 包含禁入目录/文件：{name}", 400)
            if member.file_size > max_file_bytes:
                raise ServiceError(f"文件 {name} 超过单文件上限 {max_file_bytes} 字节", 400)
            target = os.path.realpath(os.path.join(dest, name))
            if target != dest_real and not target.startswith(dest_real + os.sep):
                raise ServiceError(f"zip member 路径穿越：{name}", 400)
            files[name] = archive.read(member)
    finally:
        archive.close()
        _rmtree(dest)

    if not files:
        raise ServiceError("zip 为空", 400)
    files, wrapper = _strip_wrapper(files)
    if "manifest.yaml" not in files:
        raise ServiceError("zip 根目录缺少 manifest.yaml", 400)
    return ScanResult(
        files=files,
        symlinks_skipped=symlinks,
        junk_skipped=junk,
        wrapper_removed=wrapper,
    )


def _rmtree(path: str) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)