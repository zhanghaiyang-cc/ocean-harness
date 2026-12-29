"""Public client-release endpoints: update checks and the fixed download link.

None of these require an API key: update checks must work before login, and the
download link is a stable short URL that 302s to a signed OSS URL.
"""

from __future__ import annotations

from fastapi import APIRouter, Path, Query
from fastapi.responses import RedirectResponse

from app.api.deps import SessionDep
from app.api.open.schemas import OpenClientRelease, OpenHotUpdate
from app.core.errors import ServiceError
from app.models.client_release import ClientRelease
from app.services import client_releases, terminal_apps

router = APIRouter(tags=["Health"])

_PUBLIC_OPENAPI = {"x-requires-agent": False, "x-requires-role": False, "security": []}


def _hot_payload(release: ClientRelease, platform: str, arch: str) -> OpenHotUpdate | None:
    if not release.hot_oss_key:
        return None
    return OpenHotUpdate(
        file_name=release.hot_file_name,
        size_bytes=release.hot_size_bytes,
        sha256=release.hot_sha256,
        download_url=client_releases.hot_download_path(platform, arch),
        min_base_version_code=release.hot_min_base_version_code,
    )


def _to_response(release: ClientRelease | None, platform: str, arch: str) -> OpenClientRelease:
    if release is None:
        return OpenClientRelease(available=False, platform=platform, arch=arch or "any")
    return OpenClientRelease(
        available=True,
        platform=release.platform,
        arch=release.arch or "any",
        version_code=release.version_code,
        version_name=release.version_name,
        release_notes=release.release_notes,
        file_name=release.file_name,
        size_bytes=release.size_bytes,
        sha256=release.sha256,
        download_url=client_releases.download_path(release.platform, release.arch),
        published_at=release.updated_at,
        hot_update=_hot_payload(release, platform, arch),
    )


async def _latest_for(
    session: SessionDep, platform: str, arch: str
) -> OpenClientRelease:
    arch_value = client_releases.normalize_arch(platform, arch)
    app_ids = await client_releases.legacy_release_app_ids(session)
    if app_ids is None:
        return OpenClientRelease(available=False, platform=platform, arch=arch_value or "any")
    release = await client_releases.latest_release(
        session, platform=platform, arch=arch_value, app_ids=app_ids
    )
    if release is None and arch_value:
        # Fall back to an architecture-independent package when this arch has none.
        release = await client_releases.latest_release(
            session, platform=platform, arch="", app_ids=app_ids
        )
    return _to_response(release, platform, arch_value)


@router.get(
    "/app/latest",
    response_model=OpenClientRelease,
    operation_id="openGetLatestAppRelease",
    summary="查询最新 Android App 版本（无需 API Key）",
    description=(
        "供 App「检查更新」使用：返回最新 APK 的版本号、更新内容与固定下载地址。"
        "尚未发布任何版本时返回 available=false，而不是报错。"
    ),
    openapi_extra=_PUBLIC_OPENAPI,
)
async def get_latest_app_release(
    session: SessionDep,
    arch: str = Query("any", description="架构；APK 与架构无关，固定传 any"),
) -> OpenClientRelease:
    return await _latest_for(session, "android", arch)


@router.get(
    "/workstation/latest",
    response_model=OpenClientRelease,
    operation_id="openGetLatestWorkstationRelease",
    summary="查询最新工作站版本（无需 API Key）",
    description=(
        "供工作站「检查更新」使用：按 arch（arm64 / x64）返回对应安装包；"
        "该架构没有专属包时回退到通用包。尚未发布任何版本时返回 available=false。"
    ),
    openapi_extra=_PUBLIC_OPENAPI,
)
async def get_latest_workstation_release(
    session: SessionDep,
    arch: str = Query("any", description="架构：arm64 / x64 / any"),
) -> OpenClientRelease:
    return await _latest_for(session, "mac", arch)


@router.get(
    "/download/{platform}/{arch}/latest",
    operation_id="openDownloadLatestClient",
    summary="下载最新客户端安装包（无需 API Key）",
    description=(
        "固定下载地址：302 跳转到 OSS 签名链接，地址本身永久不变。"
        "客户端必须跟随重定向。"
    ),
    openapi_extra=_PUBLIC_OPENAPI,
    responses={302: {"description": "跳转到 OSS 签名链接"}, 404: {"description": "暂无已发布版本"}},
)
async def download_latest_client(
    session: SessionDep,
    platform: str = Path(description="平台：android / mac / win"),
    arch: str = Path(description="架构：any / arm64 / x64"),
) -> RedirectResponse:
    if platform not in client_releases.PLATFORMS:
        raise ServiceError(f"不支持的平台：{platform}", 404)
    arch_value = client_releases.normalize_arch(platform, arch)
    app_ids = await client_releases.legacy_release_app_ids(session)
    if app_ids is None:
        raise ServiceError("暂无已发布的安装包", 404)
    release = await client_releases.latest_release(
        session, platform=platform, arch=arch_value, app_ids=app_ids
    )
    if release is None:
        raise ServiceError("暂无已发布的安装包", 404)
    return RedirectResponse(
        client_releases.signed_download_url(release), status_code=302
    )


@router.get(
    "/download/{platform}/{arch}/hot/latest",
    operation_id="openDownloadLatestHotUpdate",
    summary="下载最新客户端热更包（无需 API Key）",
    description=(
        "固定下载地址：302 跳转到热更 zip 的 OSS 签名链接。"
        "最新版本没有热更包时返回 404，客户端应回退下载完整安装包。"
    ),
    openapi_extra=_PUBLIC_OPENAPI,
    responses={302: {"description": "跳转到 OSS 签名链接"}, 404: {"description": "暂无已发布的热更包"}},
)
async def download_latest_hot_update(
    session: SessionDep,
    platform: str = Path(description="平台：mac / win"),
    arch: str = Path(description="架构：any / arm64 / x64"),
) -> RedirectResponse:
    if platform not in client_releases.PLATFORMS:
        raise ServiceError(f"不支持的平台：{platform}", 404)
    arch_value = client_releases.normalize_arch(platform, arch)
    app_ids = await client_releases.legacy_release_app_ids(session)
    if app_ids is None:
        raise ServiceError("暂无已发布的安装包", 404)
    release = await client_releases.latest_release(
        session, platform=platform, arch=arch_value, app_ids=app_ids
    )
    if release is None and arch_value:
        release = await client_releases.latest_release(
            session, platform=platform, arch="", app_ids=app_ids
        )
    if release is None or not release.hot_oss_key:
        raise ServiceError("暂无已发布的热更包", 404)
    return RedirectResponse(
        client_releases.signed_hot_download_url(release), status_code=302
    )


@router.get(
    "/download/apps/{slug}/{platform}/{arch}/latest",
    operation_id="openDownloadLatestTerminalApp",
    summary="下载终端应用最新安装包（无需 API Key）",
    description=(
        "按应用 slug + 平台 + 架构固定下载地址：302 跳转到 OSS 签名链接。"
        "应用下架或没有已发布版本时返回 404。"
    ),
    openapi_extra=_PUBLIC_OPENAPI,
    responses={302: {"description": "跳转到 OSS 签名链接"}, 404: {"description": "应用不可用或暂无已发布版本"}},
)
async def download_latest_terminal_app(
    session: SessionDep,
    slug: str = Path(description="应用唯一标识 slug"),
    platform: str = Path(description="平台：android / mac / win"),
    arch: str = Path(description="架构：any / arm64 / x64"),
) -> RedirectResponse:
    app = await terminal_apps.get_app_by_slug(session, slug)
    if app is None or not app.is_active:
        raise ServiceError("应用不存在或已下架", 404)
    if platform not in client_releases.PLATFORMS:
        raise ServiceError(f"不支持的平台：{platform}", 404)
    if platform not in terminal_apps.supported_platforms_of(app):
        raise ServiceError("该应用不支持此操作系统", 404)
    arch_value = client_releases.normalize_arch(platform, arch)
    release = await client_releases.latest_release(
        session, platform=platform, arch=arch_value, app_id=app.id
    )
    if release is None:
        raise ServiceError("暂无已发布的安装包", 404)
    return RedirectResponse(
        client_releases.signed_download_url(release), status_code=302
    )


@router.get(
    "/apps/{slug}/{platform}/latest",
    response_model=OpenClientRelease,
    operation_id="openGetLatestTerminalAppRelease",
    summary="查询终端应用最新版本（无需 API Key）",
    description=(
        "按应用 slug + 平台查询最新版本信息；应用下架或不存在时 available=false。"
        "arch 可选（mac/win 默认 any，按具体架构查不到时回退通用包）。"
    ),
    openapi_extra=_PUBLIC_OPENAPI,
)
async def get_latest_terminal_app_release(
    session: SessionDep,
    slug: str = Path(description="应用唯一标识 slug"),
    platform: str = Path(description="平台：android / mac / win"),
    arch: str = Query("any", description="架构：arm64 / x64 / any"),
) -> OpenClientRelease:
    app = await terminal_apps.get_app_by_slug(session, slug)
    arch_value = client_releases.normalize_arch(platform, arch)
    if (
        app is None
        or not app.is_active
        or platform not in terminal_apps.supported_platforms_of(app)
    ):
        return OpenClientRelease(available=False, platform=platform, arch=arch_value or "any")
    release = await client_releases.latest_release(
        session, platform=platform, arch=arch_value, app_id=app.id
    )
    if release is None and arch_value:
        release = await client_releases.latest_release(
            session, platform=platform, arch="", app_id=app.id
        )
    if release is None:
        return OpenClientRelease(available=False, platform=platform, arch=arch_value or "any")
    response = _to_response(release, platform, arch_value)
    response.download_url = client_releases.app_download_path(
        app.slug, release.platform, release.arch
    )
    # Hot updates are a workstation-only feature served by the legacy route.
    response.hot_update = None
    return response
