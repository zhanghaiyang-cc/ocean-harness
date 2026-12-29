"""Rebind scenario tools from built-in ids to ext_* ids.

Usage:
  uv run python -m app.scripts.rebind_ext_tools plan  --map-out map.json --report-out plan.txt
  uv run python -m app.scripts.rebind_ext_tools apply --map map.json --report-out apply.txt
  uv run python -m app.scripts.rebind_ext_tools revert --map map.json --report-out revert.txt
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import SessionLocal
from app.models.mcp_server import McpServer, McpServerTool
from app.models.tool_binding import ScenarioTool

DEFAULT_SERVER_NAME = "OH Hub"


def _fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)

MIGRATED_TOOL_IDS = (
    "web_search",
    "multimodal_search",
    "amap_geocode",
    "amap_regeocode",
    "amap_ip_location",
    "amap_weather",
    "amap_text_search",
    "amap_around_search",
    "amap_place_detail",
    "amap_route_plan",
    "amap_distance",
    "railway_station_lookup",
    "railway_search_tickets",
    "railway_interline_tickets",
    "railway_train_route",
    "pdd_search_goods",
    "pdd_get_goods_detail",
    "pdd_explore_deals",
)


async def _resolve_server(session: AsyncSession, server_name: str) -> McpServer:
    servers = (
        (await session.execute(select(McpServer).where(McpServer.name == server_name, McpServer.is_active.is_(True))))
        .scalars()
        .all()
    )
    if len(servers) != 1:
        _fail(f"期望恰好 1 个启用的外部服务「{server_name}」，实际 {len(servers)} 个")
    return servers[0]


async def _build_mapping(session: AsyncSession, server_id: str) -> dict[str, str]:
    rows = (
        (
            await session.execute(
                select(McpServerTool).where(
                    McpServerTool.server_id == server_id,
                    McpServerTool.stale.is_(False),
                    McpServerTool.remote_name.in_(MIGRATED_TOOL_IDS),
                )
            )
        )
        .scalars()
        .all()
    )
    mapping: dict[str, str] = {}
    disabled: list[str] = []
    for row in rows:
        if row.remote_name in mapping:
            _fail(f"映射重复：{row.remote_name}（server_id={server_id}）")
        mapping[row.remote_name] = row.tool_id
        if not row.enabled:
            disabled.append(row.remote_name)
    missing = sorted(set(MIGRATED_TOOL_IDS) - set(mapping))
    if missing or len(mapping) != len(MIGRATED_TOOL_IDS) or disabled:
        lines = [f"映射不完整：期望 {len(MIGRATED_TOOL_IDS)} 条，实际 {len(mapping)} 条"]
        if missing:
            lines.append(f"缺失（Hub 未同步或登记名不一致）：{', '.join(missing)}")
        if disabled:
            lines.append(f"未启用（请先到后台启用）：{', '.join(sorted(disabled))}")
        _fail("\n".join(lines))
    return mapping


async def plan(session: AsyncSession, server_name: str = DEFAULT_SERVER_NAME) -> dict[str, Any]:
    server = await _resolve_server(session, server_name)
    mapping = await _build_mapping(session, server.id)
    old_rows = (
        (await session.execute(select(ScenarioTool).where(ScenarioTool.tool_id.in_(MIGRATED_TOOL_IDS))))
        .scalars()
        .all()
    )
    rows: list[dict[str, Any]] = []
    for row in sorted(old_rows, key=lambda r: (r.scenario_id, r.tool_id)):
        if row.slot:
            _fail(f"数据异常：绑定行 id={row.id} tool={row.tool_id} slot={row.slot!r}（插件槽位不应出现这些工具）")
        new_id = mapping[row.tool_id]
        exists = (
            await session.execute(
                select(ScenarioTool.id).where(
                    ScenarioTool.scenario_id == row.scenario_id, ScenarioTool.tool_id == new_id
                )
            )
        ).scalar_one_or_none()
        rows.append(
            {
                "scenario_id": row.scenario_id,
                "old_tool_id": row.tool_id,
                "new_tool_id": new_id,
                "stage": row.stage,
                "slot": row.slot,
                "sort": row.sort,
                "old_enabled": bool(row.is_enabled),
                "action": "keep_new" if exists is not None else "rebind",
            }
        )
    return {
        "server_id": server.id,
        "server_name": server.name,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "mapping": mapping,
        "rows": rows,
        "inserted_row_ids": [],
    }


async def apply(session: AsyncSession, map_data: dict[str, Any]) -> dict[str, Any]:
    inserted_ids: list[int] = []
    conflicts: list[dict[str, Any]] = []
    scenarios_changed: set[str] = set()
    rows_inserted = rows_disabled = noop = 0

    async with session.begin():
        for entry in map_data["rows"]:
            old = (
                await session.execute(
                    select(ScenarioTool).where(
                        ScenarioTool.scenario_id == entry["scenario_id"],
                        ScenarioTool.tool_id == entry["old_tool_id"],
                    )
                )
            ).scalar_one_or_none()
            if old is None:
                noop += 1
                continue
            if old.slot:
                _fail(f"数据异常：绑定行 id={old.id} slot={old.slot!r}，禁止 apply")
            new = (
                await session.execute(
                    select(ScenarioTool).where(
                        ScenarioTool.scenario_id == entry["scenario_id"],
                        ScenarioTool.tool_id == entry["new_tool_id"],
                    )
                )
            ).scalar_one_or_none()
            if new is not None:
                if old.is_enabled:
                    old.is_enabled = False
                    rows_disabled += 1
                    scenarios_changed.add(old.scenario_id)
                    conflicts.append(
                        {"scenario_id": old.scenario_id, "old_tool_id": old.tool_id, "new_tool_id": new.tool_id}
                    )
                else:
                    noop += 1
                continue
            session.add(
                ScenarioTool(
                    scenario_id=old.scenario_id,
                    tool_id=entry["new_tool_id"],
                    stage=old.stage,
                    slot=old.slot,
                    sort=old.sort,
                    is_enabled=old.is_enabled,
                )
            )
            await session.flush()
            inserted_ids.append(
                (
                    await session.execute(
                        select(ScenarioTool.id).where(
                            ScenarioTool.scenario_id == old.scenario_id,
                            ScenarioTool.tool_id == entry["new_tool_id"],
                        )
                    )
                ).scalar_one()
            )
            rows_inserted += 1
            if old.is_enabled:
                old.is_enabled = False
                rows_disabled += 1
            scenarios_changed.add(old.scenario_id)

    # commit 成功后才回写快照；失败时打印真实 id 供手工补录
    map_data["inserted_row_ids"] = sorted(set(map_data.get("inserted_row_ids") or []) | set(inserted_ids))
    return {
        "scenarios_changed": len(scenarios_changed),
        "rows_inserted": rows_inserted,
        "rows_disabled": rows_disabled,
        "conflicts": conflicts,
        "noop": noop,
        "inserted_row_ids": inserted_ids,
    }


async def revert(session: AsyncSession, map_data: dict[str, Any]) -> dict[str, Any]:
    inserted_ids = list(map_data.get("inserted_row_ids") or [])
    restored = deleted = 0
    async with session.begin():
        if inserted_ids:
            rows = (
                (await session.execute(select(ScenarioTool).where(ScenarioTool.id.in_(inserted_ids))))
                .scalars()
                .all()
            )
            for row in rows:
                await session.delete(row)
                deleted += 1
        for entry in map_data["rows"]:
            old = (
                await session.execute(
                    select(ScenarioTool).where(
                        ScenarioTool.scenario_id == entry["scenario_id"],
                        ScenarioTool.tool_id == entry["old_tool_id"],
                    )
                )
            ).scalar_one_or_none()
            if old is not None and old.is_enabled != entry["old_enabled"]:
                old.is_enabled = entry["old_enabled"]
                restored += 1
    map_data["inserted_row_ids"] = []
    return {"rows_deleted": deleted, "rows_restored": restored}


def _summary(report: dict[str, Any]) -> str:
    return (
        f"SUMMARY inserted={report.get('rows_inserted', 0)} disabled={report.get('rows_disabled', 0)} "
        f"conflicts={len(report.get('conflicts', []))} noop={report.get('noop', 0)}"
    )


def _render_plan(map_data: dict[str, Any]) -> str:
    lines = [
        f"server: {map_data['server_name']} ({map_data['server_id']})",
        f"mapping: {len(map_data['mapping'])} tools",
    ]
    by_scenario: dict[str, list[dict[str, Any]]] = {}
    for entry in map_data["rows"]:
        by_scenario.setdefault(entry["scenario_id"], []).append(entry)
    for scenario_id, entries in sorted(by_scenario.items()):
        lines.append(f"scenario {scenario_id}:")
        for entry in entries:
            flag = " [冲突：新绑定已存在，仅禁用旧行]" if entry["action"] == "keep_new" else ""
            enabled = "enabled" if entry["old_enabled"] else "disabled"
            lines.append(f"  {entry['old_tool_id']} -> {entry['new_tool_id']} ({enabled}){flag}")
    conflicts = sum(1 for entry in map_data["rows"] if entry["action"] == "keep_new")
    lines.append(
        f"SUMMARY scenarios={len(by_scenario)} rows={len(map_data['rows'])} conflicts={conflicts}"
    )
    return "\n".join(lines)


def _write_map(path: Path, map_data: dict[str, Any]) -> None:
    try:
        path.write_text(json.dumps(map_data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"警告：map 回写失败（{exc}），inserted_row_ids={map_data.get('inserted_row_ids')}，请手工补录")


async def _run(args: argparse.Namespace) -> int:
    if args.command == "plan":
        map_path = Path(args.map_out)
        if map_path.exists():
            existing = json.loads(map_path.read_text(encoding="utf-8"))
            if existing.get("inserted_row_ids"):
                _fail(f"拒绝覆盖 {map_path}：已有 inserted_row_ids 快照（revert 依赖它）")
        async with SessionLocal() as session:
            map_data = await plan(session, args.server_name)
        _write_map(map_path, map_data)
        report = _render_plan(map_data)
    elif args.command == "apply":
        map_path = Path(args.map)
        map_data = json.loads(map_path.read_text(encoding="utf-8"))
        async with SessionLocal() as session:
            result = await apply(session, map_data)
        _write_map(map_path, map_data)
        report = json.dumps(result, ensure_ascii=False, indent=2) + "\n" + _summary(result)
    else:
        map_path = Path(args.map)
        map_data = json.loads(map_path.read_text(encoding="utf-8"))
        async with SessionLocal() as session:
            result = await revert(session, map_data)
        _write_map(map_path, map_data)
        report = json.dumps(result, ensure_ascii=False, indent=2)
    print(report)
    if args.report_out:
        Path(args.report_out).write_text(report + "\n", encoding="utf-8")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="把场景绑定从内置工具 id 迁移到 ext_* id")
    parser.add_argument("command", choices=["plan", "apply", "revert"])
    parser.add_argument("--server-name", default=DEFAULT_SERVER_NAME)
    parser.add_argument("--map-out", help="plan 输出的映射 JSON 路径")
    parser.add_argument("--map", help="apply/revert 读取的映射 JSON 路径")
    parser.add_argument("--report-out", help="人读报告输出路径")
    args = parser.parse_args()
    if args.command == "plan" and not args.map_out:
        parser.error("plan 需要 --map-out")
    if args.command in {"apply", "revert"} and not args.map:
        parser.error(f"{args.command} 需要 --map")
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()