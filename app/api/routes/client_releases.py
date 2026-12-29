"""终端管理：客户端（App / 工作站）版本发布与查询。

安装包由浏览器直传 OSS，本模块只签上传凭证并落库，不接收文件本体。
"""

from __future__ import annotations

import secrets
from typing import Annotated, Any

import jwt
from fastapi import APIRouter, Depends, Header, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.deps import Principal, SessionDep, bearer, require_permission
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.security import decode_access_token
from app.core.timeutils import utc_iso
from app.models.client_release import ClientRelease
from app.services import client_releases, terminal_apps
from app.services.auth import AuthService
from app.services.permissions import PermissionService

router = APIRouter(prefix="/client-releases", tags=["client-releases"])

TERMINAL_VIEW = require_permission("terminal:view")
TERMINAL_MANAGE = require_permission("terminal:manage")

PLATFORM_LABELS = {"android": "Android 系统", "mac": "macOS 系统", "win": "Windows 系统"}


async def require_publish_access(
    session: SessionDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
    x_release_token: Annotated[str | None, Header()] = None,
) -> Principal | None:
    """Publishing accepts the dedicated release token or an admin session.

    The token exists so a build agent can publish without an admin login. It
    unlocks only the two publishing endpoints — reading version records and
    unpublishing still require a real admin session.
    """
    expected = settings.release_publish_token
    provided = (x_release_token or "").strip()
    if expected and provided and secrets.compare_digest(provided, expected):
        return None
    if credentials is None or not credentials.credentials:
        raise ServiceError("需要发布令牌（X-Release-Token）或管理员登录", 401)
    try:
        user_id = int(decode_access_token(credentials.credentials))
        user = await AuthService(session).get_user(user_id)
    except (jwt.PyJWTError, ValueError, ServiceError) as exc:
        raise ServiceError("登录已失效，请重新登录", 401) from exc
    service = PermissionService(session)
    principal = Principal(
        user=user,
        permissions=await service.permissions_for(user),
        agent_scope=await service.agent_scope_for(user),
    )
    if not principal.can("terminal:manage"):
        raise ServiceError("无权限执行该操作", 403)
    return principal


PUBLISH_ACCESS = Depends(require_publish_access)


class UploadPolicyRequest(BaseModel):
    platform: str = Field(min_length=1, max_length=16)
    arch: str = Field(default="any", max_length=16)
    version_code: int = Field(ge=1)
    version_name: str = Field(min_length=1, max_length=64)
    file_name: str = Field(min_length=1, max_length=255)
    file_ext: str = Field(min_length=1, max_length=16)
    size_bytes: int = Field(ge=1)
    sha256: str = Field(min_length=64, max_length=64)
    app_id: str = Field(default="", max_length=36)
    app_slug: str = Field(default="", max_length=64)
    file_kind: str = Field(default="full", max_length=8)


class PublishReleaseRequest(UploadPolicyRequest):
    release_notes: str = Field(default="", max_length=20000)
    hot_file_name: str = Field(default="", max_length=255)
    hot_size_bytes: int = Field(default=0, ge=0)
    hot_sha256: str = Field(default="", max_length=64)
    hot_min_base_version_code: int = Field(default=0, ge=0)


def _validate_target(
    platform: str, arch: str, file_ext: str, file_kind: str = "full"
) -> str:
    if file_kind not in ("full", "hot"):
        raise ServiceError(f"不支持的文件类型：{file_kind}", 400)
    if platform not in client_releases.PLATFORMS:
        raise ServiceError(f"不支持的平台：{platform}", 400)
    ext = file_ext.strip().lower().lstrip(".")
    if file_kind == "hot":
        if platform not in client_releases.HOT_PLATFORMS:
            raise ServiceError("仅桌面平台（mac / win）支持热更包", 400)
        if ext not in client_releases.HOT_EXTENSIONS:
            raise ServiceError("热更包只接受 zip 文件", 400)
        return client_releases.normalize_arch(platform, arch)
    allowed = client_releases.PLATFORM_EXTENSIONS[platform]
    if ext not in allowed:
        raise ServiceError(
            f"{PLATFORM_LABELS[platform]} 只接受 {'/'.join(allowed)} 安装包", 400
        )
    return client_releases.normalize_arch(platform, arch)


async def _resolve_app_target(
    session: SessionDep, *, app_id: str = "", app_slug: str = "", platform: str = ""
) -> tuple[str, str]:
    """Resolve optional terminal app target; legacy calls keep app_id empty."""
    from app.services import terminal_apps as apps_service

    if not app_id and not app_slug:
        return "", ""
    if app_id:
        app = await apps_service.get_app(session, app_id)
    else:
        app = await apps_service.get_app_by_slug(session, app_slug)
        if app is None:
            raise ServiceError(f"应用不存在：{app_slug}", 404)
    if not app.is_active:
        raise ServiceError("应用已下架，无法发布版本", 409)
    if platform and platform not in apps_service.supported_platforms_of(app):
        raise ServiceError(
            f"应用「{app.name}」不支持 {PLATFORM_LABELS.get(platform, platform)}", 400
        )
    return app.id, app.slug


def _serialize(
    release: ClientRelease,
    *,
    latest_code: int | None = None,
    app_slug: str = "",
) -> dict[str, Any]:
    download_url = (
        client_releases.app_download_path(app_slug, release.platform, release.arch)
        if app_slug
        else client_releases.download_path(release.platform, release.arch)
    )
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
        "is_latest": latest_code is not None and release.version_code == latest_code,
        "download_url": download_url,
        "hot_file_name": release.hot_file_name,
        "hot_size_bytes": release.hot_size_bytes,
        "hot_sha256": release.hot_sha256,
        "hot_min_base_version_code": release.hot_min_base_version_code,
        "uploaded_by": release.uploaded_by,
        "created_at": utc_iso(release.created_at),
        "updated_at": utc_iso(release.updated_at),
    }


@router.get("/platforms", dependencies=[Depends(TERMINAL_VIEW)])
async def list_platforms(session: SessionDep) -> dict[str, Any]:
    rows = (
        await session.execute(
            select(
                ClientRelease.platform,
                ClientRelease.arch,
                func.count(ClientRelease.id),
                func.max(ClientRelease.version_code),
            ).group_by(ClientRelease.platform, ClientRelease.arch)
        )
    ).all()

    items: list[dict[str, Any]] = []
    for platform, arch, count, latest_code in rows:
        release = await client_releases.latest_release(
            session, platform=platform, arch=arch, published_only=False
        )
        items.append(
            {
                "platform": platform,
                "platform_label": PLATFORM_LABELS.get(platform, platform),
                "arch": arch or "any",
                "release_count": int(count or 0),
                "latest": _serialize(release, latest_code=latest_code)
                if release is not None
                else None,
            }
        )
    items.sort(key=lambda item: (item["platform"], item["arch"]))
    return {"items": items}


@router.get("/releases", dependencies=[Depends(TERMINAL_VIEW)])
async def list_releases(
    session: SessionDep,
    app_id: str = Query("", description="应用过滤"),
    platform: str = Query("", description="平台过滤"),
    arch: str = Query("", description="架构过滤"),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    filters: list[Any] = []
    app_slug = ""
    if app_id:
        app = await terminal_apps.get_app(session, app_id)
        filters.append(ClientRelease.app_id == app.id)
        app_slug = app.slug
    if platform:
        filters.append(ClientRelease.platform == platform)
    if arch:
        filters.append(ClientRelease.arch == client_releases.normalize_arch(platform, arch))

    total = (
        await session.execute(
            select(func.count(ClientRelease.id)).where(*filters) if filters
            else select(func.count(ClientRelease.id))
        )
    ).scalar_one()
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
    return {"items": [_serialize(row, app_slug=app_slug) for row in rows], "total": int(total)}


@router.post("/upload-policy", dependencies=[PUBLISH_ACCESS])
async def create_upload_policy(
    payload: UploadPolicyRequest, session: SessionDep
) -> dict[str, Any]:
    arch = _validate_target(
        payload.platform, payload.arch, payload.file_ext, payload.file_kind
    )
    if payload.size_bytes > settings.client_release_max_bytes:
        raise ServiceError("安装包超过大小上限", 400)
    app_id, app_slug = await _resolve_app_target(
        session, app_id=payload.app_id, app_slug=payload.app_slug,
        platform=payload.platform,
    )
    latest = await client_releases.latest_version_code(
        session, platform=payload.platform, arch=arch, app_id=app_id if app_id else None
    )
    if latest is not None and payload.version_code < latest:
        raise ServiceError(f"版本号不能低于当前最新版本（{latest}）", 409)

    ext = payload.file_ext.lower().lstrip(".")
    if payload.file_kind == "hot":
        oss_key = client_releases.build_hot_oss_key(
            platform=payload.platform,
            arch=arch,
            version_code=payload.version_code,
            sha256=payload.sha256,
            file_name=payload.file_name,
            app_slug=app_slug,
        )
    else:
        oss_key = client_releases.build_oss_key(
            platform=payload.platform,
            arch=arch,
            version_code=payload.version_code,
            sha256=payload.sha256,
            file_name=payload.file_name,
            file_ext=ext,
            app_slug=app_slug,
        )
    policy = client_releases.build_upload_policy(
        oss_key=oss_key,
        content_type=client_releases.content_type_for(ext),
        disposition=client_releases.content_disposition(payload.file_name),
        sha256=payload.sha256,
        size_bytes=payload.size_bytes,
    )
    return {
        "host": policy["host"],
        "fields": policy["fields"],
        "oss_key": oss_key,
        "latest_version_code": latest,
    }


@router.post("/releases", dependencies=[PUBLISH_ACCESS])
async def publish_release(
    payload: PublishReleaseRequest,
    session: SessionDep,
    principal: Annotated[Principal | None, Depends(require_publish_access)],
) -> dict[str, Any]:
    arch = _validate_target(payload.platform, payload.arch, payload.file_ext)
    if payload.size_bytes > settings.client_release_max_bytes:
        raise ServiceError("安装包超过大小上限", 400)
    if payload.hot_file_name:
        if payload.hot_size_bytes <= 0 or len(payload.hot_sha256) != 64:
            raise ServiceError("热更包缺少大小或校验值", 400)
        if not payload.hot_file_name.lower().endswith(".zip"):
            raise ServiceError("热更包只接受 zip 文件", 400)
    app_id, app_slug = await _resolve_app_target(
        session, app_id=payload.app_id, app_slug=payload.app_slug,
        platform=payload.platform,
    )
    release = await client_releases.publish_release(
        session,
        platform=payload.platform,
        arch=arch,
        version_code=payload.version_code,
        version_name=payload.version_name,
        release_notes=payload.release_notes,
        file_name=payload.file_name,
        file_ext=payload.file_ext.lower().lstrip("."),
        size_bytes=payload.size_bytes,
        sha256=payload.sha256,
        uploaded_by=principal.user.id if principal is not None else None,
        app_id=app_id,
        app_slug=app_slug,
        hot_file_name=payload.hot_file_name,
        hot_size_bytes=payload.hot_size_bytes,
        hot_sha256=payload.hot_sha256,
        hot_min_base_version_code=payload.hot_min_base_version_code,
    )
    return _serialize(release, app_slug=app_slug)


@router.delete("/releases/{release_id}", dependencies=[Depends(TERMINAL_MANAGE)])
async def unpublish_release(release_id: str, session: SessionDep) -> dict[str, Any]:
    release = await session.get(ClientRelease, release_id)
    if release is None:
        raise ServiceError("版本记录不存在", 404)
    release.is_published = False
    await session.commit()
    return {"id": release.id, "is_published": False}


@router.post("/releases/{release_id}/publish", dependencies=[Depends(TERMINAL_MANAGE)])
async def republish_release(release_id: str, session: SessionDep) -> dict[str, Any]:
    release = await session.get(ClientRelease, release_id)
    if release is None:
        raise ServiceError("版本记录不存在", 404)
    release.is_published = True
    await session.commit()
    return {"id": release.id, "is_published": True}
