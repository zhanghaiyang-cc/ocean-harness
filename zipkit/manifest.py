"""Manifest and requirements validation for tool packages.

Pure functions only: this module is imported by the management plane (repo
venv), never by a package runner, and must not import ``app.*``.
"""

from __future__ import annotations

import re
from typing import Any

PKG_ID_RE = re.compile(r"^[a-z0-9_]{1,24}$")
SLUG_RE = re.compile(r"^[a-z0-9]{4,8}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,60}$")
ENTRY_RE = re.compile(r"^[A-Za-z0-9_.]+:[A-Za-z_][A-Za-z0-9_]*$")
RESULT_MODES = frozenset({"reference", "passthrough"})

_REQ_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?$")
_REQ_OPS = ("==", ">=", "<=", "~=", "!=", ">", "<")
_REQ_REJECT_MARKERS = ("git+", "http://", "https://", "file:", "@", "/", "\\", "://")


def _parse_semver(value: str) -> tuple[int, int, int] | None:
    if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
        return None
    return tuple(int(part) for part in value.split("."))  # type: ignore[return-value]


def check_requires_host(spec: str, core_version: str) -> bool:
    if not isinstance(spec, str) or not spec.startswith("^"):
        return False
    want = _parse_semver(spec[1:])
    have = _parse_semver(core_version)
    if want is None or have is None:
        return False
    return have[0] == want[0] and have >= want


def validate(
    manifest: dict[str, Any],
    pkg_id: str,
    prev_slug: str | None = None,
    *,
    core_version: str = "1.0.0",
) -> list[str]:
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest.yaml 必须是键值映射"]

    def require_str(key: str, max_len: int | None = None) -> str | None:
        value = manifest.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            errors.append(f"manifest 缺少必填字段 {key}")
            return None
        if not isinstance(value, str):
            errors.append(f"manifest 字段 {key} 必须是字符串")
            return None
        if max_len is not None and len(value.strip()) > max_len:
            errors.append(f"manifest 字段 {key} 长度不能超过 {max_len}")
        return value.strip()

    mid = require_str("id")
    if mid is not None:
        if not PKG_ID_RE.fullmatch(mid):
            errors.append("manifest 字段 id 必须匹配 [a-z0-9_]{1,24}")
        elif mid != pkg_id:
            errors.append(f"manifest 字段 id={mid} 与安装目录 pkg_id={pkg_id} 不一致")

    slug = require_str("slug")
    if slug is not None:
        if not SLUG_RE.fullmatch(slug):
            errors.append("manifest 字段 slug 必须匹配 [a-z0-9]{4,8}")
        elif prev_slug and slug != prev_slug:
            errors.append(f"slug 与已安装记录不一致：已装 {prev_slug}，新包 {slug}（slug 永不改）")

    version = require_str("version")
    if version is not None and not VERSION_RE.fullmatch(version):
        errors.append("manifest 字段 version 必须是严格 semver 形如 x.y.z")

    require_str("name", 40)
    require_str("description", 200)

    requires_host = require_str("requires_host")
    if requires_host is not None and not check_requires_host(requires_host, core_version):
        errors.append(
            f"requires_host {requires_host} 与宿主版本 {core_version} 不兼容"
        )

    timeout = manifest.get("timeout_ms", 15000)
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        errors.append("manifest 字段 timeout_ms 必须是整数")
    elif not 1000 <= timeout <= 60000:
        errors.append("manifest 字段 timeout_ms 必须在 1000..60000")

    auto_enable = manifest.get("auto_enable", True)
    if not isinstance(auto_enable, bool):
        errors.append("manifest 字段 auto_enable 必须是布尔值")

    schema = manifest.get("config_schema")
    if schema is not None:
        if not isinstance(schema, dict) or schema.get("type") != "object":
            errors.append("manifest 字段 config_schema 必须是 type=object 的 JSON Schema")
        else:
            props = schema.get("properties")
            if props is not None and not isinstance(props, dict):
                errors.append("manifest 字段 config_schema.properties 必须是对象")
            required = schema.get("required")
            if required is not None and not isinstance(required, list):
                errors.append("manifest 字段 config_schema.required 必须是数组")

    tools = manifest.get("tools")
    if not isinstance(tools, list) or not tools:
        errors.append("manifest 至少声明一个工具（tools 非空数组）")
    else:
        seen: set[str] = set()
        for index, tool in enumerate(tools):
            errors.extend(_validate_tool(tool, index, seen))

    return errors


def _validate_tool(tool: Any, index: int, seen: set[str]) -> list[str]:
    label = f"tools[{index}]"
    if not isinstance(tool, dict):
        return [f"{label} 必须是对象"]
    errors: list[str] = []

    name = tool.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append(f"{label} 缺少必填字段 name")
    elif not TOOL_NAME_RE.fullmatch(name.strip()):
        errors.append(f"{label}.name 必须匹配 [A-Za-z0-9_]{{1,60}}")
    elif name.strip() in seen:
        errors.append(f"{label}.name 重复：{name.strip()}")
    else:
        seen.add(name.strip())

    title = tool.get("title")
    if title is not None and not isinstance(title, str):
        errors.append(f"{label}.title 必须是字符串")

    description = tool.get("description")
    if not isinstance(description, str) or not description.strip():
        errors.append(f"{label} 缺少必填字段 description")
    elif len(description.strip()) > 500:
        errors.append(f"{label}.description 长度不能超过 500")

    entry = tool.get("entry")
    if not isinstance(entry, str) or not ENTRY_RE.fullmatch(entry.strip()):
        errors.append(f"{label}.entry 必须形如 <模块路径>:<函数名>")

    input_schema = tool.get("input_schema")
    if not isinstance(input_schema, dict) or input_schema.get("type") != "object":
        errors.append(f"{label}.input_schema 必须是 type=object 的 JSON Schema")

    read_only = tool.get("read_only", False)
    if not isinstance(read_only, bool):
        errors.append(f"{label}.read_only 必须是布尔值")
    parallel_safe = tool.get("parallel_safe", False)
    if not isinstance(parallel_safe, bool):
        errors.append(f"{label}.parallel_safe 必须是布尔值")

    result_mode = tool.get("result_mode", "reference")
    if result_mode not in RESULT_MODES:
        errors.append(f"{label}.result_mode 只能是 reference 或 passthrough")

    if "crossScenario" in tool:
        errors.append(f"{label}.crossScenario 已禁用，工具包不透传跨场景注解")

    return errors


def validate_requirements(text: str) -> list[str]:
    """Whitelist PEP-508-ish pinned requirements; reject URLs/VCS/paths."""
    errors: list[str] = []
    for lineno, raw in enumerate((text or "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lowered = line.lower()
        if line.startswith("-"):
            errors.append(f"requirements 第 {lineno} 行不允许以 - 开头的选项：{line}")
            continue
        if any(marker in lowered for marker in _REQ_REJECT_MARKERS):
            errors.append(f"requirements 第 {lineno} 行包含不允许的写法：{line}")
            continue
        if lowered.startswith(("fastmcp==", "pyyaml", "fastmcp>", "fastmcp<", "fastmcp~")):
            errors.append(f"requirements 第 {lineno} 行不得覆盖运行时依赖：{line}")
            continue
        if not _valid_requirement(line):
            errors.append(f"requirements 第 {lineno} 行格式不合法：{line}")
    return errors


def _valid_requirement(line: str) -> bool:
    name_part = line
    version_part = ""
    for op in _REQ_OPS:
        idx = line.find(op)
        if idx > 0:
            name_part = line[:idx]
            version_part = line[idx + len(op):]
            break
    if not _REQ_NAME_RE.fullmatch(name_part.strip()):
        return False
    if version_part:
        # 允许逗号分隔的多个约束，如 >=1.0,<2.0
        for constraint in version_part.split(","):
            spec = constraint.strip()
            if not spec:
                continue
            stripped = spec
            for op in _REQ_OPS:
                if stripped.startswith(op):
                    stripped = stripped[len(op):]
                    break
            if not re.fullmatch(r"[A-Za-z0-9.*+!_-]+", stripped):
                return False
    return True