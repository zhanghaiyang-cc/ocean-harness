"""Clean legacy terminal users and their sessions.

IRREVERSIBLE. Before running:
1. Stop backend writes (no new sessions/users).
2. Take a mysqldump of the target tables.
3. Run this script with ``--dry-run`` first.
4. Re-run with ``--yes --cutoff <ISO-UTC> --backup-file <dump>``.

Usage rows (``oh_llm_usage_event`` / ``oh_agent_request_usage``) are kept as
historical statistics. A second accidental run is blocked by ``--cutoff``:
users created after the cutoff must be removed explicitly with ``--force``.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime

from sqlalchemy import text

TABLES = (
    "oh_end_user",
    "oh_end_user_agent",
    "oh_end_user_memory",
    "oh_end_user_memory_extraction",
    "oh_session",
    "oh_message",
    "oh_pipeline_run",
    "oh_chat_run_event",
    "oh_trace_score",
)

# Child rows first: pipeline runs / trace scores / usage have no FK to sessions.
STATEMENTS = (
    "DELETE FROM oh_chat_run_event WHERE run_id IN (SELECT id FROM oh_pipeline_run)",
    "DELETE FROM oh_pipeline_run",
    "DELETE FROM oh_trace_score",
    "DELETE FROM oh_message",
    "DELETE FROM oh_session",
    "DELETE FROM oh_end_user_memory_extraction",
    "DELETE FROM oh_end_user_memory",
    "DELETE FROM oh_end_user_agent",
    "DELETE FROM oh_end_user",
)

BACKUP_HEADER_BYTES = 2 * 1024 * 1024
BACKUP_MARKER = b"CREATE TABLE `oh_end_user`"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="清空老版终端用户、会话与消息（不可逆）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印各表行数")
    parser.add_argument("--yes", action="store_true", help="确认执行删除")
    parser.add_argument(
        "--cutoff", default="", help="停写时刻（ISO UTC），用于阻断二次执行"
    )
    parser.add_argument(
        "--force", action="store_true", help="允许删除 cutoff 之后新建的用户"
    )
    parser.add_argument(
        "--backup-file", default="", help="mysqldump 备份文件，必须存在且含 oh_end_user"
    )
    args = parser.parse_args(argv)
    if not args.dry_run and not args.yes:
        parser.print_usage()
        raise SystemExit(2)
    if args.dry_run:
        args.cutoff = args.cutoff or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif not (args.cutoff and args.backup_file):
        parser.print_usage()
        raise SystemExit(2)
    return args


def _parse_cutoff(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        print(f"cutoff 不是合法的 ISO UTC 时间：{value}", file=sys.stderr)
        raise SystemExit(2) from None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _backup_verified(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return False
    if os.path.getsize(path) <= 0:
        return False
    with open(path, "rb") as handle:
        head = handle.read(BACKUP_HEADER_BYTES)
    return BACKUP_MARKER in head


async def _counts(conn) -> dict[str, int]:
    result: dict[str, int] = {}
    for table in TABLES:
        result[table] = int(
            (await conn.execute(text(f"SELECT COUNT(*) FROM {table}"))).scalar_one()
        )
    return result


def _print_counts(counts: dict[str, int]) -> None:
    for table in TABLES:
        print(f"{table}: {counts.get(table, 0)}")


async def _run(args: argparse.Namespace) -> int:
    from app.core.database import SessionLocal, dispose_engine

    try:
        return await _run_with_session(args, SessionLocal)
    finally:
        await dispose_engine()


async def _run_with_session(args: argparse.Namespace, session_factory) -> int:
    cutoff = _parse_cutoff(args.cutoff)
    if args.dry_run:
        async with session_factory() as session:
            counts = await _counts(session)
            newer = int(
                (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) FROM oh_end_user "
                            "WHERE created_at > :cutoff"
                        ),
                        {"cutoff": cutoff},
                    )
                ).scalar_one()
            )
        _print_counts(counts)
        print(f"created_at > cutoff ({cutoff.isoformat()}Z): {newer}")
        return 0

    if not _backup_verified(args.backup_file):
        print("备份未验证，拒绝清理", file=sys.stderr)
        return 3

    async with session_factory() as session:
        newer = int(
            (
                await session.execute(
                    text(
                        "SELECT COUNT(*) FROM oh_end_user WHERE created_at > :cutoff"
                    ),
                    {"cutoff": cutoff},
                )
            ).scalar_one()
        )
        if newer > 0 and not args.force:
            print(
                f"存在 {newer} 个 cutoff 之后创建的用户；如确认要清空请加 --force",
                file=sys.stderr,
            )
            return 4
        try:
            for statement in STATEMENTS:
                await session.execute(text(statement))
            await session.commit()
        except Exception as exc:  # noqa: BLE001 - abort on the first failure
            await session.rollback()
            print(f"清理失败，已回滚：{exc}", file=sys.stderr)
            return 1

        remaining = await _counts(session)
        leftovers = {table: count for table, count in remaining.items() if count}
        if leftovers:
            print(f"清理后仍有残留：{leftovers}", file=sys.stderr)
            return 1
        _print_counts(remaining)
        print("清理完成：9 张表均为 0")
        return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
