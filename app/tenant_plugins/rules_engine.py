"""rules.yaml 解释引擎：配置化规则毫秒级热改（mtime 缓存），不重载模块。"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from app.tenant_plugins.sdk import Pass, Reject, Verdict, Warn

_VALID_TARGETS = {"reply", "user_message", "tool_results"}
_VALID_OPS = {"required", "regex", "range", "enum", "equals_field"}
_CODE_RE = re.compile(r"^[A-Z0-9_]{1,32}$")

# (path, mtime, size) -> parsed rule set
_cache: dict[tuple[str, float, int], dict] = {}


def _get_path(data, path: str):
    current = data
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _load(rules_path: Path) -> dict:
    stat = rules_path.stat()
    key = (str(rules_path), stat.st_mtime, stat.st_size)
    cached = _cache.get(key)
    if cached is not None:
        return cached
    try:
        doc = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError, OSError) as exc:
        raise ValueError(f"rules.yaml 解析失败：{exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("rules.yaml 必须是键值映射")
    target = doc.get("target")
    if target not in _VALID_TARGETS:
        raise ValueError(f"rules.yaml target 必须是 reply|user_message|tool_results：{target}")
    rules = doc.get("rules")
    if not isinstance(rules, list) or not rules:
        raise ValueError("rules.yaml rules 必须是非空列表")
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise ValueError(f"rules.yaml rules[{index}] 必须是键值映射")
        field_path = rule.get("field")
        if not isinstance(field_path, str) or not field_path:
            raise ValueError(f"rules.yaml rules[{index}].field 必填")
        op = rule.get("op")
        if op not in _VALID_OPS:
            raise ValueError(f"rules.yaml rules[{index}].op 非法：{op}")
        code = rule.get("code")
        if not isinstance(code, str) or not _CODE_RE.fullmatch(code):
            raise ValueError(f"rules.yaml rules[{index}].code 必须匹配 [A-Z0-9_]{{1,32}}")
        message = rule.get("message")
        if not isinstance(message, str) or not message or len(message) > 200:
            raise ValueError(f"rules.yaml rules[{index}].message 必填且 ≤200 字符")
        level = rule.get("level", "reject")
        if level not in {"reject", "warn"}:
            raise ValueError(f"rules.yaml rules[{index}].level 必须是 reject|warn")
        if op == "regex":
            value = rule.get("value")
            if not isinstance(value, str):
                raise ValueError(f"rules.yaml rules[{index}].value 必须是正则串")
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(f"rules.yaml rules[{index}].value 正则非法：{exc}") from exc
        elif op == "range":
            value = rule.get("value")
            if (
                not isinstance(value, list)
                or len(value) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
            ):
                raise ValueError(f"rules.yaml rules[{index}].value 必须是 [min,max] 数值区间")
        elif op == "enum":
            if not isinstance(rule.get("value"), list):
                raise ValueError(f"rules.yaml rules[{index}].value 必须是列表")
        elif op == "equals_field":
            other = rule.get("value")
            if not isinstance(other, str) or not other:
                raise ValueError(f"rules.yaml rules[{index}].value 必须是另一键路径")
    parsed = {"target": target, "rules": rules}
    _cache.clear()
    _cache[key] = parsed
    return parsed


def _violates(rule: dict, data) -> bool:
    op = rule["op"]
    value = _get_path(data, rule["field"])
    if op == "required":
        return value is None or value == "" or value == [] or value == {}
    if op == "regex":
        return not isinstance(value, str) or re.search(rule["value"], value) is None
    if op == "range":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return True
        low, high = rule["value"]
        return not low <= value <= high
    if op == "enum":
        return value not in rule["value"]
    if op == "equals_field":
        return value != _get_path(data, rule["value"])
    return True


def evaluate(rules_path: Path, target_data) -> Verdict:
    parsed = _load(Path(rules_path))
    if parsed["target"] == "tool_results":
        if isinstance(target_data, list):
            items = target_data
        elif isinstance(target_data, dict):
            items = target_data.get("tool_results") or []
        else:
            items = []
    else:
        items = [target_data if isinstance(target_data, dict) else {}]
    first_warn: Warn | None = None
    for item in items:
        for rule in parsed["rules"]:
            if not _violates(rule, item):
                continue
            level = rule.get("level", "reject")
            if level == "reject":
                return Reject(rule["code"], rule["message"])
            if first_warn is None:
                first_warn = Warn(rule["code"], rule["message"])
    return first_warn if first_warn is not None else Pass()