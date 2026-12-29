"""Process-internal MCP tools that read and write files in the user's OSS space.

Identity is never taken from the model: the executor injects the current
EndUser UUID and each handler re-checks it against the request context, so an
object key can never point outside the caller's own namespace.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import math
import os
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

import httpx
from docx import Document
from loguru import logger
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from app.core.config import settings
from app.core.errors import ServiceError
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition
from app.mcp.runtime import current_actor
from app.mcp.webfetch_engine import BlockedTargetError, ensure_public_url
from app.services.knowledge import extract_document_text
from app.services.oss_storage import OssError, build_object_key, get_oss_storage

FORMAT_EXT = {
    "json": ".json",
    "txt": ".txt",
    "md": ".md",
    "csv": ".csv",
    "docx": ".docx",
    "xlsx": ".xlsx",
    "png": ".png",
    "jpg": ".jpg",
    "jpeg": ".jpeg",
    "webp": ".webp",
    "gif": ".gif",
}
TEXT_FORMATS = {"json", "txt", "md", "csv"}
IMAGE_FORMATS = {"png", "jpg", "jpeg", "webp", "gif"}
MIME = {
    "json": "application/json",
    "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}

IMAGE_MAGIC = {
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "gif": (b"GIF87a", b"GIF89a"),
    "webp": (b"RIFF",),  # 还需校验第 8-12 字节为 WEBP
}

MAX_TABLE_ROWS = 10000
MAX_TABLE_COLS = 512
MAX_CSV_CELL_CHARS = 4096
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")
ORDERED_ITEM_RE = re.compile(r"^\d+\. ")
MAX_UNIQUE_ATTEMPTS = 10


def resolve_actor_user_id(args: dict) -> str:
    actor = current_actor()
    if actor is None or not actor.user_id:
        raise OssError("IDENTITY_MISSING", "缺少当前用户身份：本工具只能在带用户会话的对话中调用")
    provided = str(args.get("user_id") or "").strip()
    if provided and provided != actor.user_id:
        raise OssError("IDENTITY_MISMATCH", "user_id 与当前会话不一致，已拒绝")
    return actor.user_id


def resolve_format(file_name: str, raw_format: str) -> str:
    ext = os.path.splitext(file_name)[1].lower().lstrip(".")
    fmt = (raw_format or ext).lower().strip()
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in FORMAT_EXT:
        raise OssError("UNSUPPORTED_FORMAT", f"不支持的文件格式：{fmt}")
    inferred = "jpg" if ext == "jpeg" else ext
    if ext and inferred != fmt:
        raise OssError("UNSUPPORTED_FORMAT", f"扩展名 .{ext} 与 format={fmt} 不一致")
    return fmt


def ensure_ext(file_name: str, fmt: str) -> str:
    ext = os.path.splitext(file_name)[1]
    if ext:
        return file_name
    return f"{file_name}{FORMAT_EXT[fmt]}"


def resolve_read_key(user_id: str, args: dict) -> str:
    raw_key = str(args.get("key") or "").strip()
    file_name = str(args.get("file_name") or "").strip()
    if raw_key and file_name:
        raise OssError("INVALID_FILE_NAME", "key 与 file_name 只能二选一")
    if raw_key:
        key = unicodedata.normalize("NFKC", unquote(raw_key)).strip()
        if key.startswith("/") or "\\" in key:
            raise OssError("INVALID_FILE_NAME", "key 不能以 / 开头或包含反斜杠")
        segments = key.split("/")
        if any(seg in ("", ".", "..") for seg in segments):
            raise OssError("INVALID_FILE_NAME", "key 含非法路径段")
        if any(ord(ch) < 32 for ch in key) or len(key) > settings.oss_key_max_chars:
            raise OssError("INVALID_FILE_NAME", "key 非法或超长")
        if not key.startswith(f"{user_id}/"):
            raise OssError("KEY_OUT_OF_SCOPE", "只能读取当前用户目录下的文件")
        return key
    if file_name:
        return build_object_key(user_id, file_name, str(args.get("sub_path") or ""))
    raise OssError("CONTENT_MISSING", "请提供 key 或 file_name")


def render_text(fmt: str, content: str) -> bytes:
    if fmt == "json":
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise OssError("CONTENT_INVALID", f"JSON 解析失败：{exc.msg}") from exc
        return json.dumps(parsed, ensure_ascii=False, indent=2).encode("utf-8")
    if fmt == "csv":
        return _render_csv(content)
    return content.encode("utf-8")


def _render_csv(content: str) -> bytes:
    rows = list(csv.reader(io.StringIO(content)))
    if len(rows) > MAX_TABLE_ROWS:
        raise OssError("CONTENT_TOO_LARGE", f"CSV 超过 {MAX_TABLE_ROWS} 行")
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    for row in rows:
        if len(row) > MAX_TABLE_COLS:
            raise OssError("CONTENT_TOO_LARGE", f"CSV 超过 {MAX_TABLE_COLS} 列")
        cells = []
        for cell in row:
            if len(cell) > MAX_CSV_CELL_CHARS:
                raise OssError("CONTENT_TOO_LARGE", f"CSV 单元格超过 {MAX_CSV_CELL_CHARS} 字符")
            value = cell.lstrip()
            if value.startswith(CSV_FORMULA_PREFIXES):
                value = "'" + value
            cells.append(value)
        writer.writerow(cells)
    return buffer.getvalue().encode("utf-8")


def render_docx(content: str) -> bytes:
    document = Document()
    for line in content.splitlines():
        if line.startswith("### "):
            document.add_heading(line[4:], level=3)
        elif line.startswith("## "):
            document.add_heading(line[3:], level=2)
        elif line.startswith("# "):
            document.add_heading(line[2:], level=1)
        elif line.startswith(("- ", "* ")):
            document.add_paragraph(line[2:], style="List Bullet")
        elif ORDERED_ITEM_RE.match(line):
            document.add_paragraph(ORDERED_ITEM_RE.sub("", line, count=1), style="List Number")
        elif not line.strip():
            document.add_paragraph("")
        else:
            document.add_paragraph(line)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _normalize_cell(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise OssError("CONTENT_INVALID", "xlsx 单元格不允许 NaN 或 inf")
        return value
    raise OssError("CONTENT_INVALID", "xlsx 单元格只允许 string/number/boolean/null")


def render_xlsx(rows: Any, content: str, sheet_name: str) -> bytes:
    data = rows if rows not in (None, []) else None
    if data is None:
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise OssError("CONTENT_INVALID", f"xlsx content 不是合法 JSON：{exc.msg}") from exc
    if not isinstance(data, list) or not all(isinstance(row, list) for row in data):
        raise OssError("CONTENT_INVALID", "xlsx 需要二维数组（list[list]）")
    if len(data) > MAX_TABLE_ROWS:
        raise OssError("CONTENT_TOO_LARGE", f"xlsx 超过 {MAX_TABLE_ROWS} 行")

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = (sheet_name or "Sheet1")[:31]
    for row_index, row in enumerate(data, start=1):
        if len(row) > MAX_TABLE_COLS:
            raise OssError("CONTENT_TOO_LARGE", f"xlsx 超过 {MAX_TABLE_COLS} 列")
        for column_index, raw in enumerate(row, start=1):
            value = _normalize_cell(raw)
            cell = sheet.cell(row=row_index, column=column_index)
            cell.value = value
            if isinstance(value, str) and value.startswith("="):
                # 强制按文本写入，避免打开表格时被当作公式执行
                cell.data_type = "s"
            if row_index == 1:
                cell.font = Font(bold=True)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _magic_matches(data: bytes, fmt: str) -> bool:
    if fmt == "webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return any(data.startswith(magic) for magic in IMAGE_MAGIC[fmt])


async def load_image_bytes(args: dict, fmt: str) -> bytes:
    raw_b64 = str(args.get("content_base64") or "").strip()
    source_url = str(args.get("source_url") or "").strip()
    if raw_b64 and source_url:
        raise OssError("CONTENT_CONFLICT", "content_base64 与 source_url 只能给一个")
    if not raw_b64 and not source_url:
        raise OssError("CONTENT_MISSING", "请提供 content_base64 或 source_url")
    if raw_b64:
        if raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[-1]
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise OssError("CONTENT_INVALID", f"base64 解码失败：{type(exc).__name__}") from exc
    else:
        try:
            ensure_public_url(source_url)
        except (BlockedTargetError, ValueError) as exc:
            raise OssError("DOWNLOAD_FAILED", "图片地址不可访问（内网或非法地址）") from exc
        timeout = settings.oss_download_timeout_seconds
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            resp = await client.get(source_url)
        if resp.status_code >= 300:
            raise OssError("DOWNLOAD_FAILED", f"图片下载失败：HTTP {resp.status_code}")
        data = resp.content
    limit = settings.oss_binary_max_bytes
    if len(data) > limit:
        raise OssError("CONTENT_TOO_LARGE", f"文件超过上限 {limit} 字节")
    if not _magic_matches(data, fmt):
        raise OssError("CONTENT_INVALID", f"文件内容与格式 {fmt} 不符")
    return data


async def _render_payload(args: dict, fmt: str) -> tuple[bytes, str]:
    if fmt in TEXT_FORMATS:
        content = str(args.get("content") or "")
        if not content:
            raise OssError("CONTENT_MISSING", "content 不能为空：请提供文件内容")
        return render_text(fmt, content), MIME[fmt]
    if fmt == "docx":
        content = str(args.get("content") or "")
        if not content.strip():
            raise OssError("CONTENT_MISSING", "docx 需要 content（Markdown 子集）")
        return render_docx(content), MIME[fmt]
    if fmt == "xlsx":
        rows = args.get("rows")
        content = str(args.get("content") or "")
        if rows in (None, []) and not content.strip():
            raise OssError("CONTENT_MISSING", "xlsx 需要 rows 或 content（JSON 二维数组）")
        return render_xlsx(rows, content, str(args.get("sheet_name") or "")), MIME[fmt]
    return await load_image_bytes(args, fmt), MIME[fmt]


def _safe_oss_error(exc: Exception, tool: str = "oss_put_file") -> dict:
    status = getattr(exc, "status", None)
    code = getattr(exc, "code", "") or type(exc).__name__
    logger.warning("[{}] failed type={} status={} code={}", tool, type(exc).__name__, status, code)
    return {
        "ok": False,
        "code": "OSS_ERROR",
        "error_type": type(exc).__name__,
        "status": status,
        "sdk_code": str(code)[:80],
    }


def _collision_key(key: str, attempt: int) -> str:
    stem, ext = os.path.splitext(key)
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    suffix = "" if attempt == 1 else f"-{attempt}"
    return f"{stem}-{stamp}{suffix}{ext}"


async def handle_oss_put_file(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        user_id = resolve_actor_user_id(args)
        storage = get_oss_storage()
        file_name = str(args.get("file_name") or "").strip()
        if not file_name:
            raise OssError("CONTENT_MISSING", "file_name 必填")
        fmt = resolve_format(file_name, str(args.get("format") or ""))
        data, content_type = await _render_payload(args, fmt)

        limit = settings.oss_text_max_bytes if fmt in TEXT_FORMATS else settings.oss_binary_max_bytes
        if len(data) > limit:
            raise OssError("CONTENT_TOO_LARGE", f"文件超过上限 {limit} 字节")

        key = build_object_key(user_id, ensure_ext(file_name, fmt), str(args.get("sub_path") or ""))
        overwrite = bool(args.get("overwrite"))
        existed = await storage.object_exists(key)
        if existed and not overwrite:
            for attempt in range(1, MAX_UNIQUE_ATTEMPTS + 1):
                candidate = _collision_key(key, attempt)
                if not await storage.object_exists(candidate):
                    key = candidate
                    break
            else:
                return tool_error(
                    "生成唯一文件名失败（同名冲突超过 10 次）",
                    {"ok": False, "code": "OSS_ERROR", "reason": "name_collision"},
                )

        await storage.put_bytes(key, data, content_type)
        url, expires_at = storage.url_for(key)
        display_name = key.rsplit("/", 1)[-1]
        text = f"已写入 {display_name}（{len(data)} 字节）\nURL：{url}\nkey：{key}"
        return tool_ok(
            text,
            {
                "ok": True,
                "bucket": storage.bucket_name,
                "key": key,
                "url": url,
                "size": len(data),
                "content_type": content_type,
                "overwritten": bool(overwrite and existed),
                "expires_at": expires_at,
            },
        )
    except OssError as exc:
        return tool_error(exc.message, {"ok": False, "code": exc.code})
    except Exception as exc:  # noqa: BLE001 - tool failures are data
        return tool_error("OSS 写入失败（OSS_ERROR），请稍后重试", _safe_oss_error(exc, "oss_put_file"))


async def handle_oss_get_file(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        user_id = resolve_actor_user_id(args)
        storage = get_oss_storage()
        key = resolve_read_key(user_id, args)
        if not await storage.namespace_exists(user_id):
            raise OssError("NAMESPACE_NOT_FOUND", "用户目录不存在：请先调用 oss_put_file 写入文件")
        if not await storage.object_exists(key):
            raise OssError("OBJECT_NOT_FOUND", "文件不存在；请确认文件名或 key")
        meta = await storage.stat(key)
        url, expires_at = storage.url_for(key)
        if settings.oss_public_read:
            visibility = "public"
        else:
            seconds = max(60, min(int(settings.oss_signed_url_expires_seconds), 604800))
            visibility = f"private, 有效期 {seconds} 秒"
        text = f"文件：{key}\nURL（{visibility}）：{url}"
        return tool_ok(
            text,
            {
                "ok": True,
                "bucket": storage.bucket_name,
                "key": key,
                "url": url,
                "size": meta.get("size", 0),
                "content_type": meta.get("content_type", ""),
                "last_modified": meta.get("last_modified", ""),
                "expires_at": expires_at,
            },
        )
    except OssError as exc:
        return tool_error(exc.message, {"ok": False, "code": exc.code})
    except Exception as exc:  # noqa: BLE001 - tool failures are data
        return tool_error("OSS 读取失败（OSS_ERROR），请稍后重试", _safe_oss_error(exc, "oss_get_file"))


READABLE_EXT = {"txt", "md", "markdown", "csv", "json", "pdf", "docx", "xlsx"}
READ_PREVIEW_DEFAULT_CHARS = 20000
READ_PREVIEW_MAX_CHARS = 200000


def _clamp_chars(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = READ_PREVIEW_DEFAULT_CHARS
    return max(500, min(parsed, READ_PREVIEW_MAX_CHARS))


def _clamp_offset(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _decode_plain_text(data: bytes) -> str:
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise OssError("UNSUPPORTED_ENCODING", "文件编码无法识别")


def _extract_xlsx_window(
    data: bytes, *, offset: int, max_chars: int
) -> tuple[str, int, int]:
    """Extract a character window while counting the whole sheet in one pass."""
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    chunks: list[str] = []
    emitted = 0
    position = 0
    total_rows = 0
    window_full = False

    def feed(line: str) -> None:
        nonlocal position, emitted, window_full
        start, end = position, position + len(line)
        position = end + 1
        if window_full or end <= offset:
            return
        separator = 1 if chunks else 0
        remaining = max_chars - emitted - separator
        if remaining <= 0:
            window_full = True
            return
        piece = line[max(0, offset - start):]
        if len(piece) > remaining:
            piece = piece[:remaining]
            window_full = True
        if not piece:
            return
        chunks.append(piece)
        emitted += separator + len(piece)
        if emitted >= max_chars:
            window_full = True

    try:
        for sheet in workbook.worksheets:
            feed(f"## 工作表：{sheet.title}")
            for row in sheet.iter_rows(values_only=True):
                cells = [
                    str(cell).strip()
                    for cell in row
                    if cell is not None and str(cell).strip()
                ]
                if not cells:
                    continue
                total_rows += 1
                feed("\t".join(cells))
    finally:
        workbook.close()
    return "\n".join(chunks), total_rows, max(0, position - 1)


async def handle_oss_read_file(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        user_id = resolve_actor_user_id(args)
        storage = get_oss_storage()
        key = resolve_read_key(user_id, args)
        if not await storage.object_exists(key):
            raise OssError("OBJECT_NOT_FOUND", "文件不存在；请确认 key 或先上传文件")
        name = key.rsplit("/", 1)[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in READABLE_EXT:
            raise OssError(
                "UNSUPPORTED_FILE",
                "暂不支持读取该文件类型（支持 xlsx/docx/pdf/txt/md/csv/json）",
            )
        max_chars = _clamp_chars(args.get("max_chars"))
        offset = _clamp_offset(args.get("offset"))
        data = await storage.get_bytes(key, max_bytes=settings.oss_binary_max_bytes)
        meta = await storage.stat(key)
        row_count = 0
        total_chars = 0
        if ext == "xlsx":
            text, row_count, total_chars = _extract_xlsx_window(
                data, offset=offset, max_chars=max_chars
            )
        else:
            if ext in ("txt", "md", "markdown", "csv", "json"):
                full_text = _decode_plain_text(data)
            else:
                try:
                    full_text = extract_document_text(name, data)
                except ServiceError as exc:
                    raise OssError("EXTRACT_FAILED", exc.message) from exc
            total_chars = len(full_text)
            text = full_text[offset : offset + max_chars]
        next_offset = offset + len(text)
        truncated = next_offset < total_chars
        header = (
            f"文件：{name}\n"
            f"本次返回：字符 {offset + 1}-{next_offset} / 共 {total_chars} 字符"
        )
        if ext == "xlsx":
            header += f"\n有效行数（全表，不含空行）：{row_count}"
        if truncated:
            header += f"\n仍有剩余内容：继续读取请传 offset={next_offset}"
        return tool_ok(
            f"{header}\n\n{text}",
            {
                "ok": True,
                "key": key,
                "name": name,
                "size": meta.get("size", 0),
                "content_type": meta.get("content_type", ""),
                "offset": offset,
                "next_offset": next_offset if truncated else None,
                "chars": len(text),
                "total_chars": total_chars,
                "total_rows": row_count,
                "rows": row_count,
                "truncated": truncated,
                "text": text,
            },
        )
    except OssError as exc:
        return tool_error(exc.message, {"ok": False, "code": exc.code})
    except Exception as exc:  # noqa: BLE001 - tool failures are data
        return tool_error(
            "文件读取失败（OSS_READ_ERROR），请稍后重试",
            _safe_oss_error(exc, "oss_read_file"),
        )


OSS_PUT_FILE = McpToolDefinition(
    id="oss_put_file",
    title="写入 OSS 文件",
    description=(
        "把生成的文件写入当前用户的 OSS 目录并返回访问 URL。"
        "支持 json/txt/md/csv/docx/xlsx/png/jpg/jpeg/webp/gif。"
        "文本类把内容放在 content；xlsx 用 rows 二维数组；图片用 content_base64 或 source_url。"
        "user_id 必须是当前会话用户，系统会自动注入；文件写入 {user_id}/ 目录，不能跨用户。"
    ),
    remark="阿里云 OSS 写入：身份由执行器注入，key 首段强制为 EndUser UUID；同步 SDK 走线程池。",
    input_schema={
        "type": "object",
        "properties": {
            "user_id": {
                "type": "string",
                "description": "当前用户 ID（内部 EndUser UUID）。由系统注入；不要编造。",
            },
            "file_name": {
                "type": "string",
                "description": "文件名（含扩展名），不能含 / 或 \\，最长 128 字符。",
            },
            "format": {
                "type": "string",
                "enum": [
                    "json",
                    "txt",
                    "md",
                    "csv",
                    "docx",
                    "xlsx",
                    "png",
                    "jpg",
                    "jpeg",
                    "webp",
                    "gif",
                ],
                "description": "文件格式；省略时按 file_name 扩展名推断。",
            },
            "content": {
                "type": "string",
                "description": "文本/JSON/Markdown/CSV 内容；xlsx 可改用 rows。",
            },
            "rows": {
                "type": "array",
                "items": {"type": "array"},
                "description": (
                    "xlsx 专用：二维数组，第一行为表头；优先于 content。"
                    "单元格允许 string/number/boolean/null。"
                ),
            },
            "sheet_name": {
                "type": "string",
                "description": "xlsx 工作表名，默认 Sheet1，最长 31 字符。",
            },
            "content_base64": {
                "type": "string",
                "description": "图片二进制 base64，可带 data:image/...;base64, 前缀；与 source_url 二选一。",
            },
            "source_url": {
                "type": "string",
                "description": "图片源地址；服务端下载后转存。与 content_base64 二选一。",
            },
            "sub_path": {
                "type": "string",
                "description": "可选子目录（如 reports/2026），不允许绝对路径或 ..。",
            },
            "overwrite": {
                "type": "boolean",
                "default": False,
                "description": "true 时覆盖同名文件。",
            },
        },
        "required": ["user_id", "file_name"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "bucket": {"type": "string"},
            "key": {"type": "string"},
            "url": {"type": "string"},
            "size": {"type": "integer"},
            "content_type": {"type": "string"},
            "overwritten": {"type": "boolean"},
            "expires_at": {"type": "string", "nullable": True},
        },
    },
    handler=handle_oss_put_file,
    result_mode="reference",
    read_only=False,
    parallel_safe=False,
)


OSS_GET_FILE = McpToolDefinition(
    id="oss_get_file",
    title="读取 OSS 文件地址",
    description=(
        "获取当前用户 OSS 目录下文件的完整访问 URL。"
        "可传完整 key，或传 file_name（配合可选 sub_path）。"
        "只返回 URL，不返回文件正文；私有桶返回带有效期的签名 URL。"
        "若用户目录不存在会立即报错，此时应先调用 oss_put_file 写入文件。"
    ),
    remark="阿里云 OSS 读取：key 必须落在当前 EndUser UUID 前缀下；公有直链/私有签名由部署配置决定。",
    input_schema={
        "type": "object",
        "properties": {
            "user_id": {
                "type": "string",
                "description": "当前用户 ID（内部 EndUser UUID）。由系统注入；不要编造。",
            },
            "key": {
                "type": "string",
                "description": "完整 object key，必须以当前 user_id 开头；与 file_name 二选一。",
            },
            "file_name": {
                "type": "string",
                "description": "文件名；与 sub_path 拼成 key；与 key 二选一。",
            },
            "sub_path": {
                "type": "string",
                "description": "可选子目录，仅在用 file_name 时生效。",
            },
        },
        "required": ["user_id"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "bucket": {"type": "string"},
            "key": {"type": "string"},
            "url": {"type": "string"},
            "size": {"type": "integer"},
            "content_type": {"type": "string"},
            "last_modified": {"type": "string"},
            "expires_at": {"type": "string", "nullable": True},
        },
    },
    handler=handle_oss_get_file,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)


OSS_READ_FILE = McpToolDefinition(
    id="oss_read_file",
    title="读取文件内容",
    description=(
        "读取当前用户 OSS 目录下文件的正文，支持 xlsx/docx/pdf/txt/md/csv/json。"
        "聊天附件也保存在该目录，可直接传附件清单里的 key。"
        "xlsx 按工作表逐行展开为制表符分隔文本；返回值包含 total_rows（全表有效行数）、"
        "total_chars（全文长度）和 next_offset。"
        "统计行数直接使用 total_rows，不要靠正文片段推算；"
        "需要更多正文时传 offset 续读（用 next_offset），不要用相同参数重复读取。"
        "只能读取当前用户目录，不能跨用户。"
    ),
    remark="聊天附件正文解析：xlsx 走 openpyxl 增量窗口；docx/pdf 复用知识库 extract_document_text。",
    input_schema={
        "type": "object",
        "properties": {
            "user_id": {
                "type": "string",
                "description": "当前用户 ID（内部 EndUser UUID）。由系统注入；不要编造。",
            },
            "key": {
                "type": "string",
                "description": "完整 object key；聊天附件的 key 在附件清单里。与 file_name 二选一。",
            },
            "file_name": {
                "type": "string",
                "description": "文件名；与 sub_path 拼成 key；与 key 二选一。",
            },
            "sub_path": {
                "type": "string",
                "description": "可选子目录，仅在用 file_name 时生效。",
            },
            "offset": {
                "type": "integer",
                "description": "从第几个字符开始返回（从 0 开始），默认 0；续读时传上次的 next_offset。",
            },
            "max_chars": {
                "type": "integer",
                "description": "单次返回的最大字符数（500-200000），默认 20000。",
            },
        },
        "required": ["user_id"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "key": {"type": "string"},
            "name": {"type": "string"},
            "size": {"type": "integer"},
            "content_type": {"type": "string"},
            "offset": {"type": "integer"},
            "next_offset": {"type": "integer", "nullable": True},
            "chars": {"type": "integer"},
            "total_chars": {"type": "integer"},
            "total_rows": {"type": "integer"},
            "rows": {"type": "integer"},
            "truncated": {"type": "boolean"},
            "text": {"type": "string"},
        },
    },
    handler=handle_oss_read_file,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)
