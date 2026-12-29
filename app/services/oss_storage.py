"""Aliyun OSS storage: key rules, namespace checks and URL generation.

The namespace root is always the internal EndUser UUID, so an object key can
never leave the caller's own directory. All SDK calls are blocking and run in a
worker thread to keep the event loop free.
"""

from __future__ import annotations

import asyncio
import unicodedata
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from urllib.parse import quote, unquote, urlparse

import oss2

from app.core.config import settings


class OssError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def normalize_segment(raw: str, *, label: str, max_len: int = 128) -> str:
    value = unicodedata.normalize("NFKC", unquote(raw or "")).strip().replace("\\", "/")
    if "/" in value or value in ("", ".", ".."):
        raise OssError("INVALID_FILE_NAME", f"{label} 不允许包含路径分隔符或 ..")
    if any(ord(ch) < 32 for ch in value):
        raise OssError("INVALID_FILE_NAME", f"{label} 含控制字符")
    if len(value) > max_len:
        raise OssError("INVALID_FILE_NAME", f"{label} 超过 {max_len} 字符")
    return value


def build_object_key(user_id: str, file_name: str, sub_path: str = "") -> str:
    from app.services.end_user_ids import END_USER_ID_RE

    if not END_USER_ID_RE.fullmatch(user_id):
        raise OssError("IDENTITY_MISMATCH", "user_id 不是合法的 EndUser ID")
    parts = [user_id]
    if sub_path.strip():
        for seg in sub_path.strip().strip("/").split("/"):
            parts.append(normalize_segment(seg, label="sub_path", max_len=64))
    parts.append(normalize_segment(file_name, label="file_name"))
    key = "/".join(parts)
    if len(key) > settings.oss_key_max_chars:
        raise OssError("INVALID_FILE_NAME", "完整 key 超过长度上限")
    return key


def _require_oss_config() -> None:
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
    if not settings.oss_enabled or missing:
        raise OssError(
            "OSS_NOT_CONFIGURED", "服务端未配置 OSS：" + ", ".join(missing or ["OH_OSS_ENABLED"])
        )


class OssStorage:
    def __init__(self) -> None:
        _require_oss_config()
        self.endpoint = settings.oss_endpoint.rstrip("/")
        self.bucket_name = settings.oss_bucket
        auth: oss2.Auth = oss2.Auth(
            settings.oss_access_key_id, settings.oss_access_key_secret
        )
        if settings.oss_security_token:
            auth = oss2.StsAuth(
                settings.oss_access_key_id,
                settings.oss_access_key_secret,
                settings.oss_security_token,
            )
        self.bucket = oss2.Bucket(
            auth,
            self.endpoint,
            self.bucket_name,
            connect_timeout=settings.oss_download_timeout_seconds,
        )

    async def object_exists(self, key: str) -> bool:
        return await asyncio.to_thread(self.bucket.object_exists, key)

    async def namespace_exists(self, user_id: str) -> bool:
        def _list() -> bool:
            result = self.bucket.list_objects(prefix=f"{user_id}/", max_keys=1)
            return bool(result.object_list)

        return await asyncio.to_thread(_list)

    async def put_bytes(self, key: str, data: bytes, content_type: str) -> None:
        await asyncio.to_thread(
            self.bucket.put_object, key, data, headers={"Content-Type": content_type}
        )

    async def delete_keys(self, keys: list[str]) -> int:
        """Batch-delete objects; returns the number of keys requested to delete."""
        targets = [key for key in keys if key]
        if not targets:
            return 0

        def _delete() -> int:
            for start in range(0, len(targets), 1000):
                chunk = targets[start : start + 1000]
                self.bucket.batch_delete_objects(chunk)
            return len(targets)

        return await asyncio.to_thread(_delete)

    async def get_bytes(self, key: str, *, max_bytes: int | None = None) -> bytes:
        def _get() -> bytes:
            head = self.bucket.head_object(key)
            size = int(head.headers.get("Content-Length") or 0)
            if max_bytes is not None and size > max_bytes:
                raise OssError(
                    "OBJECT_TOO_LARGE", f"文件大小 {size} 超过上限 {max_bytes}"
                )
            return self.bucket.get_object(key).read()

        return await asyncio.to_thread(_get)

    async def stat(self, key: str) -> dict:
        head = await asyncio.to_thread(self.bucket.head_object, key)
        return {
            "size": int(head.headers.get("Content-Length") or 0),
            "content_type": str(head.headers.get("Content-Type") or ""),
            "last_modified": str(head.headers.get("Last-Modified") or ""),
            "sha256": str(head.headers.get("x-oss-meta-sha256") or ""),
        }

    async def get_bucket_policy(self) -> str | None:
        def _get() -> str | None:
            try:
                result = self.bucket.get_bucket_policy()
            except oss2.exceptions.NoSuchBucketPolicy:
                return None
            return str(result.policy or "")

        return await asyncio.to_thread(_get)

    async def put_bucket_policy(self, policy: str) -> None:
        await asyncio.to_thread(self.bucket.put_bucket_policy, policy)

    async def delete_bucket_policy(self) -> None:
        def _delete() -> None:
            try:
                self.bucket.delete_bucket_policy()
            except oss2.exceptions.NoSuchBucketPolicy:
                return

        await asyncio.to_thread(_delete)

    def url_for(self, key: str, expires_seconds: int | None = None) -> tuple[str, str | None]:
        encoded = quote(key, safe="/")
        if settings.oss_public_read:
            if settings.oss_public_base_url:
                return f"{settings.oss_public_base_url.rstrip('/')}/{encoded}", None
            parsed = urlparse(self.endpoint)
            return f"{parsed.scheme}://{self.bucket_name}.{parsed.netloc}/{encoded}", None
        expires = max(
            60,
            min(
                int(expires_seconds or settings.oss_signed_url_expires_seconds),
                604800,
            ),
        )
        url = self.bucket.sign_url("GET", key, expires, slash_safe=True)
        expires_at = (datetime.now(UTC) + timedelta(seconds=expires)).isoformat()
        return url, expires_at


@lru_cache
def get_oss_storage() -> OssStorage:
    return OssStorage()
