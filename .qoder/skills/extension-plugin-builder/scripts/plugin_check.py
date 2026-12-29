#!/usr/bin/env python3
"""Ocean Harness 扩展插件包静态检查与打包（宿主 app/tenant_plugins/scanner.py 镜像）。

刻意比宿主更严：rules.yaml 内容构建期即校验；entry 函数必须是入口文件中的模块级 async def。

用法:
  python plugin_check.py check <pkg_dir> [--core-version X.Y.Z]
  python plugin_check.py pack <pkg_dir> [-o out.zip] [--core-version X.Y.Z]
  python plugin_check.py check-zip <file.zip> [--core-version X.Y.Z]

退出码: 0=通过(可含警告) 1=校验失败 2=用法/依赖错误。fail-closed：任何 ERROR 即失败。
依赖: PyYAML（pip install pyyaml）；其余全部 stdlib。
"""

from __future__ import annotations

import argparse
import ast
import io
import os
import re
import stat
import sys
import zipfile
from pathlib import Path

try:
    import yaml
except ImportError:
    print("[ERROR] 缺少 PyYAML，请先执行: pip install pyyaml", file=sys.stderr)
    sys.exit(2)

DEFAULT_CORE_VERSION = "1.0.0"
ZIP_MAX_BYTES = 2097152
FILE_MAX_BYTES = 262144
FILE_COUNT_MAX = 20

PLUGIN_ID_RE = re.compile(r"^[a-z0-9_]{1,24}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
ENTRY_RE = re.compile(r"^[A-Za-z0-9_]+\.py:[A-Za-z_][A-Za-z0-9_]*$")
CODE_RE = re.compile(r"^[A-Z0-9_]{1,32}$")

STDLIB_WHITELIST = {
    "json", "re", "math", "datetime", "typing", "dataclasses", "decimal",
    "hashlib", "hmac", "base64", "collections", "itertools", "functools",
    "string", "textwrap", "uuid", "statistics",
}
SDK_MODULE = "app.tenant_plugins.sdk"
FORBIDDEN_CALLS = {
    "eval", "exec", "compile", "__import__", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "open", "input",
}
TASK_CALL_ATTRS = {"create_task", "ensure_future"}
TASK_CALL_NAMES = {"Thread", "Timer"}
MUTABLE_NODES = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)

VALID_TARGETS = {"reply", "user_message", "tool_results"}
VALID_OPS = {"required", "regex", "range", "enum", "equals_field"}


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)
        print(f"[ERROR] {msg}")

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)
        print(f"[WARN] {msg}")

    def ok(self, msg: str) -> None:
        print(f"[OK] {msg}")


def parse_semver(v: str) -> tuple[int, int, int]:
    parts = v.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"invalid semver: {v}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def check_requires_core(spec: str, core_version: str) -> bool:
    if not spec.startswith("^"):
        return False
    try:
        want = parse_semver(spec[1:])
        have = parse_semver(core_version)
    except ValueError:
        return False
    return have[0] == want[0] and have >= want


def validate_manifest(manifest: dict, plugin_id: str, core_version: str, rep: Report) -> None:
    if not isinstance(manifest, dict):
        rep.error("manifest.yaml 必须是键值映射")
        return

    def req_str(key: str, max_len: int | None = None) -> str | None:
        value = manifest.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            rep.error(f"manifest 缺少必填字段 {key}")
            return None
        if not isinstance(value, str):
            rep.error(f"manifest 字段 {key} 必须是字符串")
            return None
        if max_len is not None and len(value) > max_len:
            rep.error(f"manifest 字段 {key} 超长（≤{max_len} 字符）")
        return value

    pid = req_str("id")
    if pid is not None:
        if not PLUGIN_ID_RE.fullmatch(pid):
            rep.error("manifest 字段 id 必须匹配 [a-z0-9_]{1,24}")
        elif plugin_id and pid != plugin_id:
            rep.error(f"manifest 字段 id({pid}) 与目录名({plugin_id}) 不一致")
    version = req_str("version")
    if version is not None and not VERSION_RE.fullmatch(version):
        rep.error(f"manifest 字段 version 必须是严格 semver x.y.z：{version}")
    req_str("name", 40)
    req_str("description", 200)
    spec = req_str("requires_core")
    if spec is not None and not check_requires_core(spec, core_version):
        rep.error(f"manifest 字段 requires_core({spec}) 与宿主 CORE_VERSION({core_version}) 不兼容")
    hook = req_str("hook")
    if hook is not None and hook not in {"gatekeeper", "reply_finalizer"}:
        rep.error(f"manifest 字段 hook 必须是 gatekeeper|reply_finalizer：{hook}")
    fail_mode = req_str("fail_mode")
    if fail_mode is not None and fail_mode not in {"open", "close"}:
        rep.error(f"manifest 字段 fail_mode 必须是 open|close：{fail_mode}")
    timeout = manifest.get("timeout_ms")
    if timeout is not None:
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 100 <= timeout <= 10000:
            rep.error("manifest 字段 timeout_ms 必须是 100..10000 的整数")
    entry = manifest.get("entry")
    if entry is not None:
        if not isinstance(entry, str) or not ENTRY_RE.fullmatch(entry):
            rep.error(f"manifest 字段 entry 必须是 <纯文件名.py>:<函数名>：{entry}")
    schema = manifest.get("config_schema")
    if schema is not None and not isinstance(schema, dict):
        rep.error("manifest 字段 config_schema 必须是 JSON Schema object")


def validate_rules(doc, rep: Report) -> None:
    if not isinstance(doc, dict):
        rep.error("rules.yaml 必须是键值映射")
        return
    target = doc.get("target")
    if target not in VALID_TARGETS:
        rep.error(f"rules.yaml target 必须是 reply|user_message|tool_results：{target}")
    rules = doc.get("rules")
    if not isinstance(rules, list) or not rules:
        rep.error("rules.yaml rules 必须是非空列表")
        return
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            rep.error(f"rules.yaml rules[{i}] 必须是键值映射")
            continue
        field = rule.get("field")
        if not isinstance(field, str) or not field:
            rep.error(f"rules.yaml rules[{i}].field 必填")
        op = rule.get("op")
        if op not in VALID_OPS:
            rep.error(f"rules.yaml rules[{i}].op 非法：{op}")
        code = rule.get("code")
        if not isinstance(code, str) or not CODE_RE.fullmatch(code):
            rep.error(f"rules.yaml rules[{i}].code 必须匹配 [A-Z0-9_]{{1,32}}")
        message = rule.get("message")
        if not isinstance(message, str) or not message or len(message) > 200:
            rep.error(f"rules.yaml rules[{i}].message 必填且 ≤200 字符")
        level = rule.get("level", "reject")
        if level not in {"reject", "warn"}:
            rep.error(f"rules.yaml rules[{i}].level 必须是 reject|warn")
        value = rule.get("value")
        if op == "regex":
            if not isinstance(value, str):
                rep.error(f"rules.yaml rules[{i}].value 必须是正则串")
            else:
                try:
                    re.compile(value)
                except re.error as exc:
                    rep.error(f"rules.yaml rules[{i}].value 正则非法：{exc}")
        elif op == "range":
            if (
                not isinstance(value, list) or len(value) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
            ):
                rep.error(f"rules.yaml rules[{i}].value 必须是 [min,max] 数值区间")
        elif op == "enum":
            if not isinstance(value, list):
                rep.error(f"rules.yaml rules[{i}].value 必须是列表")
        elif op == "equals_field":
            if not isinstance(value, str) or not value:
                rep.error(f"rules.yaml rules[{i}].value 必须是另一键路径")


def import_root_allowed(module: str) -> bool:
    if module == SDK_MODULE:
        return True
    return module.split(".", 1)[0] in STDLIB_WHITELIST


def call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def has_break(body: list[ast.stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for node in ast.walk(stmt):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.Break):
                return True
    return False


def lint_source(filename: str, source: str, rep: Report) -> None:
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        rep.error(f"{filename}:{exc.lineno or 0} 语法错误：{exc.msg}")
        return

    def err(node: ast.AST, reason: str) -> None:
        rep.error(f"{filename}:{getattr(node, 'lineno', 0)} {reason}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not import_root_allowed(alias.name):
                    err(node, f"禁止 import {alias.name}（白名单外）")
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and not import_root_allowed(node.module or ""):
                err(node, f"禁止 from {node.module} import（白名单外）")
        elif isinstance(node, ast.Call):
            name = call_name(node)
            if name in FORBIDDEN_CALLS:
                if isinstance(node.func, ast.Name) or (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "builtins"
                ):
                    err(node, f"禁止调用 {name}")
        elif isinstance(node, ast.While):
            if isinstance(node.test, ast.Constant) and node.test.value is True and not has_break(node.body):
                rep.warn(f"{filename}:{node.lineno} while True 无显式 break 路径（警告，不阻断）")

    for stmt in tree.body:
        value = None
        if isinstance(stmt, ast.Assign):
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            value = stmt.value
        if value is not None and isinstance(value, MUTABLE_NODES):
            err(stmt, "禁止模块级可变容器（list/dict/set 字面量或推导式）")
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            name = call_name(stmt.value)
            if name in TASK_CALL_ATTRS or name in TASK_CALL_NAMES:
                err(stmt, f"禁止模块级自启后台任务（{name}）")


def load_yaml_bytes(name: str, raw: bytes, rep: Report):
    try:
        return yaml.safe_load(raw.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        rep.error(f"{name} 解析失败：{exc}")
        return None


def validate_files(files: dict[str, bytes], plugin_id: str, core_version: str, rep: Report) -> None:
    if "manifest.yaml" not in files:
        rep.error("包缺少 manifest.yaml")
        return
    manifest = load_yaml_bytes("manifest.yaml", files["manifest.yaml"], rep)
    if manifest is None:
        return
    if not isinstance(manifest, dict):
        rep.error("manifest.yaml 必须是键值映射")
        return
    py_files = [name for name in files if name.endswith(".py")]
    entry = manifest.get("entry")
    if py_files:
        if not entry:
            rep.error("包内含 .py 文件时 manifest 必须声明 entry")
    else:
        if "rules.yaml" not in files:
            rep.error("纯 rules 包必须包含 rules.yaml")
        if entry:
            rep.error("纯 rules 包（无 .py）必须省略 entry")
    validate_manifest(manifest, plugin_id, core_version, rep)
    if entry and isinstance(entry, str) and ENTRY_RE.fullmatch(entry):
        entry_file, entry_func = entry.split(":", 1)
        if entry_file not in files:
            rep.error(f"manifest 字段 entry 指向的文件不存在：{entry_file}")
        else:
            try:
                tree = ast.parse(files[entry_file].decode("utf-8"), filename=entry_file)
            except (UnicodeDecodeError, SyntaxError):
                tree = None  # 解码/语法错误由下方 lint 统一报错
            if tree is not None and not any(
                isinstance(stmt, ast.AsyncFunctionDef) and stmt.name == entry_func
                for stmt in tree.body
            ):
                rep.error(
                    f"entry 函数 {entry_func} 必须是 {entry_file} 中的模块级 async def"
                    "（否则宿主安装自检拒装）"
                )
    if "rules.yaml" in files:
        doc = load_yaml_bytes("rules.yaml", files["rules.yaml"], rep)
        if doc is not None:
            validate_rules(doc, rep)
    for name in py_files:
        try:
            source = files[name].decode("utf-8")
        except UnicodeDecodeError:
            rep.error(f"{name}:0 文件必须是 UTF-8 文本")
            continue
        lint_source(name, source, rep)
    if not rep.errors:
        rep.ok(f"manifest/rules/AST 校验通过（{len(files)} 个文件，{len(py_files)} 个 .py）")


def read_dir(pkg_dir: Path, rep: Report) -> dict[str, bytes] | None:
    if not pkg_dir.is_dir():
        rep.error(f"目录不存在：{pkg_dir}")
        return None
    files: dict[str, bytes] = {}
    for child in sorted(pkg_dir.iterdir()):
        if child.is_dir():
            rep.error(f"包内禁止子目录：{child.name}（zip 只允许平铺文件）")
            continue
        if child.name.startswith("."):
            rep.warn(f"忽略隐藏文件：{child.name}")
            continue
        if child.stat().st_size > FILE_MAX_BYTES:
            rep.error(f"文件 {child.name} 超过单文件上限 {FILE_MAX_BYTES} 字节")
        files[child.name] = child.read_bytes()
    if len(files) > FILE_COUNT_MAX:
        rep.error(f"包内文件数 {len(files)} 超过上限 {FILE_COUNT_MAX}")
    return files


def read_zip(zip_path: Path, rep: Report) -> dict[str, bytes] | None:
    raw = zip_path.read_bytes()
    if len(raw) > ZIP_MAX_BYTES:
        rep.error(f"zip 超过上限 {ZIP_MAX_BYTES} 字节")
        return None
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        rep.error("不是合法 zip")
        return None
    files: dict[str, bytes] = {}
    members = archive.infolist()
    if len(members) > FILE_COUNT_MAX:
        rep.error(f"包内文件数 {len(members)} 超过上限 {FILE_COUNT_MAX}")
    for member in members:
        name = member.filename
        if "/" in name or "\\" in name:
            rep.error(f"zip 只允许平铺文件，禁止子目录：{name}")
            continue
        if os.path.isabs(name) or ".." in Path(name).parts:
            rep.error(f"zip member 路径非法：{name}")
            continue
        if stat.S_ISLNK(member.external_attr >> 16):
            rep.error(f"zip 禁止符号链接 member：{name}")
            continue
        if member.file_size > FILE_MAX_BYTES:
            rep.error(f"文件 {name} 超过单文件上限 {FILE_MAX_BYTES} 字节")
            continue
        files[name] = archive.read(member)
    archive.close()
    return files


def finish(rep: Report) -> int:
    if rep.errors:
        print(f"FAIL: {len(rep.errors)} 个错误，{len(rep.warnings)} 个警告")
        return 1
    print(f"PASS: 0 个错误，{len(rep.warnings)} 个警告")
    return 0


def cmd_check(args) -> int:
    rep = Report()
    pkg_dir = Path(args.pkg_dir)
    files = read_dir(pkg_dir, rep)
    if files is not None:
        validate_files(files, pkg_dir.name, args.core_version, rep)
    return finish(rep)


def cmd_check_zip(args) -> int:
    rep = Report()
    zip_path = Path(args.zip_file)
    if not zip_path.is_file():
        rep.error(f"文件不存在：{zip_path}")
        return finish(rep)
    files = read_zip(zip_path, rep)
    if files is not None:
        # 此处只为取 plugin_id；解析失败由 validate_files 统一报错，避免重复
        try:
            manifest = yaml.safe_load(files.get("manifest.yaml", b""))
        except (yaml.YAMLError, UnicodeDecodeError):
            manifest = None
        plugin_id = str(manifest.get("id") or "") if isinstance(manifest, dict) else ""
        validate_files(files, plugin_id, args.core_version, rep)
    return finish(rep)


def cmd_pack(args) -> int:
    rep = Report()
    pkg_dir = Path(args.pkg_dir)
    files = read_dir(pkg_dir, rep)
    if files is None:
        return finish(rep)
    validate_files(files, pkg_dir.name, args.core_version, rep)
    if rep.errors:
        return finish(rep)
    manifest = yaml.safe_load(files["manifest.yaml"])
    out = Path(args.output) if args.output else Path(f"{manifest['id']}-{manifest['version']}.zip")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(files):
            zf.writestr(name, files[name])
    data = buf.getvalue()
    if len(data) > ZIP_MAX_BYTES:
        rep.error(f"打包后 zip 超过上限 {ZIP_MAX_BYTES} 字节")
        return finish(rep)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    rep.ok(f"已打包 {out}（{len(data)} 字节，{len(files)} 个文件）")
    return finish(rep)


def main() -> int:
    parser = argparse.ArgumentParser(description="Ocean Harness 扩展插件包检查与打包")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("check", "校验插件目录"), ("pack", "校验并打包为 zip"), ("check-zip", "校验已打包 zip")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("target", help="插件目录（check/pack）或 zip 文件（check-zip）")
        p.add_argument("--core-version", default=DEFAULT_CORE_VERSION, help="宿主 CORE_VERSION 基准（默认 1.0.0）")
        if name == "pack":
            p.add_argument("-o", "--output", default="", help="输出 zip 路径（默认 <id>-<version>.zip）")
    args = parser.parse_args()
    if args.command == "check":
        args.pkg_dir = args.target
        return cmd_check(args)
    if args.command == "check-zip":
        args.zip_file = args.target
        return cmd_check_zip(args)
    args.pkg_dir = args.target
    return cmd_pack(args)


if __name__ == "__main__":
    sys.exit(main())