"""Backfill oh_vault.source_kind by scanning historical messages for tokens.

Dry-run by default; pass --apply to persist. Only tokens are read, never plaintext.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.database import SessionLocal  # noqa: E402
from app.models.session import Message  # noqa: E402
from app.models.vault import Vault  # noqa: E402
from app.services.vault import (  # noqa: E402
    SOURCE_CARD,
    SOURCE_REPLY,
    SOURCE_TOOL_OUTPUT,
    SOURCE_USER_INPUT,
    TOKEN_RE,
)

PRIORITY = {
    SOURCE_USER_INPUT: 4,
    SOURCE_CARD: 3,
    SOURCE_REPLY: 2,
    SOURCE_TOOL_OUTPUT: 1,
}


def kind_for(role: str, content_type: str) -> str:
    if role == "user":
        return SOURCE_USER_INPUT
    if role == "tool" or content_type == "json":
        return SOURCE_CARD
    if role == "assistant":
        return SOURCE_REPLY
    return SOURCE_TOOL_OUTPUT


async def run(apply: bool) -> None:
    async with SessionLocal() as db:
        messages = (
            await db.execute(
                select(
                    Message.id,
                    Message.role,
                    Message.content_type,
                    Message.content,
                ).order_by(Message.id)
            )
        ).all()
        best: dict[str, tuple[str, str]] = {}
        for _pk, role, content_type, content in messages:
            kind = kind_for(str(role or ""), str(content_type or ""))
            for match in TOKEN_RE.finditer(content or ""):
                sort, vault_id = match.group(1), match.group(2)
                current = best.get(vault_id)
                if current is None or PRIORITY[kind] > PRIORITY[current[0]]:
                    best[vault_id] = (kind, sort)

        rows = (
            await db.execute(select(Vault).where(Vault.source_kind == ""))
        ).scalars().all()
        pending = {row.id: row for row in rows}
        updates = 0
        counter: Counter[str] = Counter()
        for vault_id, (kind, sort) in best.items():
            row = pending.get(vault_id)
            if row is None or row.sort != sort:
                continue
            updates += 1
            counter[kind] += 1
            if apply:
                row.source_kind = kind
        if apply:
            await db.commit()

        print(f"messages={len(messages)} tokens={len(best)} eligible={updates} apply={apply}")
        for kind, count in sorted(counter.items()):
            print(f"  {kind}: {count}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="persist updates")
    args = parser.parse_args()
    asyncio.run(run(args.apply))
    return 0


if __name__ == "__main__":
    sys.exit(main())