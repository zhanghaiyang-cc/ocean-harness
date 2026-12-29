"""Write one encrypted McpToolConfig row from the command line.

Usage:
  uv run python -m app.scripts.set_tool_config \
      --tool-id host_monitor \
      --json '{"systemd_units":"ocean-harness.service,oh-mcp-hub.service","command_timeout_seconds":5}'
"""

import argparse
import asyncio
import json

from app.core.database import SessionLocal
from app.core.secret_codec import encrypt_secret
from app.models.tool_config import McpToolConfig


async def _run(tool_id: str, payload: str) -> int:
    values = json.loads(payload)
    if not isinstance(values, dict):
        raise SystemExit("--json 必须是 JSON 对象")
    cipher = encrypt_secret(json.dumps(values, ensure_ascii=False))
    async with SessionLocal() as session:
        row = await session.get(McpToolConfig, tool_id)
        if row is None:
            row = McpToolConfig(tool_id=tool_id, values_cipher=cipher, values_hint="")
            session.add(row)
        else:
            row.values_cipher = cipher
        row.values_hint = ",".join(sorted(values))[:500]
        await session.commit()
    print(f"ok tool_id={tool_id} keys={sorted(values)}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="写入一条加密的工具配置")
    parser.add_argument("--tool-id", required=True, help="配置键（config_key）")
    parser.add_argument("--json", required=True, help="配置 JSON 对象")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args.tool_id, args.json)))


if __name__ == "__main__":
    main()