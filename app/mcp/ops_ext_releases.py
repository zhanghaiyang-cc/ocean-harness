"""OH运营 MCP tools: terminal apps and client release records."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from app.mcp.envelope import tool_ok
from app.mcp.models import McpToolDefinition
from app.mcp.ops_common import (
    OpsArgumentError,
    _bool,
    _clamp,
    _int,
    _iso,
    _list_lines,
    _ops_handler,
    _str,
    ops_tool,
)
from app.mcp.runtime import require_session
from app.models.client_release import ClientRelease
from app.models.terminal_app import TerminalApp

PLATFORM_LABELS = {"android": "Android 系统", "mac": "macOS 系统", "win": "Windows 系统"}

TOOL_IDS: tuple[str, ...] = (
    "ops_terminal_app_list",
    "ops_terminal_app_upsert",
    "ops_terminal_app_set_active",
    "ops_release_list",
    "ops_release_set_published",
)


def _release_item(release: ClientRelease) -> dict[str, Any]:
    return {
        "id": release.id,
        "app_id": release.app_id,
        "platform": release.platform,
        "platform_label": PLATFORM_LABELS.get(release.platform, release.platform),
        "arch": release.arch or "any",
        "version_code": release.version_code,
        "version_name": release.version_name,
        "release_notes": release.release_notes,
        "file_name": release.file_name,
        "file_ext": release.file_ext,
        "size_bytes": release.size_bytes,
        "sha256": release.sha256,
        "is_published": release.is_published,
        "created_at": _iso(release.created_at),
        "updated_at": _iso(release.updated_at),
    }


@_ops_handler
async def handle_terminal_app_list(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import terminal_apps

    session = require_session()
    rows = (
        await session.execute(select(TerminalApp).order_by(TerminalApp.created_at.desc()))
    ).scalars().all()
    keyword = _str(args.get("keyword")).casefold()
    if keyword:
        rows = [
            row
            for row in rows
            if keyword in row.name.casefold()
            or keyword in row.slug.casefold()
            or keyword in (row.description or "").casefold()
        ]
    summary = await terminal_apps.summarize_releases(session, [row.id for row in rows])
    limit = _clamp(_int(args.get("limit"), 50), 1, 200)
    shown = rows[:limit]
    items = []
    for row in shown:
        entry = summary.get(row.id, {"count": 0, "platforms": []})
        items.append(
            {
                "id": row.id,
                "name": row.name,
                "slug": row.slug,
                "description": row.description,
                "package_name": row.package_name,
                "supported_platforms": terminal_apps.supported_platforms_of(row),
                "is_active": row.is_active,
                "release_count": entry["count"],
                "latest_by_platform": {
                    f"{item['platform']}:{item['arch']}": {
                        "version_code": item["latest"].version_code,
                        "version_name": item["latest"].version_name,
                        "is_published": item["latest"].is_published,
                    }
                    for item in entry["platforms"]
                },
                "created_at": _iso(row.created_at),
            }
        )
    lines = _list_lines(
        f"终端应用共 {len(rows)} 个，返回 {len(items)} 个",
        items,
        lambda item: (
            f"- {item['name']}（{item['id']}，slug={item['slug']}）："
            f"{'在架' if item['is_active'] else '下架'}，"
            f"平台 {'/'.join(item['supported_platforms']) or '-'}，"
            f"版本记录 {item['release_count']}"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {"items": items, "total": len(rows), "has_more": len(rows) > len(items)},
        usable=True,
    )


@_ops_handler
async def handle_terminal_app_upsert(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import terminal_apps

    session = require_session()
    app_id = _str(args.get("app_id"))
    if app_id:
        app = await terminal_apps.get_app(session, app_id)
        app = await terminal_apps.update_app(
            session,
            app,
            name=args.get("name"),
            description=args.get("description"),
            long_description=args.get("long_description"),
            icon_url=args.get("icon_url"),
            package_name=args.get("package_name"),
            version_source_notes=args.get("version_source_notes"),
            supported_platforms=args.get("supported_platforms"),
            is_active=args.get("is_active"),
        )
        action = "更新"
    else:
        name = _str(args.get("name"))
        slug = _str(args.get("slug"))
        if not name or not slug:
            raise OpsArgumentError("新建终端应用必须提供 name 和 slug")
        app = await terminal_apps.create_app(
            session,
            name=name,
            slug=slug,
            description=_str(args.get("description")),
            long_description=_str(args.get("long_description")),
            icon_url=_str(args.get("icon_url")),
            package_name=_str(args.get("package_name")),
            version_source_notes=_str(args.get("version_source_notes")),
            supported_platforms=args.get("supported_platforms"),
            is_active=_bool(args.get("is_active"), True),
        )
        action = "创建"
    result = {
        "id": app.id,
        "name": app.name,
        "slug": app.slug,
        "description": app.description,
        "package_name": app.package_name,
        "supported_platforms": terminal_apps.supported_platforms_of(app),
        "is_active": app.is_active,
    }
    return tool_ok(
        f"终端应用已{action}：{app.name}（{app.id}，slug={app.slug}），"
        f"{'在架' if app.is_active else '下架'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_terminal_app_set_active(args: dict[str, Any]) -> dict[str, Any]:
    from app.services import terminal_apps

    session = require_session()
    app_id = _str(args.get("app_id"))
    if not app_id:
        raise OpsArgumentError("app_id 不能为空")
    is_active = _bool(args.get("is_active"), True)
    app = await terminal_apps.get_app(session, app_id)
    app = await terminal_apps.update_app(session, app, is_active=is_active)
    result = {
        "id": app.id,
        "name": app.name,
        "slug": app.slug,
        "is_active": app.is_active,
    }
    return tool_ok(
        f"终端应用 {app.name} 已{'上架' if app.is_active else '下架'}",
        result,
        usable=True,
    )


@_ops_handler
async def handle_release_list(args: dict[str, Any]) -> dict[str, Any]:
    session = require_session()
    app_id = _str(args.get("app_id"))
    platform = _str(args.get("platform"))
    arch = _str(args.get("arch"))
    offset = max(0, _int(args.get("offset"), 0))
    limit = _clamp(_int(args.get("limit"), 20), 1, 100)
    filters: list[Any] = []
    if app_id:
        app = await session.get(TerminalApp, app_id)
        if app is None:
            raise OpsArgumentError("终端应用不存在")
        filters.append(ClientRelease.app_id == app.id)
    if platform:
        filters.append(ClientRelease.platform == platform)
    if arch:
        filters.append(ClientRelease.arch == arch)
    total = int(
        (
            await session.execute(
                select(func.count(ClientRelease.id)).where(*filters)
                if filters
                else select(func.count(ClientRelease.id))
            )
        ).scalar_one()
    )
    rows = (
        (
            await session.execute(
                select(ClientRelease)
                .where(*filters)
                .order_by(
                    ClientRelease.platform,
                    ClientRelease.arch,
                    ClientRelease.version_code.desc(),
                )
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = [_release_item(row) for row in rows]
    lines = _list_lines(
        f"客户端版本记录共 {total} 条，返回 {len(items)} 条（offset={offset}）",
        items,
        lambda item: (
            f"- {item['platform_label']}/{item['arch']} "
            f"{item['version_name']}({item['version_code']})："
            f"{'已上架' if item['is_published'] else '已下架'}，"
            f"{item['file_name']}，{item['created_at']}"
        ),
    )
    return tool_ok(
        "\n".join(lines),
        {
            "items": items,
            "total": total,
            "returned": len(items),
            "offset": offset,
            "has_more": offset + len(items) < total,
        },
        usable=True,
    )


@_ops_handler
async def handle_release_set_published(args: dict[str, Any]) -> dict[str, Any]:
    session = require_session()
    release_id = _str(args.get("release_id"))
    if not release_id:
        raise OpsArgumentError("release_id 不能为空")
    published = _bool(args.get("published"), True)
    release = await session.get(ClientRelease, release_id)
    if release is None:
        raise OpsArgumentError("版本记录不存在")
    release.is_published = published
    await session.commit()
    result = {
        "id": release.id,
        "platform": release.platform,
        "arch": release.arch or "any",
        "version_name": release.version_name,
        "is_published": release.is_published,
    }
    return tool_ok(
        f"版本记录 {release.version_name} 已{'上架' if published else '下架'}",
        result,
        usable=True,
    )


NEW_OPS_TOOLS: tuple[McpToolDefinition, ...] = (
    ops_tool(
        "ops_terminal_app_list",
        "终端应用列表",
        "查询终端应用（App / 工作站分发应用）：slug、支持平台、在架状态、版本记录数和各平台最新版本。",
        "OH运营：复用 terminal_apps 汇总口径，只读。",
        {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按名称/slug/描述搜索"},
                "limit": {"type": "integer", "description": "返回条数，默认 50，最大 200"},
            },
        },
        handle_terminal_app_list,
        read_only=True,
    ),
    ops_tool(
        "ops_terminal_app_upsert",
        "创建或更新终端应用",
        "提供 app_id 时更新终端应用，否则按 name + slug 创建。可设置描述、"
        "长描述、图标 URL、包名、版本说明、支持平台（android/mac/win）和上下架状态。"
        "slug 创建后不可修改。",
        "OH运营：复用 terminal_apps 服务；写操作，不开放清理删除。",
        {
            "type": "object",
            "properties": {
                "app_id": {"type": "string", "description": "更新时必填"},
                "name": {"type": "string", "description": "创建时必填，唯一"},
                "slug": {"type": "string", "description": "创建时必填，小写字母/数字/连字符"},
                "description": {"type": "string"},
                "long_description": {"type": "string"},
                "icon_url": {"type": "string"},
                "package_name": {"type": "string"},
                "version_source_notes": {"type": "string"},
                "supported_platforms": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["android", "mac", "win"]},
                    "description": "支持的操作系统，省略表示全部",
                },
                "is_active": {"type": "boolean", "description": "是否在架"},
            },
        },
        handle_terminal_app_upsert,
        read_only=False,
    ),
    ops_tool(
        "ops_terminal_app_set_active",
        "上架或下架终端应用",
        "按 app_id 切换终端应用的上下架状态（is_active）。下架不影响已有安装包。",
        "OH运营：复用 terminal_apps.update_app；写操作。",
        {
            "type": "object",
            "properties": {
                "app_id": {"type": "string", "description": "终端应用 ID"},
                "is_active": {"type": "boolean", "description": "true 上架 / false 下架"},
            },
            "required": ["app_id"],
        },
        handle_terminal_app_set_active,
        read_only=False,
    ),
    ops_tool(
        "ops_release_list",
        "客户端版本记录列表",
        "按终端应用、平台、架构分页查询客户端安装包版本记录，含版本号、文件名、大小、"
        "SHA-256 和上下架状态，按平台/架构/版本号倒序。",
        "OH运营：查询 ClientRelease 表，只读。",
        {
            "type": "object",
            "properties": {
                "app_id": {"type": "string", "description": "终端应用 ID"},
                "platform": {"type": "string", "description": "平台：android/mac/win"},
                "arch": {"type": "string", "description": "架构：arm64/x64/any"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
                "limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"},
            },
        },
        handle_release_list,
        read_only=True,
    ),
    ops_tool(
        "ops_release_set_published",
        "上下架客户端版本",
        "按 release_id 把某个客户端版本记录设为上架（published=true）或下架（false）。"
        "下架后不计入最新版本。",
        "OH运营：修改 ClientRelease.is_published；写操作。",
        {
            "type": "object",
            "properties": {
                "release_id": {"type": "string", "description": "版本记录 ID"},
                "published": {"type": "boolean", "description": "true 上架 / false 下架"},
            },
            "required": ["release_id"],
        },
        handle_release_set_published,
        read_only=False,
    ),
)
