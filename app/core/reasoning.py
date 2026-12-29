"""Normalized reasoning level -> vendor-specific request parameters.

The admin stores one unified level (``off``/``low``/``medium``/``high``) for
every model and binding. Vendors disagree on how to express it, so the mapping
lives here: an adapter change only touches this module. Vendors that expose
fewer tiers fold the extra levels when building the request (toggle-style
vendors treat low/medium/high as enabled).
"""

from __future__ import annotations

from typing import Any

REASONING_OFF = "off"
REASONING_LEVELS: tuple[str, ...] = ("off", "low", "medium", "high")

STYLE_OPENAI_EFFORT = "openai_effort"
STYLE_DEEPSEEK_THINKING = "deepseek_thinking"
STYLE_DEEPSEEK_EFFORT = "deepseek_effort"
STYLE_QWEN_THINKING = "qwen_thinking"
STYLE_ARK_THINKING = "ark_thinking"
STYLE_NONE = "none"
REASONING_STYLES: tuple[str, ...] = (
    STYLE_OPENAI_EFFORT,
    STYLE_DEEPSEEK_THINKING,
    STYLE_DEEPSEEK_EFFORT,
    STYLE_QWEN_THINKING,
    STYLE_ARK_THINKING,
    STYLE_NONE,
)

_VENDOR_STYLES: dict[str, str] = {
    "openai": STYLE_OPENAI_EFFORT,
    "deepseek": STYLE_DEEPSEEK_THINKING,
    "dashscope": STYLE_QWEN_THINKING,
    "ark": STYLE_ARK_THINKING,
}
_ADJUSTABLE_STYLES: tuple[str, ...] = (
    STYLE_OPENAI_EFFORT,
    STYLE_DEEPSEEK_THINKING,
    STYLE_DEEPSEEK_EFFORT,
    STYLE_QWEN_THINKING,
    STYLE_ARK_THINKING,
)

QWEN_THINKING_BUDGETS: dict[str, int] = {"low": 1024, "medium": 4096, "high": 8192}
# Bailian's DeepSeek models only expose low/high/max (default high) and ignore
# thinking_budget; fold the unified tiers onto what the vendor actually accepts.
DEEPSEEK_EFFORTS: dict[str, str] = {"low": "low", "medium": "low", "high": "max"}


def normalize_level(level: str | None) -> str:
    value = (level or "").strip().lower()
    return value if value in REASONING_LEVELS else ""


def allowed_levels(style: str) -> tuple[str, ...]:
    """The unified four levels every adjustable style accepts; empty = not adjustable.

    Toggle-only vendors still accept all four levels here; the fold to on/off
    happens when building the request parameters.
    """
    if style in _ADJUSTABLE_STYLES:
        return REASONING_LEVELS
    return ()


def is_adjustable(style: str) -> bool:
    return bool(allowed_levels(style))


def style_for(vendor: str, override: str = "", model_name: str = "") -> str:
    value = (override or "").strip()
    if value in REASONING_STYLES:
        return value
    key = (vendor or "").strip()
    # Bailian hosts both Qwen (enable_thinking + thinking_budget) and DeepSeek
    # (enable_thinking + reasoning_effort, ignores thinking_budget); pick by model.
    if key == "dashscope" and (model_name or "").strip().lower().startswith("deepseek"):
        return STYLE_DEEPSEEK_EFFORT
    return _VENDOR_STYLES.get(key, STYLE_NONE)


def supports_levels(style: str) -> bool:
    """Every adjustable style exposes the same unified off/low/medium/high tiers."""
    return is_adjustable(style)


def build_reasoning_extra(style: str, level: str) -> dict[str, Any]:
    value = normalize_level(level)
    if not value or style == STYLE_NONE:
        return {}
    if style == STYLE_OPENAI_EFFORT:
        return {"reasoning_effort": "none" if value == REASONING_OFF else value}
    if style == STYLE_DEEPSEEK_THINKING:
        return {"thinking": {"type": "disabled" if value == REASONING_OFF else "enabled"}}
    if style == STYLE_DEEPSEEK_EFFORT:
        if value == REASONING_OFF:
            return {"enable_thinking": False}
        return {"reasoning_effort": DEEPSEEK_EFFORTS[value]}
    if style == STYLE_QWEN_THINKING:
        if value == REASONING_OFF:
            return {"enable_thinking": False}
        return {
            "enable_thinking": True,
            "thinking_budget": QWEN_THINKING_BUDGETS[value],
        }
    if style == STYLE_ARK_THINKING:
        return {"thinking": {"type": "disabled" if value == REASONING_OFF else "enabled"}}
    return {}
