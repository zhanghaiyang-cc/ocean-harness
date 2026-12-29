"""Scenario-level reply format switch (normal / md / json)."""

from __future__ import annotations

from typing import Any

from app.core.errors import ServiceError

REPLY_FORMAT_NORMAL = "normal"
REPLY_FORMAT_MD = "md"
REPLY_FORMAT_JSON = "json"
REPLY_FORMATS = (REPLY_FORMAT_NORMAL, REPLY_FORMAT_MD, REPLY_FORMAT_JSON)
DEFAULT_REPLY_FORMAT = REPLY_FORMAT_NORMAL


def normalize_reply_format_config(extra: Any, *, strict: bool) -> dict[str, str]:
    payload = extra.get("reply_format") if isinstance(extra, dict) else None
    if payload is not None and not isinstance(payload, dict):
        if strict:
            raise ServiceError("invalid reply_format config: must be an object", 400)
        payload = None
    fmt = (payload or {}).get("format", DEFAULT_REPLY_FORMAT)
    text = str(fmt or DEFAULT_REPLY_FORMAT).strip().lower()
    if text not in REPLY_FORMATS:
        if strict:
            raise ServiceError(
                f"invalid reply_format.format: must be one of {', '.join(REPLY_FORMATS)}", 400
            )
        text = DEFAULT_REPLY_FORMAT
    return {"format": text}


def reply_format(extra: Any) -> str:
    return normalize_reply_format_config(extra, strict=False)["format"]


REPLY_FORMAT_MD_PROMPT = (
    "回复格式要求（强制）：回复正文必须使用 Markdown（GFM）排版，"
    "任何长度的回复都按 Markdown 输出："
)
REPLY_FORMAT_MD_PROMPT += """
- 分段用空行；并列内容用「-」无序列表，有先后顺序用「1.」有序列表；
- 对比、多字段结构化数据用表格（表头 + 分隔行）；
- 命令、代码、JSON、配置用围栏代码块并标注语言；
- 关键结论、名称、数字可用 **加粗**，字段名、命令片段用 `行内代码`；
- 图片使用 `![说明](URL)`，链接使用 `[文字](URL)`。
禁止输出 HTML 标签；禁止使用一级标题「#」和分隔线「---」，标题最多到「###」，
且短回复不必加标题；不要用 Markdown 语法做纯装饰（例如整段斜体、连续空行、重复加粗）。"""

REPLY_FORMAT_JSON_PROMPT = """回复格式要求（强制）：回复正文必须是一个合法的 JSON 对象：
- 只输出 JSON 本身，不要输出 Markdown 代码围栏、标题、解释说明或多余文字；
- 所有键名和字符串值使用双引号，禁止注释、单引号与尾随逗号；
- 根据回复内容组织清晰的英文键名与结构化字段（例如 message、items、summary）。"""

REPLY_FORMAT_PROMPTS: dict[str, str] = {
    REPLY_FORMAT_MD: REPLY_FORMAT_MD_PROMPT,
    REPLY_FORMAT_JSON: REPLY_FORMAT_JSON_PROMPT,
}


def reply_format_prompt(fmt: str) -> str:
    return REPLY_FORMAT_PROMPTS.get(str(fmt or "").strip().lower(), "")
