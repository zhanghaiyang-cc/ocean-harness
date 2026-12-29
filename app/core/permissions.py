from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

SUPERUSER_ROLE = "superuser"
ADMIN_ROLE = "admin"

PermissionKind = Literal["view", "operate", "action"]


@dataclass(frozen=True)
class PermissionDef:
    key: str
    label: str
    group: str
    group_label: str
    kind: PermissionKind
    implies: tuple[str, ...] = ()


PERMISSIONS: tuple[PermissionDef, ...] = (
    PermissionDef("dashboard:view", "查看概览", "dashboard", "概览", "view"),
    PermissionDef("usage:view", "查看 Agent 统计", "usage", "Agent 统计", "view"),
    PermissionDef(
        "usage:manage", "管理预算", "usage", "Agent 统计", "operate", ("usage:view",)
    ),
    PermissionDef("agent:view", "查看 Agent 与场景", "agent", "Agent 与场景", "view"),
    PermissionDef(
        "agent:manage",
        "操作 Agent 与场景",
        "agent",
        "Agent 与场景",
        "operate",
        ("agent:view",),
    ),
    PermissionDef("chat:debug", "Agent 调试", "chat", "Agent 调试", "action"),
    PermissionDef("session:view", "查看对话记录", "session", "对话记录", "view"),
    PermissionDef(
        "session:manage",
        "管理对话记录",
        "session",
        "对话记录",
        "operate",
        ("session:view",),
    ),
    PermissionDef("trace:view", "查看 Trace 评分", "trace", "Trace 评分", "view"),
    PermissionDef("mcp:view", "查看 MCP 工具", "mcp", "MCP 工具", "view"),
    PermissionDef(
        "mcp:manage", "管理 MCP 工具", "mcp", "MCP 工具", "operate", ("mcp:view",)
    ),
    PermissionDef("plugin:view", "查看管道插件", "plugin", "管道插件", "view"),
    PermissionDef(
        "plugin:manage",
        "配置管道插件",
        "plugin",
        "管道插件",
        "operate",
        ("plugin:view",),
    ),
    PermissionDef("model:view", "查看模型配置", "model", "模型配置", "view"),
    PermissionDef(
        "model:manage",
        "添加/管理模型",
        "model",
        "模型配置",
        "operate",
        ("model:view",),
    ),
    PermissionDef(
        "model:assign", "分配模型", "model", "模型配置", "operate", ("model:view",)
    ),
    PermissionDef("knowledge:view", "查看知识库", "knowledge", "知识库", "view"),
    PermissionDef(
        "knowledge:manage",
        "管理知识库",
        "knowledge",
        "知识库",
        "operate",
        ("knowledge:view",),
    ),
    PermissionDef("skill:view", "查看技能", "skill", "技能", "view"),
    PermissionDef(
        "skill:manage", "管理技能", "skill", "技能", "operate", ("skill:view",)
    ),
    PermissionDef("app:view", "查看场景应用", "app", "场景应用", "view"),
    PermissionDef(
        "app:manage", "管理场景应用", "app", "场景应用", "operate", ("app:view",)
    ),
    PermissionDef("enduser:view", "查看会话用户", "enduser", "用户管理", "view"),
    PermissionDef(
        "enduser:manage",
        "管理会话用户",
        "enduser",
        "用户管理",
        "operate",
        ("enduser:view",),
    ),
    PermissionDef("vault:reveal", "揭示敏感信息明文", "vault", "敏感信息", "action"),
    PermissionDef("toolkit:view", "查看工具包", "toolkit", "工具包", "view"),
    PermissionDef(
        "toolkit:manage", "上传/管理工具包", "toolkit", "工具包", "operate", ("toolkit:view",)
    ),
    PermissionDef("terminal:view", "查看终端应用", "terminal", "终端应用", "view"),
    PermissionDef(
        "terminal:manage",
        "管理终端应用",
        "terminal",
        "终端应用",
        "operate",
        ("terminal:view",),
    ),
    PermissionDef("audit:view", "查看审计日志", "audit", "审计日志", "view"),
    PermissionDef("requestlog:view", "查看请求日志", "operation", "运营", "view"),
    PermissionDef("device:view", "查看设备", "terminal", "终端", "view"),
    PermissionDef(
        "device:manage", "管理设备", "terminal", "终端", "operate", ("device:view",)
    ),
    PermissionDef("ipban:view", "查看 IP 封禁", "ipban", "IP 封禁", "view"),
    PermissionDef(
        "ipban:manage", "管理 IP 封禁", "ipban", "IP 封禁", "operate", ("ipban:view",)
    ),
)

PERMISSION_MAP = {item.key: item for item in PERMISSIONS}
ALL_PERMISSION_KEYS = frozenset(PERMISSION_MAP)

# 授予这些权限时必须至少选择一个可访问 Agent。
SCOPE_REQUIRED = frozenset(
    {
        "agent:view",
        "agent:manage",
        "usage:view",
        "usage:manage",
        "chat:debug",
        "session:view",
        "session:manage",
        "trace:view",
        "enduser:view",
        "enduser:manage",
    }
)

GROUP_ORDER = (
    "dashboard",
    "usage",
    "agent",
    "chat",
    "session",
    "trace",
    "mcp",
    "plugin",
    "model",
    "knowledge",
    "skill",
    "app",
    "enduser",
    "vault",
    "toolkit",
    "terminal",
    "operation",
    "audit",
    "ipban",
)


def expand(keys: Iterable[str]) -> frozenset[str]:
    """Expand implied permissions; raise ValueError on unknown keys."""
    result: set[str] = set()
    for key in keys:
        definition = PERMISSION_MAP.get(key)
        if definition is None:
            raise ValueError(f"unknown permission: {key}")
        result.add(key)
        result.update(definition.implies)
    return frozenset(result)


def catalog() -> list[dict[str, object]]:
    grouped: dict[str, list[PermissionDef]] = {}
    labels: dict[str, str] = {}
    for definition in PERMISSIONS:
        grouped.setdefault(definition.group, []).append(definition)
        labels[definition.group] = definition.group_label
    return [
        {
            "key": group,
            "label": labels[group],
            "items": [
                {
                    "key": item.key,
                    "label": item.label,
                    "implies": list(item.implies),
                }
                for item in grouped[group]
            ],
        }
        for group in GROUP_ORDER
        if group in grouped
    ]