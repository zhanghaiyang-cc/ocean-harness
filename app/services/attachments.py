"""Chat attachments: validation, OSS keys and signed-URL rendering."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from loguru import logger

from app.core.config import settings
from app.core.errors import ServiceError
from app.schemas import ChatAttachmentOut, MessageOut
from app.services.oss_storage import (
    OssError,
    build_object_key,
    get_oss_storage,
    normalize_segment,
)

ALLOWED: dict[str, tuple[str, str]] = {
    "png": ("image/png", "image"),
    "jpg": ("image/jpeg", "image"),
    "jpeg": ("image/jpeg", "image"),
    "webp": ("image/webp", "image"),
    "gif": ("image/gif", "image"),
    "pdf": ("application/pdf", "file"),
    "docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "file",
    ),
    "xlsx": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "file",
    ),
    "csv": ("text/csv; charset=utf-8", "file"),
    "txt": ("text/plain; charset=utf-8", "file"),
    "md": ("text/markdown; charset=utf-8", "file"),
    "json": ("application/json", "file"),
}
IMAGE_EXT = {"png", "jpg", "jpeg", "webp", "gif"}
TEXT_EXT = {"csv", "txt", "md", "json"}
OFFICE_EXT = {"docx", "xlsx"}
MAX_NAME_CHARS = 128

_MAGIC_EXTS = (
    ("png", b"\x89PNG\r\n\x1a\n"),
    ("jpg", b"\xff\xd8\xff"),
    ("gif", (b"GIF87a", b"GIF89a")),
    ("pdf", b"%PDF-"),
)
_ZIP_MAGIC = b"PK\x03\x04"
_WEBP_RIFF = b"RIFF"


def allowed_extensions() -> set[str]:
    configured = settings.chat_attachment_allowed_extensions or ""
    items = {item.strip().lower() for item in configured.split(",") if item.strip()}
    return (items or set(ALLOWED)) & set(ALLOWED)


def _suffix(name: str) -> str:
    value = (name or "").strip()
    if "." not in value:
        return ""
    return value.rsplit(".", 1)[-1].lower()


def _magic_ext(data: bytes) -> str:
    for ext, magic in _MAGIC_EXTS:
        if isinstance(magic, tuple):
            if data.startswith(magic):
                return ext
        elif data.startswith(magic):
            return ext
    if data.startswith(_WEBP_RIFF) and data[8:12] == b"WEBP":
        return "webp"
    return ""


def guess_ext(name: str, data: bytes) -> str:
    ext = _suffix(name)
    if ext == "jpeg":
        ext = "jpg"
    if ext:
        if ext not in allowed_extensions():
            raise ServiceError(f"不支持的文件类型：{ext}", 400)
        return ext
    guessed = _magic_ext(data)
    if not guessed:
        if data.startswith(_ZIP_MAGIC):
            raise ServiceError("Office 文件请保留 .docx/.xlsx 扩展名", 400)
        raise ServiceError("无法识别文件类型，请保留文件扩展名", 400)
    if guessed not in allowed_extensions():
        raise ServiceError(f"不支持的文件类型：{guessed}", 400)
    return guessed


def validate_bytes(ext: str, data: bytes) -> None:
    if not data:
        raise ServiceError("文件内容为空", 400)
    if len(data) > settings.chat_attachment_max_bytes:
        raise ServiceError("文件超过大小上限", 400)
    if ext in IMAGE_EXT or ext == "pdf":
        if _magic_ext(data) != ext:
            raise ServiceError("文件内容与扩展名不匹配", 400)
        return
    if ext in OFFICE_EXT:
        if not data.startswith(_ZIP_MAGIC):
            raise ServiceError("文件内容与扩展名不匹配", 400)
        return
    if ext in TEXT_EXT:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ServiceError("文本文件必须是 UTF-8 编码", 400) from exc
        if "\x00" in text:
            raise ServiceError("文件内容与扩展名不匹配", 400)


def build_upload_key(end_user_id: str, name: str, ext: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    safe = normalize_segment(name, label="file_name", max_len=MAX_NAME_CHARS)
    if not safe.lower().endswith("." + ext):
        safe = f"{safe}.{ext}"
    return build_object_key(
        end_user_id, f"{stamp}-{uuid4().hex[:8]}-{safe}", sub_path="uploads"
    )


async def store_upload(*, end_user_id: str, name: str, data: bytes) -> dict:
    ext = guess_ext(name, data)
    validate_bytes(ext, data)
    try:
        safe_name = normalize_segment(name, label="file_name", max_len=MAX_NAME_CHARS)
        key = build_upload_key(end_user_id, safe_name, ext)
        storage = get_oss_storage()
    except OssError as exc:
        raise ServiceError(exc.message, 400) from exc
    content_type, kind = ALLOWED[ext]
    try:
        await storage.put_bytes(key, data, content_type)
    except OssError as exc:
        raise ServiceError(exc.message, 503) from exc
    return {
        "key": key,
        "name": safe_name,
        "size": len(data),
        "content_type": content_type,
        "kind": kind,
    }


def _sign_expires_seconds() -> int:
    return min(
        int(settings.chat_attachment_url_expires_seconds),
        int(settings.oss_signed_url_expires_seconds),
    )


def sign(meta: dict) -> dict:
    key = str(meta.get("key") or "")
    try:
        url, expires_at = get_oss_storage().url_for(
            key, expires_seconds=_sign_expires_seconds()
        )
    except OssError as exc:
        raise ServiceError(exc.message, 503) from exc
    return {**meta, "url": url, "expires_at": expires_at}


def sign_many(items: list[dict]) -> list[dict]:
    signed: list[dict] = []
    for item in items:
        try:
            signed.append(sign(dict(item)))
        except Exception as exc:  # noqa: BLE001 - one bad key must not fail history
            logger.warning(
                "[attachments] sign failed key={} err={}",
                str(item.get("key") or "")[:200],
                str(exc)[:200],
            )
            signed.append({**item, "url": "", "expires_at": None})
    return signed


async def read_meta(end_user_id: str, items: list[dict]) -> list[dict]:
    if not items:
        return []
    if len(items) > settings.chat_attachment_max_per_message:
        raise ServiceError(
            f"单条消息最多 {settings.chat_attachment_max_per_message} 个附件", 400
        )
    try:
        storage = get_oss_storage()
    except OssError as exc:
        raise ServiceError(exc.message, 503) from exc
    prefix = f"{end_user_id}/uploads/"
    result: list[dict] = []
    for item in items:
        key = str(item.get("key") or "").strip()
        if (
            not key.startswith(prefix)
            or ".." in key.split("/")
            or len(key) > settings.oss_key_max_chars
        ):
            raise ServiceError("附件不属于当前用户", 400)
        if not await storage.object_exists(key):
            raise ServiceError("附件不存在或已失效", 400)
        stat = await storage.stat(key)
        ext = _suffix(key)
        content_type = stat.get("content_type") or ALLOWED.get(
            ext, ("application/octet-stream", "file")
        )[0]
        result.append(
            {
                "key": key,
                "name": str(item.get("name") or key.rsplit("/", 1)[-1])[:MAX_NAME_CHARS],
                "size": int(stat.get("size") or 0),
                "content_type": content_type,
                "kind": "image" if ext in IMAGE_EXT else "file",
            }
        )
    return result


def _vision_lines(vision: dict) -> list[str]:
    lines: list[str] = []
    summary = str(vision.get("summary") or "").strip()
    if summary:
        lines.append(f"  视觉理解：{summary}")
    entities = vision.get("entities")
    if isinstance(entities, dict) and entities:
        pairs = "；".join(f"{k}={v}" for k, v in entities.items())
        lines.append(f"  图中关键信息：{pairs}")
    visible_text = str(vision.get("visible_text") or "").strip()
    if visible_text:
        lines.append(f"  图中文字：{visible_text}")
    uncertain = [str(item).strip() for item in vision.get("uncertain") or [] if str(item).strip()]
    if uncertain:
        lines.append(f"  不确定：{'；'.join(uncertain)}")
    cross_note = str(vision.get("cross_note") or "").strip()
    if cross_note:
        lines.append(f"  多图说明：{cross_note}")
    return lines


def as_prompt_block(items: list[dict]) -> str:
    lines = ["【附件】"]
    for item in items:
        name = str(item.get("name") or "附件")
        content_type = str(item.get("content_type") or "")
        lines.append(f"- {name}（{content_type}）：{item.get('url') or '（URL 不可用）'}")
        lines.append(f"  key：{item.get('key') or ''}")
        vision = item.get("vision")
        if isinstance(vision, dict):
            lines.extend(_vision_lines(vision))
    return "\n".join(lines)


def vision_evidence(items: list[dict]) -> str:
    """Vision summaries only, for prompts that do not need attachment metadata."""

    blocks: list[str] = []
    index = 0
    for item in items:
        vision = item.get("vision")
        if not isinstance(vision, dict):
            continue
        index += 1
        name = str(item.get("name") or f"图片{index}")
        lines = _vision_lines(vision)
        if lines:
            blocks.append(f"- {name}\n" + "\n".join(lines))
    return "\n".join(blocks)[:2000]


def sign_message_out(message: MessageOut) -> MessageOut:
    raw = list(message.attachments or [])
    if not raw:
        return message.model_copy(update={"attachments": []})
    return message.model_copy(
        update={"attachments": [ChatAttachmentOut(**a) for a in sign_many(raw)]}
    )
