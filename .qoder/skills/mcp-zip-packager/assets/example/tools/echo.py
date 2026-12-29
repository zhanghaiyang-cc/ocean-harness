"""示例工具：原样回显输入文本。

契约：每个工具都是 `async def run(args: dict, secrets: dict) -> dict`。
- args：模型传入的参数（已按 input_schema 清洗）。
- secrets：后台「工具包 → 配置」填写的明文（无 config_schema 时为 {}）。
- 返回信封：content + structuredContent + isError；异常请自行捕获并返回 isError=True，
  runner 也会兜底把未捕获异常转成错误信封。
"""

from __future__ import annotations

from typing import Any


async def run(args: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
    text = str((args or {}).get("text") or "")
    return {
        "content": [{"type": "text", "text": f"echo: {text}"}],
        "structuredContent": {"echo": text, "usable": True},
        "isError": False,
    }