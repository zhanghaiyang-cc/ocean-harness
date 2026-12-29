"""Client release (App APK / workstation installer) publication service.

Packages live on OSS; this module owns the version table, the object key
layout, and the browser direct-upload policy signing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ServiceError
from app.models.client_release import ClientRelease
from app.services.oss_storage import get_oss_storage, normalize_segment

PLATFORMS = ("android", "mac", "win")
ARCHES = ("any", "arm64", "x64")
EXTENSIONS = ("apk", "dmg", "exe")
HOT_EXTENSIONS = ("zip",)
# Hot updates replace only the app's own code (`out/`); desktop platforms only.
HOT_PLATFORMS = ("mac", "win")

# Android packages are architecture independent; mac/win ship per-arch builds.
PLATFORM_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "android": ("apk",),
    "mac": ("dmg",),
    "win": ("exe",),
}

CONTENT_TYPES: dict[str, str] = {
    # 阿里云 OSS 默认域名禁止公开分发 APK（ApkDownloadForbidden）：对象名以 .apk
    # 结尾、或 Content-Type 为 apk MIME 都会被拦。故 APK 统一以 octet-stream 存储，
    # 对象名追加 .1 后缀绕开拦截；客户端下载后按 file_name 自行命名，不依赖 URL 后缀。
    "apk": "application/octet-stream",
    "dmg": "application/x-apple-diskimage",
    "exe": "application/vnd.microsoft.portable-executable",
    "zip": "application/zip",
}

APK_OSS_SUFFIX = ".1"

KEY_PREFIX = "client-releases"
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def normalize_arch(platform: str, arch: str) -> str:
    """`any`/empty collapses to ""; android is always architecture independent."""
    value = (arch or "").strip().lower()
    if platform == "android" or value in ("", "any"):
        return ""
    if value not in ARCHES:
        raise ServiceError(f"不支持的架构：{arch}", 400)
    return value


def arch_segment(arch: str) -> str:
    return arch or "any"


def semver_to_code(version_name: str) -> int:
    match = SEMVER_RE.fullmatch(version_name.strip())
    if match is None:
        raise ServiceError("版本号必须是 x.y.z 形式", 400)
    major, minor, patch = (int(part) for part in match.groups())
    return major * 10000 + minor * 100 + patch


def content_type_for(ext: str) -> str:
    return CONTENT_TYPES.get(ext, "application/octet-stream")


def stored_file_name(file_name: str, file_ext: str) -> str:
    """OSS 上的对象名：APK 追加 .1，绕开阿里云「禁止用默认域名分发 APK」。"""
    ext = file_ext.strip().lower().lstrip(".")
    return f"{file_name}{APK_OSS_SUFFIX}" if ext == "apk" else file_name


def build_oss_key(
    *,
    platform: str,
    arch: str,
    version_code: int,
    sha256: str,
    file_name: str,
    file_ext: str,
    app_slug: str = "",
) -> str:
    safe_name = normalize_segment(
        stored_file_name(file_name, file_ext), label="file_name"
    )
    parts = [KEY_PREFIX]
    if app_slug:
        parts.append(normalize_segment(app_slug, label="app_slug"))
    parts.extend(
        [
            normalize_segment(platform, label="platform"),
            normalize_segment(arch_segment(arch), label="arch"),
            str(int(version_code)),
            f"{sha256[:8]}-{safe_name}",
        ]
    )
    return "/".join(parts)


def download_path(platform: str, arch: str) -> str:
    return f"/open/v1/download/{platform}/{arch_segment(arch)}/latest"


def hot_download_path(platform: str, arch: str) -> str:
    return f"/open/v1/download/{platform}/{arch_segment(arch)}/hot/latest"


def app_download_path(slug: str, platform: str, arch: str) -> str:
    return f"/open/v1/download/apps/{slug}/{platform}/{arch_segment(arch)}/latest"


def build_hot_oss_key(
    *,
    platform: str,
    arch: str,
    version_code: int,
    sha256: str,
    file_name: str,
    app_slug: str = "",
) -> str:
    safe_name = normalize_segment(file_name, label="file_name")
    parts = [KEY_PREFIX]
    if app_slug:
        parts.append(normalize_segment(app_slug, label="app_slug"))
    parts.extend(
        [
            normalize_segment(platform, label="platform"),
            normalize_segment(arch_segment(arch), label="arch"),
            str(int(version_code)),
            "hot",
            f"{sha256[:8]}-{safe_name}",
        ]
    )
    return "/".join(parts)


async def legacy_release_app_ids(session: AsyncSession) -> list[str] | None:
    """App ids visible to the legacy (pre-terminal-app) public endpoints.

    Returns ``None`` when the default app is down (legacy endpoints report
    unavailable), otherwise the default app id plus '' for unbackfilled rows.
    """
    from app.models.terminal_app import TerminalApp
    from app.services.terminal_apps import DEFAULT_APP_SLUG

    default = (
        await session.execute(
            select(TerminalApp).where(TerminalApp.slug == DEFAULT_APP_SLUG)
        )
    ).scalars().first()
    if default is None:
        return [""]
    if not default.is_active:
        return None
    return [default.id, ""]


async def latest_release(
    session: AsyncSession,
    *,
    platform: str,
    arch: str,
    app_id: str | None = None,
    app_ids: list[str] | None = None,
    published_only: bool = True,
) -> ClientRelease | None:
    stmt = select(ClientRelease).where(
        ClientRelease.platform == platform, ClientRelease.arch == arch
    )
    if app_ids is not None:
        stmt = stmt.where(ClientRelease.app_id.in_(app_ids))
    elif app_id is not None:
        stmt = stmt.where(ClientRelease.app_id == app_id)
    if published_only:
        stmt = stmt.where(ClientRelease.is_published.is_(True))
    stmt = stmt.order_by(ClientRelease.version_code.desc()).limit(1)
    return (await session.execute(stmt)).scalars().first()


async def latest_version_code(
    session: AsyncSession, *, platform: str, arch: str, app_id: str | None = None
) -> int | None:
    stmt = select(func.max(ClientRelease.version_code)).where(
        ClientRelease.platform == platform, ClientRelease.arch == arch
    )
    if app_id is not None:
        stmt = stmt.where(ClientRelease.app_id == app_id)
    return (await session.execute(stmt)).scalar_one_or_none()


def signed_download_url(release: ClientRelease) -> str:
    storage = get_oss_storage()
    url, _expires_at = storage.url_for(
        release.oss_key, expires_seconds=settings.client_release_download_url_seconds
    )
    return url


def signed_hot_download_url(release: ClientRelease) -> str:
    storage = get_oss_storage()
    url, _expires_at = storage.url_for(
        release.hot_oss_key, expires_seconds=settings.client_release_download_url_seconds
    )
    return url


def _oss_host() -> str:
    parsed = urlparse(settings.oss_endpoint)
    return f"https://{settings.oss_bucket}.{parsed.netloc}"


def build_upload_policy(
    *,
    oss_key: str,
    content_type: str,
    disposition: str,
    sha256: str,
    size_bytes: int,
) -> dict[str, str]:
    """PostObject policy for browser direct upload.

    oss2 2.19.1 exposes neither ``Bucket.post_policy`` nor ``Auth.sign``, so the
    policy document and its HMAC-SHA1 signature are built here.
    """
    if not settings.oss_enabled:
        raise ServiceError("服务端未配置 OSS", 503)
    missing = [
        name
        for name, value in (
            ("OH_OSS_ENDPOINT", settings.oss_endpoint),
            ("OH_OSS_BUCKET", settings.oss_bucket),
            ("OH_OSS_ACCESS_KEY_ID", settings.oss_access_key_id),
            ("OH_OSS_ACCESS_KEY_SECRET", settings.oss_access_key_secret),
        )
        if not str(value or "").strip()
    ]
    if missing:
        raise ServiceError("服务端未配置 OSS：" + ", ".join(missing), 503)

    expires_at = datetime.now(UTC) + timedelta(
        seconds=settings.client_release_upload_policy_seconds
    )
    conditions: list = [
        ["eq", "$key", oss_key],
        ["content-length-range", 1, settings.client_release_max_bytes],
        ["eq", "$Content-Type", content_type],
        ["eq", "$Content-Disposition", disposition],
        ["eq", "$x-oss-meta-sha256", sha256],
    ]
    token = str(settings.oss_security_token or "").strip()
    if token:
        conditions.append(["eq", "$x-oss-security-token", token])
    document = {
        "expiration": expires_at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "conditions": conditions,
    }
    policy = base64.b64encode(
        json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    signature = base64.b64encode(
        hmac.new(
            settings.oss_access_key_secret.encode("utf-8"), policy, hashlib.sha1
        ).digest()
    ).decode("ascii")

    fields = {
        "key": oss_key,
        "policy": policy.decode("ascii"),
        "OSSAccessKeyId": settings.oss_access_key_id,
        "Signature": signature,
        "Content-Type": content_type,
        "Content-Disposition": disposition,
        "x-oss-meta-sha256": sha256,
    }
    if token:
        fields["x-oss-security-token"] = token
    return {"host": _oss_host(), "fields": fields}


def content_disposition(file_name: str) -> str:
    """下载响应头：filename 也不能以 .apk 结尾，否则阿里云同样拦截。"""
    ascii_name = re.sub(r'[^\x20-\x7e]|["\\]', "_", file_name)
    if ascii_name.lower().endswith(".apk"):
        ascii_name = f"{ascii_name}{APK_OSS_SUFFIX}"
    return f'attachment; filename="{ascii_name}"'


async def verify_uploaded_object(
    *, oss_key: str, size_bytes: int, sha256: str
) -> None:
    storage = get_oss_storage()
    if not await storage.object_exists(oss_key):
        raise ServiceError("安装包尚未上传到 OSS，请重新上传", 409)
    meta = await storage.stat(oss_key)
    if int(meta.get("size") or 0) != int(size_bytes):
        raise ServiceError("安装包大小与登记信息不一致，请重新上传", 409)
    stored = str(meta.get("sha256") or "").strip().lower()
    if stored and stored != sha256.strip().lower():
        raise ServiceError("安装包校验值与登记信息不一致，请重新上传", 409)


async def publish_release(
    session: AsyncSession,
    *,
    platform: str,
    arch: str,
    version_code: int,
    version_name: str,
    release_notes: str,
    file_name: str,
    file_ext: str,
    size_bytes: int,
    sha256: str,
    uploaded_by: int | None,
    app_id: str = "",
    app_slug: str = "",
    hot_file_name: str = "",
    hot_size_bytes: int = 0,
    hot_sha256: str = "",
    hot_min_base_version_code: int = 0,
) -> ClientRelease:
    arch_value = normalize_arch(platform, arch)
    if hot_file_name:
        if platform not in HOT_PLATFORMS:
            raise ServiceError("仅桌面平台（mac / win）支持热更包", 400)
        if hot_min_base_version_code < 1:
            raise ServiceError("热更包必须声明最低兼容基础版本", 400)
        if hot_min_base_version_code > version_code:
            raise ServiceError("热更包最低兼容基础版本不能高于当前版本", 400)
    current = await latest_version_code(
        session, platform=platform, arch=arch_value, app_id=app_id
    )
    if current is not None and version_code < current:
        raise ServiceError(f"版本号不能低于当前最新版本（{current}）", 409)

    oss_key = build_oss_key(
        platform=platform,
        arch=arch_value,
        version_code=version_code,
        sha256=sha256,
        file_name=file_name,
        file_ext=file_ext,
        app_slug=app_slug,
    )
    await verify_uploaded_object(
        oss_key=oss_key, size_bytes=size_bytes, sha256=sha256
    )
    hot_oss_key = ""
    if hot_file_name:
        hot_oss_key = build_hot_oss_key(
            platform=platform,
            arch=arch_value,
            version_code=version_code,
            sha256=hot_sha256,
            file_name=hot_file_name,
            app_slug=app_slug,
        )
        await verify_uploaded_object(
            oss_key=hot_oss_key, size_bytes=hot_size_bytes, sha256=hot_sha256
        )

    existing = (
        await session.execute(
            select(ClientRelease).where(
                ClientRelease.app_id == app_id,
                ClientRelease.platform == platform,
                ClientRelease.arch == arch_value,
                ClientRelease.version_code == version_code,
            )
        )
    ).scalars().first()

    release = existing or ClientRelease(
        app_id=app_id, platform=platform, arch=arch_value, version_code=version_code
    )
    release.app_id = app_id
    release.version_name = version_name
    release.release_notes = release_notes
    release.file_name = file_name
    release.file_ext = file_ext
    release.size_bytes = size_bytes
    release.sha256 = sha256
    release.oss_key = oss_key
    release.content_type = content_type_for(file_ext)
    release.is_published = True
    release.uploaded_by = uploaded_by
    # Re-publishing a version without a hot package drops the old one so a stale
    # zip can never be paired with a newer installer.
    release.hot_file_name = hot_file_name
    release.hot_size_bytes = hot_size_bytes if hot_file_name else 0
    release.hot_sha256 = hot_sha256 if hot_file_name else ""
    release.hot_oss_key = hot_oss_key
    release.hot_min_base_version_code = hot_min_base_version_code if hot_file_name else 0
    if existing is None:
        session.add(release)
    await session.commit()
    await session.refresh(release)
    return release
