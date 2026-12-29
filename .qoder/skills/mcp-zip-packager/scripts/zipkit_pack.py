#!/usr/bin/env python3
"""MCP 工具包（zipkit）打包与静态检查。

用法：
  python zipkit_pack.py check <pkg_dir>          # 只做静态检查（fail-closed）
  python zipkit_pack.py pack  <pkg_dir> [out.zip] # 检查通过后打包到 out.zip
  python zipkit_pack.py unpack <zip> <dir>       # 解压已有包便于修改

检查内容与宿主 zipkit 同规则（直接复用宿主模块，避免规则漂移）：
  - zip 安全：路径穿越/绝对路径/符号链接/禁入目录/体积与数量上限
  - manifest：必填字段/slug/pkg_id/semver/requires_host/tools/input_schema
  - requirements：仅 PyPI 名称+版本约束，禁 URL/VCS/路径/`-` 选项
  - 入口函数：entry 指向模块存在、函数存在且为 async

退出码：0=通过；1=检查失败（打印 [ERROR]）；2=环境错误（如无法 import zipkit）。
"""

from __future__ import annotations

import ast
import io
import os
import sys
import zipfile
from pathlib import Path

MAX_ZIP = 10 * 1024 * 1024
MAX_FILE = 2 * 1024 * 1024
MAX_FILES = 50

# 与宿主 archive.py 一致：这些系统元数据文件不属于包内容，打包/解包时剔除。
JUNK_SEGMENTS = frozenset({"__MACOSX"})
JUNK_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


def _is_junk(rel: str) -> bool:
    parts = [part for part in rel.split("/") if part]
    if any(part in JUNK_SEGMENTS for part in parts):
        return True
    base = parts[-1] if parts else ""
    return base in JUNK_FILES or base.startswith("._")


def _load_host_modules():
    try:
        from zipkit import archive, manifest  # type: ignore

        return archive, manifest
    except Exception as exc:  # noqa: BLE001
        print(f"[ENV] 无法导入宿主 zipkit 校验器（需在 ocean_harness 仓库根执行）：{exc}", file=sys.stderr)
        raise SystemExit(2)


def _build_zip(pkg_dir: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(pkg_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(pkg_dir).as_posix()
            if "__pycache__" in rel or rel.endswith(".pyc"):
                continue
            if _is_junk(rel):
                continue
            zf.write(path, rel)
    return buffer.getvalue()


def _check_entry_functions(files: dict[str, bytes], manifest: dict, errors: list[str]) -> None:
    """entry 形如 tools.mod:func —— 模块路径相对包根，函数需 async。"""
    for idx, tool in enumerate(manifest.get("tools") or []):
        entry = str(tool.get("entry") or "")
        module_path, _, func_name = entry.partition(":")
        rel = module_path.replace(".", "/") + ".py"
        source = files.get(rel)
        if source is None:
            errors.append(f"tools[{idx}].entry 指向的模块不存在：{rel}")
            continue
        try:
            tree = ast.parse(source.decode("utf-8"), filename=rel)
        except UnicodeDecodeError:
            errors.append(f"{rel} 不是 UTF-8 文本")
            continue
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno} 语法错误：{exc.msg}")
            continue
        func = next(
            (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func_name),
            None,
        )
        if func is None:
            errors.append(f"tools[{idx}].entry 函数不存在：{rel}:{func_name}")
        elif not isinstance(func, ast.AsyncFunctionDef):
            errors.append(f"tools[{idx}].entry 必须是 async def：{rel}:{func_name}")
        else:
            params = [a.arg for a in func.args.args]
            if len(params) < 2:
                errors.append(
                    f"tools[{idx}].entry 签名应为 async def f(args, secrets)：当前参数 {params}"
                )


def check(pkg_dir: Path) -> int:
    archive, manifest_mod = _load_host_modules()
    if not pkg_dir.is_dir():
        print(f"[ERROR] 目录不存在：{pkg_dir}", file=sys.stderr)
        return 1
    errors: list[str] = []

    try:
        data = _build_zip(pkg_dir)
        scan = archive.validate_zip(data, max_bytes=MAX_ZIP, max_file_bytes=MAX_FILE, max_files=MAX_FILES)
    except Exception as exc:  # noqa: BLE001 - ServiceError 等统一视为失败
        print(f"[ERROR] zip 校验失败：{getattr(exc, 'message', exc)}", file=sys.stderr)
        return 1

    import yaml

    try:
        m = yaml.safe_load(scan.files["manifest.yaml"].decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] manifest.yaml 解析失败：{exc}", file=sys.stderr)
        return 1
    if not isinstance(m, dict):
        print("[ERROR] manifest.yaml 必须是键值映射", file=sys.stderr)
        return 1

    pkg_id = str(m.get("id") or "")
    errors.extend(manifest_mod.validate(m, pkg_id, None, core_version=_core_version()))
    errors.extend(manifest_mod.validate_requirements(scan.files.get("requirements.txt", b"").decode("utf-8")))
    _check_entry_functions(scan.files, m, errors)

    if errors:
        for item in errors:
            print(f"[ERROR] {item}", file=sys.stderr)
        return 1
    print(f"[OK] 校验通过：id={pkg_id} slug={m.get('slug')} version={m.get('version')} tools={len(m.get('tools') or [])}")
    return 0


def _core_version() -> str:
    try:
        from app.core.version import CORE_VERSION  # type: ignore

        return CORE_VERSION
    except Exception:  # noqa: BLE001
        return "1.0.0"


def pack(pkg_dir: Path, out: Path) -> int:
    code = check(pkg_dir)
    if code != 0:
        return code
    out.write_bytes(_build_zip(pkg_dir))
    print(f"[OK] 已打包：{out}（{out.stat().st_size} 字节）")
    return 0


def unpack(zip_path: Path, dest: Path) -> int:
    if not zip_path.is_file():
        print(f"[ERROR] zip 不存在：{zip_path}", file=sys.stderr)
        return 1
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.infolist():
            if member.filename.endswith("/"):
                continue
            target = (dest / member.filename).resolve()
            if not str(target).startswith(str(dest.resolve()) + os.sep):
                print(f"[ERROR] 非法成员路径：{member.filename}", file=sys.stderr)
                return 1
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(member))
    print(f"[OK] 已解压到：{dest}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, arg = argv[1], argv[2]
    if cmd == "check":
        return check(Path(arg))
    if cmd == "pack":
        out = Path(argv[3]) if len(argv) > 3 else Path(arg).with_suffix(".zip")
        return pack(Path(arg), out)
    if cmd == "unpack":
        if len(argv) < 4:
            print("用法：unpack <zip> <dir>", file=sys.stderr)
            return 2
        return unpack(Path(arg), Path(argv[3]))
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))