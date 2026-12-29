"""租户插件包静态校验：zip 安全、manifest、semver、AST 防事故 lint。

本模块不执行包内任何代码；AST 是防事故 lint，不是安全沙箱，
信任边界 = 仅后台管理员可上传（见需求文档 §4.6/§8）。
"""

from __future__ import annotations

import ast
import io
import os
import re
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from app.core.config import settings
from app.core.errors import ServiceError
from app.core.version import CORE_VERSION

AGENT_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PLUGIN_ID_RE = re.compile(r"^[a-z0-9_]{1,24}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
BUSINESS_CODE_RE = re.compile(r"^[A-Z0-9_]{1,32}$")
ENTRY_RE = re.compile(r"^[A-Za-z0-9_]+\.py:[A-Za-z_][A-Za-z0-9_]*$")

_STDLIB_WHITELIST = {
    "json", "re", "math", "datetime", "typing", "dataclasses", "decimal",
    "hashlib", "hmac", "base64", "collections", "itertools", "functools",
    "string", "textwrap", "uuid", "statistics",
}
_SDK_MODULE = "app.tenant_plugins.sdk"
_FORBIDDEN_CALLS = {
    "eval", "exec", "compile", "__import__", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "open", "input",
}
_TASK_CALL_ATTRS = {"create_task", "ensure_future"}
_TASK_CALL_NAMES = {"Thread", "Timer"}
_MUTABLE_NODES = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)


@dataclass
class ScanResult:
    files: dict[str, bytes]
    manifest: dict
    warnings: list[str] = field(default_factory=list)


def _parse(v: str) -> tuple[int, int, int]:
    parts = v.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"invalid semver: {v}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def check_requires_core(spec: str, core_version: str) -> bool:
    if not spec.startswith("^"):
        return False
    want = _parse(spec[1:])
    have = _parse(core_version)
    return have[0] == want[0] and have >= want


def validate_manifest(manifest: dict, plugin_id: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest.yaml 必须是键值映射"]

    def _require_str(key: str, max_len: int | None = None) -> str | None:
        value = manifest.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            errors.append(f"manifest 缺少必填字段 {key}")
            return None
        if not isinstance(value, str):
            errors.append(f"manifest 字段 {key} 必须是字符串")
            return None
        if max_len is not None and len(value) > max_len:
            errors.append(f"manifest 字段 {key} 超长（≤{max_len} 字符）")
        return value

    pid = _require_str("id")
    if pid is not None:
        if not PLUGIN_ID_RE.fullmatch(pid):
            errors.append("manifest 字段 id 必须匹配 [a-z0-9_]{1,24}")
        elif plugin_id and pid != plugin_id:
            errors.append(f"manifest 字段 id({pid}) 与目录名({plugin_id}) 不一致")

    version = _require_str("version")
    if version is not None and not VERSION_RE.fullmatch(version):
        errors.append(f"manifest 字段 version 必须是严格 semver x.y.z：{version}")

    _require_str("name", 40)
    _require_str("description", 200)

    spec = _require_str("requires_core")
    if spec is not None:
        try:
            compatible = check_requires_core(spec, CORE_VERSION)
        except ValueError:
            compatible = False
        if not compatible:
            errors.append(
                f"manifest 字段 requires_core({spec}) 与宿主 CORE_VERSION({CORE_VERSION}) 不兼容"
            )

    hook = _require_str("hook")
    if hook is not None and hook not in {"gatekeeper", "reply_finalizer"}:
        errors.append(f"manifest 字段 hook 必须是 gatekeeper|reply_finalizer：{hook}")

    fail_mode = _require_str("fail_mode")
    if fail_mode is not None and fail_mode not in {"open", "close"}:
        errors.append(f"manifest 字段 fail_mode 必须是 open|close：{fail_mode}")

    timeout = manifest.get("timeout_ms")
    if timeout is not None:
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 100 <= timeout <= 10000:
            errors.append("manifest 字段 timeout_ms 必须是 100..10000 的整数")

    entry = manifest.get("entry")
    if entry is not None:
        if not isinstance(entry, str) or not ENTRY_RE.fullmatch(entry):
            errors.append(f"manifest 字段 entry 必须是 <纯文件名.py>:<函数名>：{entry}")

    schema = manifest.get("config_schema")
    if schema is not None and not isinstance(schema, dict):
        errors.append("manifest 字段 config_schema 必须是 JSON Schema object")

    return errors


def _import_root_allowed(module: str) -> bool:
    if module == _SDK_MODULE:
        return True
    root = module.split(".", 1)[0]
    return root in _STDLIB_WHITELIST


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _has_break(body: list[ast.stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for node in ast.walk(stmt):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.Break):
                return True
    return False


def _lint_tree(filename: str, tree: ast.Module) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    def err(node: ast.AST, reason: str) -> None:
        errors.append(f"{filename}:{getattr(node, 'lineno', 0)} {reason}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _import_root_allowed(alias.name):
                    err(node, f"禁止 import {alias.name}（白名单外）")
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and not _import_root_allowed(node.module or ""):
                err(node, f"禁止 from {node.module} import（白名单外）")
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            if name in _FORBIDDEN_CALLS:
                if isinstance(node.func, ast.Name) or (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "builtins"
                ):
                    err(node, f"禁止调用 {name}")
        elif isinstance(node, ast.While):
            test = node.test
            if isinstance(test, ast.Constant) and test.value is True and not _has_break(node.body):
                warnings.append(f"{filename}:{node.lineno} while True 无显式 break 路径（警告，不阻断）")

    for stmt in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        if value is not None and isinstance(value, _MUTABLE_NODES):
            err(stmt, "禁止模块级可变容器（list/dict/set 字面量或推导式）")
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            name = _call_name(call)
            if name in _TASK_CALL_ATTRS or name in _TASK_CALL_NAMES:
                err(stmt, f"禁止模块级自启后台任务（{name}）")

    return errors, warnings


def lint_source(filename: str, source: str) -> list[str]:
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"{filename}:{exc.lineno or 0} 语法错误：{exc.msg}"]
    errors, _ = _lint_tree(filename, tree)
    return errors


def validate_zip(zip_bytes: bytes) -> ScanResult:
    if len(zip_bytes) > settings.tenant_plugin_zip_max_bytes:
        raise ServiceError(
            f"zip 超过上限 {settings.tenant_plugin_zip_max_bytes} 字节", 400
        )
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise ServiceError("上传文件不是合法 zip", 400)

    parent = Path(settings.tenant_plugin_dir).parent
    parent.mkdir(parents=True, exist_ok=True)
    dest = tempfile.mkdtemp(dir=parent)
    files: dict[str, bytes] = {}
    try:
        members = archive.infolist()
        if len(members) > settings.tenant_plugin_file_count_max:
            raise ServiceError(
                f"包内文件数超过上限 {settings.tenant_plugin_file_count_max}", 400
            )
        dest_real = os.path.realpath(dest)
        for member in members:
            name = member.filename
            if "/" in name or "\\" in name:
                raise ServiceError(f"zip 只允许平铺文件，禁止子目录：{name}", 400)
            if os.path.isabs(name) or name.startswith("/") or ".." in Path(name).parts:
                raise ServiceError(f"zip member 路径非法：{name}", 400)
            if stat.S_ISLNK(member.external_attr >> 16):
                raise ServiceError(f"zip 禁止符号链接 member：{name}", 400)
            target = os.path.realpath(os.path.join(dest, name))
            if not target.startswith(dest_real + os.sep):
                raise ServiceError(f"zip member 路径穿越：{name}", 400)
            if member.file_size > settings.tenant_plugin_file_max_bytes:
                raise ServiceError(
                    f"文件 {name} 超过单文件上限 {settings.tenant_plugin_file_max_bytes} 字节", 400
                )
            files[name] = archive.read(member)
    finally:
        shutil.rmtree(dest, ignore_errors=True)
        archive.close()

    if "manifest.yaml" not in files:
        raise ServiceError("zip 缺少 manifest.yaml", 400)
    try:
        manifest = yaml.safe_load(files["manifest.yaml"].decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ServiceError(f"manifest.yaml 解析失败：{exc}", 400)
    if not isinstance(manifest, dict):
        raise ServiceError("manifest.yaml 必须是键值映射", 400)

    py_files = [name for name in files if name.endswith(".py")]
    entry = manifest.get("entry")
    if py_files:
        if not entry:
            raise ServiceError("包内含 .py 文件时 manifest 必须声明 entry", 400)
    else:
        if "rules.yaml" not in files:
            raise ServiceError("纯 rules 包必须包含 rules.yaml", 400)
        if entry:
            raise ServiceError("纯 rules 包（无 .py）必须省略 entry", 400)

    errors = validate_manifest(manifest, str(manifest.get("id") or ""))
    if entry and isinstance(entry, str) and ENTRY_RE.fullmatch(entry):
        entry_file = entry.split(":", 1)[0]
        if entry_file not in files:
            errors.append(f"manifest 字段 entry 指向的文件不存在：{entry_file}")

    warnings: list[str] = []
    for name in py_files:
        try:
            source = files[name].decode("utf-8")
        except UnicodeDecodeError:
            errors.append(f"{name}:0 文件必须是 UTF-8 文本")
            continue
        try:
            tree = ast.parse(source, filename=name)
        except SyntaxError as exc:
            errors.append(f"{name}:{exc.lineno or 0} 语法错误：{exc.msg}")
            continue
        file_errors, file_warnings = _lint_tree(name, tree)
        errors.extend(file_errors)
        warnings.extend(file_warnings)

    if errors:
        raise ServiceError("；".join(errors), 400)
    return ScanResult(files=files, manifest=manifest, warnings=warnings)