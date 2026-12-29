"""终端应用：应用 CRUD、图标上传、清理与平台汇总。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import CurrentPrincipal, SessionDep, require_permission
from app.core.timeutils import utc_iso
from app.models.client_release import ClientRelease
from app.models.terminal_app import TerminalApp
from app.services import client_releases, terminal_apps

router = APIRouter(prefix="/terminal-apps", tags=["terminal-apps"])

TERMINAL_VIEW = require_permission("terminal:view")
TERMINAL_MANAGE = require_permission("terminal:manage")

PLATFORM_LABELS = {"android": "Android 系统", "mac": "macOS 系统", "win": "Windows 系统"}


class TerminalAppPayload(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    slug: str = Field(min_length=2, max_length=64)
    description: str = Field(default="", max_length=500)
    long_description: str = Field(default="", max_length=20000)
    icon_url: str = Field(default="", max_length=512)
    package_name: str = Field(default="", max_length=255)
    version_source_notes: str = Field(default="", max_length=500)
    supported_platforms: list[str] | None = None
    is_active: bool = True


class TerminalAppUpdatePayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    long_description: str | None = Field(default=None, max_length=20000)
    icon_url: str | None = Field(default=None, max_length=512)
    package_name: str | None = Field(default=None, max_length=255)
    version_source_notes: str | None = Field(default=None, max_length=500)
    supported_platforms: list[str] | None = None
    is_active: bool | None = None


def _serialize_release(release: ClientRelease, slug: str) -> dict[str, Any]:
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
        "content_type": release.content_type,
        "is_published": release.is_published,
        "download_url": client_releases.app_download_path(slug, release.platform, release.arch),
        "uploaded_by": release.uploaded_by,
        "created_at": utc_iso(release.created_at),
        "updated_at": utc_iso(release.updated_at),
    }


def _serialize_app(
    app: TerminalApp, summary: dict[str, Any] | None = None
) -> dict[str, Any]:
    summary = summary or {"count": 0, "platforms": []}
    supported = terminal_apps.supported_platforms_of(app)
    download_urls: dict[str, dict[str, str]] = {}
    for platform in supported:
        arches = ("any",) if platform == "android" else ("arm64", "x64", "any")
        download_urls[platform] = {
            arch: client_releases.app_download_path(app.slug, platform, arch)
            for arch in arches
        }
    return {
        "id": app.id,
        "name": app.name,
        "slug": app.slug,
        "description": app.description,
        "long_description": app.long_description,
        "icon_url": app.icon_url,
        "icon_display_url": terminal_apps.icon_display_url(app),
        "package_name": app.package_name,
        "version_source_notes": app.version_source_notes,
        "supported_platforms": supported,
        "is_active": app.is_active,
        "created_by": app.created_by,
        "created_at": utc_iso(app.created_at),
        "updated_at": utc_iso(app.updated_at),
        "download_urls": download_urls,
        "release_count": summary["count"],
        "latest_by_platform": {
            f"{item['platform']}:{item['arch']}": _serialize_release(item["latest"], app.slug)
            for item in summary["platforms"]
        },
    }


@router.get("", dependencies=[Depends(TERMINAL_VIEW)])
async def list_terminal_apps(session: SessionDep) -> dict[str, Any]:
    rows = (
        (await session.execute(select(TerminalApp).order_by(TerminalApp.created_at.desc())))
        .scalars()
        .all()
    )
    summary = await terminal_apps.summarize_releases(session, [row.id for row in rows])
    return {
        "items": [
            _serialize_app(row, summary.get(row.id, {"count": 0, "platforms": []}))
            for row in rows
        ]
    }


@router.post("", dependencies=[Depends(TERMINAL_MANAGE)])
async def create_terminal_app(
    payload: TerminalAppPayload, session: SessionDep, principal: CurrentPrincipal
) -> dict[str, Any]:
    app = await terminal_apps.create_app(
        session,
        name=payload.name,
        slug=payload.slug,
        description=payload.description,
        long_description=payload.long_description,
        icon_url=payload.icon_url,
        package_name=payload.package_name,
        version_source_notes=payload.version_source_notes,
        supported_platforms=payload.supported_platforms,
        is_active=payload.is_active,
        created_by=principal.user.id if principal.user else None,
    )
    return _serialize_app(app)


@router.get("/{app_id}", dependencies=[Depends(TERMINAL_VIEW)])
async def get_terminal_app(app_id: str, session: SessionDep) -> dict[str, Any]:
    app = await terminal_apps.get_app(session, app_id)
    summary = await terminal_apps.summarize_releases(session, [app.id])
    data = _serialize_app(app, summary.get(app.id))
    data["platforms"] = [
        {
            "platform": item["platform"],
            "platform_label": PLATFORM_LABELS.get(item["platform"], item["platform"]),
            "arch": item["arch"],
            "release_count": item["release_count"],
            "latest": _serialize_release(item["latest"], app.slug),
        }
        for item in summary.get(app.id, {"platforms": []})["platforms"]
        if item["platform"] in terminal_apps.supported_platforms_of(app)
    ]
    return data


@router.put("/{app_id}", dependencies=[Depends(TERMINAL_MANAGE)])
async def update_terminal_app(
    app_id: str, payload: TerminalAppUpdatePayload, session: SessionDep
) -> dict[str, Any]:
    app = await terminal_apps.get_app(session, app_id)
    app = await terminal_apps.update_app(
        session,
        app,
        name=payload.name,
        description=payload.description,
        long_description=payload.long_description,
        icon_url=payload.icon_url,
        package_name=payload.package_name,
        version_source_notes=payload.version_source_notes,
        supported_platforms=payload.supported_platforms,
        is_active=payload.is_active,
    )
    summary = await terminal_apps.summarize_releases(session, [app.id])
    return _serialize_app(app, summary.get(app.id))


@router.post("/{app_id}/icon", dependencies=[Depends(TERMINAL_MANAGE)])
async def upload_terminal_app_icon(
    app_id: str, session: SessionDep, file: UploadFile = File(...)
) -> dict[str, Any]:
    app = await terminal_apps.get_app(session, app_id)
    content = await file.read()
    app = await terminal_apps.upload_icon(
        session, app, file_name=file.filename or "", content=content
    )
    summary = await terminal_apps.summarize_releases(session, [app.id])
    return _serialize_app(app, summary.get(app.id))


@router.delete("/{app_id}/icon", dependencies=[Depends(TERMINAL_MANAGE)])
async def delete_terminal_app_icon(app_id: str, session: SessionDep) -> dict[str, Any]:
    app = await terminal_apps.get_app(session, app_id)
    app = await terminal_apps.remove_icon(session, app)
    summary = await terminal_apps.summarize_releases(session, [app.id])
    return _serialize_app(app, summary.get(app.id))


@router.delete("/{app_id}", dependencies=[Depends(TERMINAL_MANAGE)])
async def cleanup_terminal_app(
    app_id: str, session: SessionDep, confirm: bool = False
) -> dict[str, Any]:
    if not confirm:
        from app.core.errors import ServiceError

        raise ServiceError("清理会永久删除应用数据与 OSS 安装包，请确认后操作", 400)
    app = await terminal_apps.get_app(session, app_id)
    if app.is_active:
        from app.core.errors import ServiceError

        raise ServiceError(
            '当前应用状态为"在架" 如果需要清理当前应用,请先下架应用', 409
        )
    result = await terminal_apps.delete_app_and_data(session, app)
    return {"id": app_id, **result}
