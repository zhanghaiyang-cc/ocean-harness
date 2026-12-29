"""租户插件唯一允许 import 的宿主 SDK 契约。

本模块不得 import 任何 app.* 模块：插件 import 它时不能拉起应用副作用。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Pass:
    pass


@dataclass(frozen=True)
class Warn:
    code: str
    message: str


@dataclass(frozen=True)
class Reject:
    code: str
    message: str


Verdict = Pass | Warn | Reject


class PluginHttpError(Exception):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class PluginContext:
    tenant: str
    plugin_id: str
    scenario_id: str
    session_id: str
    user_id: str
    user_message: str
    history_messages: list
    deadline: float
    draft_reply: str = ""
    intents: list = field(default_factory=list)
    tool_results: list = field(default_factory=list)
    http: object = None
    log: object = None
    cache: dict = field(default_factory=dict)
    secrets: dict = field(default_factory=dict)