"""Terminal apps: distributable apps with per-platform installer releases."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ServiceError
from app.models.client_release import ClientRelease
from app.models.terminal_app import TerminalApp
from app.services.audit import current_actor, record_change
from app.services.oss_storage import get_oss_storage

DEFAULT_APP_SLUG = "haiyu"
ALL_PLATFORMS = ("android", "mac", "win")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
ICON_EXTENSIONS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                   ".webp": "image/webp", ".svg": "image/svg+xml"}
ICON_MAX_BYTES = 1024 * 1024
ICON_KEY_PREFIX = "terminal-app-icons"


def normalize_slug(raw: str) -> str:
    slug = (raw or "").strip().lower()
    if not SLUG_RE.fullmatch(slug):
        raise ServiceError(
            "应用标识只能包含小写字母、数字和连字符，长度 2-63，且以字母或数字开头", 400
        )
    return slug


def normalize_supported_platforms(raw: list[str] | None) -> list[str]:
    """Validate and order supported platforms; None/empty falls back to all."""
    if raw is None:
        return list(ALL_PLATFORMS)
    values = [str(item).strip().lower() for item in raw if str(item).strip()]
    invalid = [item for item in values if item not in ALL_PLATFORMS]
    if invalid:
        raise ServiceError(f"不支持的操作系统：{', '.join(invalid)}", 400)
    if not values:
        raise ServiceError("至少选择一个支持的操作系统", 400)
    return [platform for platform in ALL_PLATFORMS if platform in set(values)]


def supported_platforms_of(app: TerminalApp) -> list[str]:
    stored = getattr(app, "supported_platforms", None)
    if not stored:
        return list(ALL_PLATFORMS)
    return [platform for platform in ALL_PLATFORMS if platform in set(stored)]


async def get_app(session: AsyncSession, app_id: str) -> TerminalApp:
    app = await session.get(TerminalApp, app_id)
    if app is None:
        raise ServiceError("应用不存在", 404)
    return app


async def get_app_by_slug(session: AsyncSession, slug: str) -> TerminalApp | None:
    stmt = select(TerminalApp).where(TerminalApp.slug == slug.strip().lower())
    return (await session.execute(stmt)).scalars().first()


async def default_app(session: AsyncSession) -> TerminalApp | None:
    return await get_app_by_slug(session, DEFAULT_APP_SLUG)


async def ensure_unique(
    session: AsyncSession,
    *,
    name: str | None,
    slug: str | None,
    exclude_id: str | None = None,
) -> None:
    if name is not None:
        stmt = select(TerminalApp).where(TerminalApp.name == name)
        if exclude_id:
            stmt = stmt.where(TerminalApp.id != exclude_id)
        if (await session.execute(stmt)).scalars().first() is not None:
            raise ServiceError(f"应用名已存在：{name}", 409)
    if slug is not None:
        stmt = select(TerminalApp).where(TerminalApp.slug == slug)
        if exclude_id:
            stmt = stmt.where(TerminalApp.id != exclude_id)
        if (await session.execute(stmt)).scalars().first() is not None:
            raise ServiceError(f"应用标识已存在：{slug}", 409)


async def create_app(
    session: AsyncSession,
    *,
    name: str,
    slug: str,
    description: str = "",
    long_description: str = "",
    icon_url: str = "",
    package_name: str = "",
    version_source_notes: str = "",
    supported_platforms: list[str] | None = None,
    is_active: bool = True,
    created_by: int | None = None,
) -> TerminalApp:
    clean_name = name.strip()
    if not clean_name:
        raise ServiceError("应用名不能为空", 400)
    clean_slug = normalize_slug(slug)
    await ensure_unique(session, name=clean_name, slug=clean_slug)
    platforms = normalize_supported_platforms(supported_platforms)
    app = TerminalApp(
        name=clean_name,
        slug=clean_slug,
        description=description.strip(),
        long_description=long_description.strip(),
        icon_url=icon_url.strip(),
        package_name=package_name.strip(),
        version_source_notes=version_source_notes.strip(),
        supported_platforms=platforms,
        is_active=is_active,
        created_by=created_by,
    )
    session.add(app)
    await session.commit()
    await session.refresh(app)
    return app


async def update_app(
    session: AsyncSession,
    app: TerminalApp,
    *,
    name: str | None = None,
    description: str | None = None,
    long_description: str | None = None,
    icon_url: str | None = None,
    package_name: str | None = None,
    version_source_notes: str | None = None,
    supported_platforms: list[str] | None = None,
    is_active: bool | None = None,
) -> TerminalApp:
    if name is not None:
        clean_name = name.strip()
        if not clean_name:
            raise ServiceError("应用名不能为空", 400)
        await ensure_unique(session, name=clean_name, slug=None, exclude_id=app.id)
        app.name = clean_name
    if description is not None:
        app.description = description.strip()
    if long_description is not None:
        app.long_description = long_description.strip()
    if icon_url is not None:
        app.icon_url = icon_url.strip()
    if package_name is not None:
        app.package_name = package_name.strip()
    if version_source_notes is not None:
        app.version_source_notes = version_source_notes.strip()
    if supported_platforms is not None:
        app.supported_platforms = normalize_supported_platforms(supported_platforms)
    if is_active is not None:
        app.is_active = is_active
    await session.commit()
    await session.refresh(app)
    return app


def icon_display_url(app: TerminalApp) -> str:
    if app.icon_oss_key:
        try:
            url, _ = get_oss_storage().url_for(app.icon_oss_key)
            return url
        except Exception:  # noqa: BLE001 - OSS not configured fallback
            return app.icon_url or ""
    return app.icon_url or ""


async def upload_icon(
    session: AsyncSession, app: TerminalApp, *, file_name: str, content: bytes
) -> TerminalApp:
    ext = "." + file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
    if ext not in ICON_EXTENSIONS:
        raise ServiceError("图标只支持 png / jpg / webp / svg", 400)
    if not content:
        raise ServiceError("图标文件为空", 400)
    if len(content) > ICON_MAX_BYTES:
        raise ServiceError("图标不能超过 1MB", 400)
    old_key = app.icon_oss_key
    new_key = f"{ICON_KEY_PREFIX}/{app.slug}/{app.id[:8]}-{len(content)}{ext}"
    storage = get_oss_storage()
    await storage.put_bytes(new_key, content, ICON_EXTENSIONS[ext])
    app.icon_oss_key = new_key
    app.icon_url = ""
    await session.commit()
    if old_key and old_key != new_key:
        try:
            await storage.delete_keys([old_key])
        except Exception:  # noqa: BLE001 - old icon cleanup is best-effort
            pass
    await session.refresh(app)
    return app


async def remove_icon(session: AsyncSession, app: TerminalApp) -> TerminalApp:
    old_key = app.icon_oss_key
    app.icon_oss_key = ""
    app.icon_url = ""
    await session.commit()
    if old_key:
        try:
            await get_oss_storage().delete_keys([old_key])
        except Exception:  # noqa: BLE001
            pass
    await session.refresh(app)
    return app


async def delete_app_and_data(session: AsyncSession, app: TerminalApp) -> dict[str, int]:
    """Permanently delete all release rows, OSS installers/icons and the app."""
    releases = (
        (
            await session.execute(
                select(ClientRelease).where(ClientRelease.app_id == app.id)
            )
        )
        .scalars()
        .all()
    )
    keys = [release.oss_key for release in releases if release.oss_key]
    if app.icon_oss_key:
        keys.append(app.icon_oss_key)
    deleted_objects = 0
    if keys:
        storage = get_oss_storage()
        try:
            deleted_objects = await storage.delete_keys(keys)
        except Exception as exc:  # noqa: BLE001 - keep DB rows intact on OSS failure
            raise ServiceError(f"清理 OSS 安装包失败：{exc}", 502) from exc
    await record_change(
        session,
        actor=current_actor(),
        action="bulk_delete",
        resource_type="ClientRelease",
        resource_id=app.id,
        label=app.name,
        changes={"count": {"old": 0, "new": len(releases)}},
        source="bulk",
    )
    await session.execute(delete(ClientRelease).where(ClientRelease.app_id == app.id))
    await session.delete(app)
    await session.commit()
    return {"deleted_releases": len(releases), "deleted_objects": deleted_objects}


async def summarize_releases(
    session: AsyncSession, app_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Per-app platform summary: counts and latest release per platform/arch."""
    if not app_ids:
        return {}
    rows = (
        (
            await session.execute(
                select(ClientRelease).where(ClientRelease.app_id.in_(app_ids))
            )
        )
        .scalars()
        .all()
    )
    summary: dict[str, dict[str, Any]] = {
        app_id: {"count": 0, "platforms": []} for app_id in app_ids
    }
    grouped: dict[tuple[str, str, str], list[ClientRelease]] = {}
    for row in rows:
        summary[row.app_id]["count"] += 1
        grouped.setdefault((row.app_id, row.platform, row.arch), []).append(row)
    for (app_id, platform, arch), items in grouped.items():
        items.sort(key=lambda item: item.version_code, reverse=True)
        summary[app_id]["platforms"].append(
            {
                "platform": platform,
                "arch": arch or "any",
                "release_count": len(items),
                "latest": items[0],
            }
        )
    for entry in summary.values():
        entry["platforms"].sort(key=lambda item: (item["platform"], item["arch"]))
    return summary
