"""Skill-package (SKILL.md zip) upload policy, safe validation and async checks.

The browser uploads the zip straight to OSS via a signed POST policy; the
backend then pulls it back once to verify integrity and parse the SKILL.md
frontmatter. Validation runs as an in-memory asyncio task so the upload request
returns immediately.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from loguru import logger
from sqlalchemy import or_, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ServiceError
from app.models.skill import Skill
from app.services.oss_storage import OssError, get_oss_storage

MB = 1024 * 1024
MAX_ARCHIVE_BYTES = 25 * MB
MAX_UNCOMPRESSED_TOTAL = 100 * MB
MAX_FILE_BYTES = 10 * MB
MAX_ENTRIES = 500
MAX_RATIO = 200
MAX_SKILL_MD_BYTES = 512 * 1024
MAX_FRONTMATTER_BYTES = 16 * 1024
MAX_DESCRIPTION = 1024

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9._+-]{1,32}$")
_DEVICE_RE = re.compile(
    r"^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", re.IGNORECASE
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# skill_id -> {status, error}; in-memory only, rebuilt by lazy retry after restart.
_TASKS: dict[str, dict[str, str]] = {}


@dataclass
class SkillManifest:
    slug: str
    description: str
    content: str
    display_name: str = ""
    version: str = ""


def _slug_ok(value: str) -> bool:
    return bool(value) and len(value) <= 64 and bool(_SLUG_RE.match(value))


def _version_ok(value: str) -> bool:
    return bool(value) and bool(_VERSION_RE.match(value))


def oss_key_for_upload(upload_id: str) -> str:
    """Object key chosen before the slug is known (slug comes from SKILL.md)."""
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
        raise ServiceError("上传标识无效", 400)
    return f"skills/_uploads/{upload_id}.zip"


def build_upload_policy(*, oss_key: str, sha256: str) -> dict[str, str]:
    """PostObject policy for browser direct upload of a skill zip."""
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

    content_type = "application/zip"
    expires_at = datetime.now(UTC) + timedelta(
        seconds=settings.client_release_upload_policy_seconds
    )
    conditions: list = [
        ["eq", "$key", oss_key],
        ["content-length-range", 1, MAX_ARCHIVE_BYTES],
        ["eq", "$Content-Type", content_type],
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

    parsed = urlparse(settings.oss_endpoint)
    host = f"https://{settings.oss_bucket}.{parsed.netloc}"
    fields = {
        "key": oss_key,
        "policy": policy.decode("ascii"),
        "OSSAccessKeyId": settings.oss_access_key_id,
        "Signature": signature,
        "Content-Type": content_type,
        "x-oss-meta-sha256": sha256,
    }
    if token:
        fields["x-oss-security-token"] = token
    return {"host": host, "fields": fields}


def _check_entry_path(path: str) -> None:
    if len(path) > 512:
        raise ValueError("技能包路径过长")
    parts = path.replace("\\", "/").split("/")
    if path.startswith("/") or "\\" in path or len(parts) > 24:
        raise ValueError("技能包包含非法路径")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError("技能包包含非法路径")
        if _DEVICE_RE.match(part) or part.endswith((".", " ")) or part.lower().endswith(".asar"):
            raise ValueError("技能包包含非法路径")


def normalize_version(raw: str) -> list[int] | None:
    """Parse x.y.z (or x.y) into comparable ints; None when invalid."""
    parts = (raw or "").strip().lstrip("vV").split(".")
    if len(parts) not in (2, 3) or not all(part.isdigit() for part in parts):
        return None
    while len(parts) < 3:
        parts.append("0")
    return [int(part) for part in parts]


def version_gt(candidate: str, current: str) -> bool:
    new = normalize_version(candidate)
    old = normalize_version(current)
    if new is None:
        return False
    if old is None:
        return True
    return tuple(new) > tuple(old)


def _parse_frontmatter(text: str) -> tuple[str, str, str, str]:
    match = re.match(r"^---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)", text)
    if not match:
        raise ValueError("SKILL.md 需要 YAML 头和正文")
    header = match[1]
    if len(header.encode("utf-8")) > MAX_FRONTMATTER_BYTES or not text[match.end():].strip():
        raise ValueError("SKILL.md 需要 YAML 头和正文")
    if "\x00" in text:
        raise ValueError("SKILL.md 含非法字符")
    try:
        import yaml

        data = yaml.safe_load(header)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("SKILL.md YAML 无效") from exc
    if not isinstance(data, dict):
        raise ValueError("SKILL.md YAML 必须是对象")
    name = data.get("name")
    description = data.get("description")
    if not isinstance(name, str) or not _slug_ok(name):
        raise ValueError("SKILL.md name 应为 1–64 位小写字母、数字或连字符分隔的名称")
    if (
        not isinstance(description, str)
        or not description.strip()
        or len(description) > MAX_DESCRIPTION
        or _CONTROL_RE.search(description)
    ):
        raise ValueError("SKILL.md description 应为 1–1024 字符的文本")
    display_name = data.get("displayName") or data.get("title") or data.get("display_name") or ""
    if not isinstance(display_name, str):
        display_name = ""
    display_name = " ".join(display_name.split())[:128]
    version = data.get("version") or ""
    if not isinstance(version, str):
        version = ""
    version = version.strip()[:32]
    return name, " ".join(description.split()), display_name, version


def validate_and_parse(zip_bytes: bytes) -> SkillManifest:
    """Safely parse a SKILL.md zip; raises ValueError with a readable reason."""
    if len(zip_bytes) > MAX_ARCHIVE_BYTES:
        raise ValueError(f"技能包超过 {MAX_ARCHIVE_BYTES // MB}MB")
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("不是有效的 zip 文件") from exc
    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES:
            raise ValueError(f"技能包条目超过 {MAX_ENTRIES}")
        total = 0
        skill_docs: list[str] = []
        for info in entries:
            name = info.filename
            if name.endswith("/"):
                _check_entry_path(name.rstrip("/"))
                continue
            _check_entry_path(name)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError("技能包不允许符号链接")
            if info.flag_bits & 0x1:
                raise ValueError("技能包不允许加密条目")
            if info.compress_type not in (0, 8):
                raise ValueError("不支持的压缩格式")
            size = info.file_size
            total += size
            if size > MAX_FILE_BYTES or total > MAX_UNCOMPRESSED_TOTAL:
                raise ValueError("技能包展开后超过大小上限")
            if info.compress_size and size > MAX_RATIO * info.compress_size:
                raise ValueError("技能包压缩比异常")
            if name == "SKILL.md" or name.endswith("/SKILL.md"):
                skill_docs.append(name)
        if len(skill_docs) != 1:
            raise ValueError("需要唯一的 SKILL.md")
        doc_name = skill_docs[0]
        if doc_name.count("/") > 1:
            raise ValueError("SKILL.md 只能位于根目录或一层目录内")
        info = archive.getinfo(doc_name)
        if info.file_size > MAX_SKILL_MD_BYTES:
            raise ValueError("SKILL.md 超过 512KB")
        try:
            text = archive.read(doc_name).decode("utf-8")
        except (UnicodeDecodeError, RuntimeError) as exc:
            raise ValueError("SKILL.md 不是有效的 UTF-8 文本") from exc
    slug, description, display_name, version = _parse_frontmatter(text)
    return SkillManifest(
        slug=slug,
        description=description,
        content=text,
        display_name=display_name,
        version=version,
    )


async def validate_skill(
    skill_id: str,
    *,
    oss_key: str,
    sha256: str,
    size_bytes: int,
    expected_slug: str | None = None,
    expected_version: str | None = None,
) -> None:
    """Background check: pull the zip back from OSS, verify and parse it.

    When ``expected_slug`` is set this is an update: the package must be a valid
    zip with the same skill id and a strictly higher version than ``expected_version``.
    """
    _TASKS[skill_id] = {"status": "pending", "error": ""}
    try:
        if not oss_key:
            raise ValueError("缺少 OSS 对象")
        storage = get_oss_storage()
        meta = await storage.stat(oss_key)
        actual_size = int(meta.get("size") or 0)
        if size_bytes and actual_size != size_bytes:
            raise ValueError("技能包大小与登记信息不一致")
        stored_sha = str(meta.get("sha256") or "").strip().lower()
        if stored_sha and sha256 and stored_sha != sha256.strip().lower():
            raise ValueError("技能包校验值与登记信息不一致")
        data = await storage.get_bytes(oss_key, max_bytes=MAX_ARCHIVE_BYTES)
        if sha256 and hashlib.sha256(data).hexdigest().lower() != sha256.strip().lower():
            raise ValueError("技能包内容与登记的 sha256 不一致")
        manifest = validate_and_parse(data)
        if expected_slug is not None:
            if manifest.slug != expected_slug:
                raise ValueError(
                    f"技能包标识不一致：需要 {expected_slug}，实际为 {manifest.slug}"
                )
            if not normalize_version(manifest.version):
                raise ValueError("SKILL.md 必须包含有效的 version（x.y.z）")
            if not version_gt(manifest.version, expected_version or ""):
                raise ValueError(
                    f"版本号必须高于当前版本：当前 {expected_version or '无'}，包内为 {manifest.version}"
                )
            await _finish_update(skill_id, manifest=manifest)
            return
        await _finish(
            skill_id,
            status="ready",
            error="",
            slug=manifest.slug,
            description=manifest.description,
            content=manifest.content,
            display_name=manifest.display_name,
            version=manifest.version,
        )
    except (ValueError, ServiceError, OssError) as exc:
        message = str(getattr(exc, "message", exc))[:500]
        if expected_slug is not None:
            await _finish_update_error(skill_id, message)
        else:
            await _finish(skill_id, status="failed", error=message)
    except Exception as exc:  # noqa: BLE001 - never let a background task crash silently
        logger.warning("skill package validation failed: skill_id={} err={}", skill_id, exc)
        if expected_slug is not None:
            await _finish_update_error(skill_id, str(exc)[:500])
        else:
            await _finish(skill_id, status="failed", error=str(exc)[:500])


async def _finish_update_error(skill_id: str, error: str) -> None:
    async with SessionLocal() as session:
        skill = await session.get(Skill, skill_id)
        if skill is not None:
            skill.pending_update = None
            skill.status = "ready"
            skill.status_error = error
            await session.commit()
    _TASKS[skill_id] = {"status": "failed", "error": error}


async def _finish_update(skill_id: str, *, manifest: SkillManifest) -> None:
    async with SessionLocal() as session:
        skill = await session.get(Skill, skill_id)
        if skill is None:
            _TASKS.pop(skill_id, None)
            return
        pending = dict(skill.pending_update or {})
        skill.slug = manifest.slug
        skill.name = manifest.slug
        skill.description = manifest.description[:500]
        skill.content = manifest.content
        if manifest.display_name:
            skill.display_name = manifest.display_name
        skill.version = manifest.version
        skill.oss_key = str(pending.get("oss_key") or skill.oss_key)
        skill.sha256 = str(pending.get("sha256") or skill.sha256)
        skill.size_bytes = int(pending.get("size_bytes") or skill.size_bytes)
        skill.file_name = str(pending.get("file_name") or skill.file_name)
        skill.pending_update = None
        skill.status = "ready"
        skill.status_error = ""
        await session.commit()
    _TASKS[skill_id] = {"status": "ready", "error": ""}


async def _finish(
    skill_id: str,
    *,
    status: str,
    error: str,
    slug: str | None = None,
    description: str | None = None,
    content: str | None = None,
    display_name: str | None = None,
    version: str | None = None,
) -> None:
    async with SessionLocal() as session:
        skill = await session.get(Skill, skill_id)
        if skill is None:
            _TASKS.pop(skill_id, None)
            return
        skill.status = status
        skill.status_error = error
        if slug is not None:
            await _assign_slug(session, skill, slug)
        if description is not None:
            skill.description = description[:500]
        if content is not None:
            skill.content = content
        if display_name:
            await _assign_display_name(session, skill, display_name)
        elif slug and not skill.display_name:
            await _assign_display_name(session, skill, slug)
        if version:
            skill.version = version
        await session.commit()
    _TASKS[skill_id] = {"status": status, "error": error}


async def _assign_display_name(session, skill: Skill, name: str) -> None:
    clean = " ".join(name.split())[:128] or skill.slug or skill.name
    existing = (
        await session.execute(
            select(Skill).where(
                Skill.display_name == clean, Skill.id != skill.id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ValueError(f"技能名已存在：{clean}")
    skill.display_name = clean


async def _assign_slug(session, skill: Skill, slug: str) -> None:
    """Write the parsed slug, retiring stale rows that hold the same id or name.

    A retired row must give up every unique claim (slug/name/display_name),
    otherwise the new row's UPDATE hits a duplicate-key error on oh_skill.
    """
    if skill.slug == slug:
        return
    stale_rows = (
        await session.execute(
            select(Skill).where(
                Skill.id != skill.id,
                or_(Skill.slug == slug, Skill.name == slug),
            )
        )
    ).scalars().all()
    for stale in stale_rows:
        stale.slug = None
        stale.name = f"retired-{stale.id}"
        stale.display_name = None
        stale.is_active = False
    if stale_rows:
        await session.flush()
    skill.slug = slug
    skill.name = slug


def schedule_validation(skill: Skill, *, update: bool = False) -> None:
    """Start (or restart) the background validation for one skill row."""
    task = _TASKS.get(skill.id)
    if task is not None and task.get("status") == "pending":
        return
    _TASKS[skill.id] = {"status": "pending", "error": ""}
    if update:
        pending = dict(skill.pending_update or {})
        asyncio.create_task(
            validate_skill(
                skill.id,
                oss_key=str(pending.get("oss_key") or ""),
                sha256=str(pending.get("sha256") or ""),
                size_bytes=int(pending.get("size_bytes") or 0),
                expected_slug=skill.slug or "",
                expected_version=skill.version or "",
            )
        )
        return
    asyncio.create_task(
        validate_skill(
            skill.id,
            oss_key=skill.oss_key,
            sha256=skill.sha256,
            size_bytes=skill.size_bytes,
        )
    )


def pending_count() -> int:
    return sum(1 for task in list(_TASKS.values()) if task.get("status") == "pending")


def task_status(skill_id: str) -> dict[str, str] | None:
    return _TASKS.get(skill_id)


def clear_task(skill_id: str) -> None:
    _TASKS.pop(skill_id, None)
