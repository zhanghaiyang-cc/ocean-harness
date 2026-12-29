"""Image extraction, storage and signed URLs for multimodal knowledge bases."""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import io
import json
import re
import shutil
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pypdf
from PIL import Image

from app.core.config import settings

IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
_MIME_BY_FORMAT = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}
_ASSET_PATH = "/api/kb-assets/"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_SIGNATURE_CHARS = 32


@dataclass(frozen=True)
class RawImage:
    data: bytes
    ext: str
    mime: str
    width: int
    height: int
    page: int | None
    seq: int
    source: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def _skip(stats: dict[str, Any], reason: str) -> None:
    stats["skipped"] = int(stats.get("skipped") or 0) + 1
    reasons = stats.setdefault("skip_reasons", {})
    reasons[reason] = int(reasons.get(reason) or 0) + 1


def _decode_image(
    data: bytes,
    *,
    page: int | None,
    seq: int,
    source: str,
    stats: dict[str, Any],
) -> RawImage | None:
    stats["detected"] = int(stats.get("detected") or 0) + 1
    if not data:
        _skip(stats, "empty")
        return None
    if len(data) > settings.kb_image_max_bytes:
        _skip(stats, "too_large")
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            fmt = str(image.format or "").upper()
            width, height = image.size
    except Exception:  # noqa: BLE001 - vendor images are untrusted input
        _skip(stats, "decode_failed")
        return None
    if fmt not in _MIME_BY_FORMAT:
        _skip(stats, f"unsupported:{fmt.lower() or 'unknown'}")
        return None
    if min(width, height) < max(1, int(settings.kb_image_min_edge)):
        _skip(stats, "too_small")
        return None
    ext, mime = _MIME_BY_FORMAT[fmt]
    return RawImage(
        data=data,
        ext=ext,
        mime=mime,
        width=width,
        height=height,
        page=page,
        seq=seq,
        source=source,
    )


def _zip_media(data: bytes, prefix: str) -> list[tuple[str, bytes]]:
    items: list[tuple[str, bytes]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in sorted(archive.namelist()):
                if not name.startswith(prefix) or name.endswith("/"):
                    continue
                items.append((name, archive.read(name)))
    except Exception:  # noqa: BLE001 - malformed office files are user data
        return []
    return items


def extract_images(file_name: str, data: bytes) -> tuple[list[RawImage], dict[str, Any]]:
    """Extract usable images from a document or a standalone image upload."""

    ext = Path(file_name or "").suffix.lower().lstrip(".")
    stats: dict[str, Any] = {"detected": 0, "usable": 0, "skipped": 0, "skip_reasons": {}}
    extracted: list[RawImage] = []

    if ext in IMAGE_EXTENSIONS:
        image = _decode_image(data, page=None, seq=1, source=file_name, stats=stats)
        if image is not None:
            extracted.append(image)
    elif ext == "pdf":
        try:
            reader = pypdf.PdfReader(io.BytesIO(data))
            for page_index, page in enumerate(reader.pages, start=1):
                for image_index, image_file in enumerate(page.images, start=1):
                    payload = getattr(image_file, "data", b"")
                    image = _decode_image(
                        payload or b"",
                        page=page_index,
                        seq=image_index,
                        source=f"page-{page_index}",
                        stats=stats,
                    )
                    if image is not None:
                        extracted.append(image)
        except Exception:  # noqa: BLE001
            pass
    elif ext == "docx":
        for index, (name, payload) in enumerate(_zip_media(data, "word/media/"), start=1):
            image = _decode_image(
                payload, page=None, seq=index, source=name.split("/")[-1], stats=stats
            )
            if image is not None:
                extracted.append(image)
    elif ext == "xlsx":
        for index, (name, payload) in enumerate(_zip_media(data, "xl/media/"), start=1):
            image = _decode_image(
                payload, page=None, seq=index, source=name.split("/")[-1], stats=stats
            )
            if image is not None:
                extracted.append(image)

    deduped: list[RawImage] = []
    seen: set[str] = set()
    for image in extracted:
        if len(deduped) >= max(1, int(settings.kb_max_images_per_file)):
            _skip(stats, "over_limit")
            break
        digest = image.sha256
        if digest in seen:
            _skip(stats, "duplicate")
            continue
        seen.add(digest)
        deduped.append(image)
    stats["usable"] = len(deduped)
    return deduped, stats


def _file_dir(kb_id: str, file_id: str) -> Path:
    return Path(settings.kb_storage_dir) / kb_id / file_id


def save_images(kb_id: str, file_id: str, images: list[RawImage]) -> list[dict[str, Any]]:
    directory = _file_dir(kb_id, file_id) / "images"
    directory.mkdir(parents=True, exist_ok=True)
    saved: list[dict[str, Any]] = []
    for index, image in enumerate(images, start=1):
        image_id = image.sha256[:16]
        name = f"{image_id}.{image.ext}"
        (directory / name).write_bytes(image.data)
        saved.append(
            {
                "image_id": image_id,
                "file_name": name,
                "mime": image.mime,
                "width": image.width,
                "height": image.height,
                "size_bytes": len(image.data),
                "page": image.page,
                "seq": index,
                "source": image.source,
                "rel_path": f"{kb_id}/{file_id}/images/{name}",
            }
        )
    return saved


def manifest_path(kb_id: str, file_id: str) -> str:
    return f"{kb_id}/{file_id}/manifest.json.gz"


def write_manifest(kb_id: str, file_id: str, payload: dict[str, Any]) -> str:
    rel = manifest_path(kb_id, file_id)
    path = Path(settings.kb_storage_dir) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    return rel


def read_manifest(kb_id: str, file_id: str) -> dict[str, Any] | None:
    path = Path(settings.kb_storage_dir) / manifest_path(kb_id, file_id)
    if not path.exists():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def delete_file_assets(kb_id: str, file_id: str) -> None:
    shutil.rmtree(_file_dir(kb_id, file_id), ignore_errors=True)


def _secret() -> bytes:
    return (settings.secret_key or settings.jwt_secret).encode("utf-8")


def _sign(payload: str) -> str:
    return hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[
        :_SIGNATURE_CHARS
    ]


def sign_image_token(
    *, kb_id: str, file_id: str, image_id: str, ext: str, expires_at: int | None = None
) -> str:
    exp = int(expires_at or (time.time() + max(60, settings.kb_asset_url_expires_seconds)))
    payload = f"{kb_id}:{file_id}:{image_id}:{ext}:{exp}"
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode().rstrip("=")
    return f"{encoded}.{_sign(payload)}"


def verify_image_token(token: str) -> dict[str, str] | None:
    raw, _, signature = (token or "").partition(".")
    if not raw or not signature:
        return None
    try:
        padded = raw + "=" * (-len(raw) % 4)
        payload = base64.urlsafe_b64decode(padded.encode()).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if not hmac.compare_digest(_sign(payload), signature):
        return None
    parts = payload.split(":")
    if len(parts) != 5:
        return None
    kb_id, file_id, image_id, ext, exp = parts
    if not all(_TOKEN_RE.match(item) for item in (kb_id, file_id, image_id)):
        return None
    if ext not in {"png", "jpg", "webp"}:
        return None
    try:
        if int(exp) < int(time.time()):
            return None
    except ValueError:
        return None
    return {"kb_id": kb_id, "file_id": file_id, "image_id": image_id, "ext": ext}


def image_path(kb_id: str, file_id: str, image_id: str, ext: str) -> Path | None:
    path = _file_dir(kb_id, file_id) / "images" / f"{image_id}.{ext}"
    try:
        resolved = path.resolve()
        root = Path(settings.kb_storage_dir).resolve()
    except OSError:
        return None
    if root not in resolved.parents:
        return None
    return resolved if resolved.is_file() else None


def image_mime(ext: str) -> str:
    return {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}.get(
        ext, "application/octet-stream"
    )


def public_image_url(
    *, kb_id: str, file_id: str, image_id: str, ext: str
) -> str:
    token = sign_image_token(
        kb_id=kb_id, file_id=file_id, image_id=image_id, ext=ext
    )
    base = (settings.kb_asset_public_base_url or "").rstrip("/")
    if not base and settings.open_api_base_url:
        # open_api_base_url usually already includes /open/v1; strip it because
        # the asset route lives under the admin /api prefix instead.
        base = settings.open_api_base_url.rstrip("/")
        for suffix in ("/open/v1", "/open"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
    return f"{base}{_ASSET_PATH}{token}" if base else f"{_ASSET_PATH}{token}"