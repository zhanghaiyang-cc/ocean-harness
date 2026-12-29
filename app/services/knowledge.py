from __future__ import annotations

import hashlib
import io
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import docx
import openpyxl
import pypdf
from loguru import logger
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import llm_registry, model_prices
from app.core.config import settings
from app.core.embedding import (
    EmbeddingError,
    embed_image_urls,
    embed_images,
    embed_texts,
)
from app.core.errors import ServiceError
from app.core.llm import get_direct_chat_model
from app.core.rerank import RerankError, rerank_chunks
from app.core.usage import UsageMeta
from app.mcp.builtin_tags import KB_TOOL_TAG
from app.models.base import new_id
from app.models.knowledge import KbFile, KnowledgeBase
from app.models.llm import LlmProvider
from app.models.tool_binding import ScenarioTool
from app.models.tool_tag import McpToolTag
from app.services import kb_images
from app.services.audit import current_actor, record_change
from app.services.kb_answer import summarize
from app.services.kb_chunking import (
    PLAN_VERSION,
    extract_document_blocks,
    fallback_plan,
    materialize_chunks,
    plan_chunks,
)
from app.services.kb_models import (
    KbEmbeddingPlan,
    KbEmbeddingSlot,
    resolve_kb_embeddings,
    resolve_kb_model,
)
from app.services.meili import MeiliClient

SUPPORTED_EXTENSIONS = {"pdf", "docx", "xlsx", "md", "markdown", "txt"} | kb_images.IMAGE_EXTENSIONS
_TEXT_EXTENSIONS = {"md", "markdown", "txt"}


async def validate_kb_grants(session: AsyncSession, ids: list[str] | None) -> None:
    """Every granted knowledge base must exist, be active and exposed as an MCP tool."""
    wanted = {str(item).strip() for item in (ids or []) if str(item).strip()}
    if not wanted:
        return
    rows = set(
        (
            await session.execute(
                select(KnowledgeBase.id).where(
                    KnowledgeBase.id.in_(wanted),
                    KnowledgeBase.is_active.is_(True),
                    KnowledgeBase.mcp_exposed.is_(True),
                )
            )
        ).scalars().all()
    )
    invalid = wanted - rows
    if invalid:
        raise ServiceError(
            "只能授权已启用且已暴露为 MCP 工具的知识库：" + "、".join(sorted(invalid)), 400
        )

STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_AWAITING_CONFIRMATION = "awaiting_confirmation"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
IN_FLIGHT_STATUSES = (STATUS_PENDING, STATUS_PROCESSING)

STAGE_QUEUED = "queued"
STAGE_PARSING = "parsing"
STAGE_PLANNING = "planning"
STAGE_CONFIRMING = "confirming"
STAGE_EMBEDDING = "embedding"
STAGE_INDEXING = "indexing"

MANIFEST_VERSION = 1
RRF_K = 60
SECONDARY_WEIGHT = 0.5

REINDEX_IDLE = ""
REINDEX_PROCESSING = "processing"
REINDEX_FAILED = "failed"

TOP_K_MIN = 1
TOP_K_MAX = 10
# 召回测试面板可以多取候选，但知识库默认值与线上 MCP 工具保持一致（1-10）。
SEARCH_TEST_TOP_K_MAX = 20


def _unsupported_ext_message(ext: str) -> str:
    return (
        f"不支持的文件类型：.{ext}"
        "（仅支持 pdf/docx/xlsx/md/txt/png/jpg/jpeg/webp；"
        "旧版 .doc/.xls 请另存为 .docx/.xlsx）"
    )


def error_text(exc: BaseException) -> str:
    if isinstance(exc, ServiceError):
        return exc.message
    return str(exc) or exc.__class__.__name__


def _validate_top_k(value: Any, *, maximum: int = TOP_K_MAX) -> int:
    try:
        top_k = int(value)
    except (TypeError, ValueError):
        raise ServiceError("返回片段数必须是整数", 400) from None
    if not TOP_K_MIN <= top_k <= maximum:
        raise ServiceError(f"返回片段数需在 {TOP_K_MIN}-{maximum} 之间", 400)
    return top_k


def _validate_semantic_ratio(value: Any) -> float:
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        raise ServiceError("语义权重必须是 0-1 之间的小数", 400) from None
    if not 0.0 <= ratio <= 1.0:
        raise ServiceError("语义权重需在 0-1 之间（0=偏关键词，1=偏语义）", 400)
    return ratio


def extract_document_text(file_name: str, data: bytes) -> str:
    ext = Path(file_name or "").suffix.lower().lstrip(".")
    if ext not in SUPPORTED_EXTENSIONS:
        raise ServiceError(_unsupported_ext_message(ext), 400)
    if ext in kb_images.IMAGE_EXTENSIONS:
        # Images carry no text layer; they are indexed through the image slot.
        return ""
    if ext in _TEXT_EXTENSIONS:
        for encoding in ("utf-8", "gb18030"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise ServiceError("文件编码无法识别", 400)
    if ext == "pdf":
        try:
            reader = pypdf.PdfReader(io.BytesIO(data))
            pages = [page.extract_text() or "" for page in reader.pages]
        except Exception as exc:  # noqa: BLE001 - parser failures are user data
            raise ServiceError(f"文件未解析出文本：{str(exc)[:200]}", 400) from exc
        return "\n".join(pages)
    if ext == "docx":
        try:
            document = docx.Document(io.BytesIO(data))
        except Exception as exc:  # noqa: BLE001
            raise ServiceError(f"文件未解析出文本：{str(exc)[:200]}", 400) from exc
        parts = [paragraph.text for paragraph in document.paragraphs]
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    parts.append("\t".join(cells))
        return "\n".join(parts)
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ServiceError(f"文件未解析出文本：{str(exc)[:200]}", 400) from exc
    parts = []
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows(values_only=True):
            cells = [str(cell).strip() for cell in row if cell is not None and str(cell).strip()]
            if cells:
                parts.append("\t".join(cells))
    workbook.close()
    return "\n".join(parts)


def chunk_text(text: str, *, size: int, overlap: int) -> list[str]:
    if size <= 0:
        raise ValueError("size must be positive")
    overlap = max(0, min(overlap, size - 1))
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = "\n".join(line.rstrip() for line in normalized.split("\n"))
    normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
    if not normalized:
        return []
    chunks: list[str] = []
    start = 0
    length = len(normalized)
    while start < length:
        end = min(start + size, length)
        if end < length:
            window = normalized[start:end]
            cut = max(
                window.rfind("\n\n"),
                window.rfind("。"),
                window.rfind("！"),
                window.rfind("？"),
                window.rfind("\n"),
            )
            if cut >= int(size * 0.6):
                end = start + cut + 1
        piece = normalized[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks


@dataclass
class RetrievalResult:
    items: list[dict[str, Any]]
    rerank: dict[str, Any] = field(default_factory=dict)


class KnowledgeService:
    def __init__(self, session: AsyncSession, meili: MeiliClient | None = None) -> None:
        self.session = session
        self.meili = meili or MeiliClient()

    # ------------------------------------------------------------------ bases

    async def list_bases(self, *, keyword: str = "") -> list[KnowledgeBase]:
        stmt = select(KnowledgeBase).order_by(KnowledgeBase.created_at.desc())
        if keyword.strip():
            pattern = f"%{keyword.strip()}%"
            stmt = stmt.where(
                or_(KnowledgeBase.name.like(pattern), KnowledgeBase.description.like(pattern))
            )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_base(self, kb_id: str) -> KnowledgeBase:
        row = await self.session.get(KnowledgeBase, kb_id)
        if row is None:
            raise ServiceError("knowledge base not found", 404)
        return row

    async def _lock_base(self, kb_id: str) -> KnowledgeBase:
        kb = (
            await self.session.execute(
                select(KnowledgeBase).where(KnowledgeBase.id == kb_id).with_for_update()
            )
        ).scalar_one_or_none()
        if kb is None:
            raise ServiceError("knowledge base not found", 404)
        return kb

    async def create_base(self, data: dict[str, Any]) -> KnowledgeBase:
        name = str(data.get("name") or "").strip()
        if not name or len(name) > 80:
            raise ServiceError("知识库名称不能为空且不超过 80 字", 400)
        description = str(data.get("description") or "").strip()[:500]
        if await self._base_name_taken(name):
            raise ServiceError("知识库名称已存在", 409)
        kb = KnowledgeBase(
            name=name,
            description=description,
            tool_id=await self._allocate_tool_id(),
            index_uid="",
            semantic_ratio=settings.kb_hybrid_semantic_ratio,
            is_active=bool(data.get("is_active", True)),
            mcp_exposed=bool(data.get("mcp_exposed", False)),
        )
        kb.index_uid = f"{settings.meili_index_prefix}{kb.tool_id}"
        self.session.add(kb)
        try:
            await self.session.flush()
        except Exception:
            await self.session.rollback()
            if await self._base_name_taken(name):
                raise ServiceError("知识库名称已存在", 409) from None
            raise
        self.session.add(McpToolTag(tool_id=kb.tool_id, tag=KB_TOOL_TAG))
        await self.session.flush()
        await self.session.refresh(kb)
        return kb

    async def _base_name_taken(self, name: str, *, exclude_id: str = "") -> bool:
        stmt = select(KnowledgeBase.id).where(KnowledgeBase.name == name)
        if exclude_id:
            stmt = stmt.where(KnowledgeBase.id != exclude_id)
        return (await self.session.execute(stmt)).first() is not None

    async def _allocate_tool_id(self) -> str:
        from app.mcp.registry import MCP_TOOLS

        taken = {tool_id for (tool_id,) in (await self.session.execute(select(KnowledgeBase.tool_id))).all()}
        taken.update(MCP_TOOLS.ids)
        for _ in range(5):
            candidate = f"kb_{secrets.token_hex(4)}"
            if candidate not in taken:
                return candidate
        raise ServiceError("无法分配知识库工具标识，请重试", 500)

    async def update_base(self, kb_id: str, data: dict[str, Any]) -> KnowledgeBase:
        kb = await self.get_base(kb_id)
        if data.get("name") is not None:
            name = str(data["name"]).strip()
            if not name or len(name) > 80:
                raise ServiceError("知识库名称不能为空且不超过 80 字", 400)
            if name != kb.name and await self._base_name_taken(name, exclude_id=kb.id):
                raise ServiceError("知识库名称已存在", 409)
            kb.name = name
        if data.get("description") is not None:
            kb.description = str(data["description"]).strip()[:500]
        if data.get("top_k") is not None:
            kb.top_k = _validate_top_k(data["top_k"])
        if data.get("semantic_ratio") is not None:
            kb.semantic_ratio = _validate_semantic_ratio(data["semantic_ratio"])
        if data.get("is_active") is not None:
            kb.is_active = bool(data["is_active"])
        if data.get("mcp_exposed") is not None:
            kb.mcp_exposed = bool(data["mcp_exposed"])
        if "rerank_provider_key" in data:
            provider = await self._validate_model_ref(
                data.get("rerank_provider_key"),
                expected_type=llm_registry.MODEL_TYPE_SPECIALIZED,
                expected_task=llm_registry.MODEL_TASK_RERANK,
                label="重排序模型",
            )
            kb.rerank_provider_key = provider.provider_key if provider else ""
            kb.rerank_model_name = provider.model_name if provider else ""
        if "llm_provider_key" in data:
            provider = await self._validate_model_ref(
                data.get("llm_provider_key"),
                expected_type=llm_registry.MODEL_TYPE_TASK,
                label="智能回答模型",
            )
            kb.llm_provider_key = provider.provider_key if provider else ""
            kb.llm_model_name = provider.model_name if provider else ""
        if "chunk_llm_provider_key" in data:
            provider = await self._validate_model_ref(
                data.get("chunk_llm_provider_key"),
                expected_type=llm_registry.MODEL_TYPE_TASK,
                label="智能拆分模型",
            )
            kb.chunk_llm_provider_key = provider.provider_key if provider else ""
            kb.chunk_llm_model_name = provider.model_name if provider else ""
        await self.session.flush()
        await self.session.refresh(kb)
        return kb

    async def _validate_model_ref(
        self,
        provider_key: Any,
        *,
        expected_type: str,
        expected_task: str = "",
        label: str,
    ) -> LlmProvider | None:
        key = str(provider_key or "").strip()
        if not key:
            return None
        provider = (
            await self.session.execute(
                select(LlmProvider).where(LlmProvider.provider_key == key)
            )
        ).scalar_one_or_none()
        if provider is None:
            raise ServiceError(f"{label}不存在，请重新选择", 400)
        if not provider.is_active:
            raise ServiceError(f"{label}已停用，请恢复该模型或重新选择", 409)
        if provider.model_type != expected_type or (
            expected_task and provider.model_task != expected_task
        ):
            raise ServiceError(f"选择的对象不是{label}，请重新选择", 400)
        if not provider.model_name:
            raise ServiceError(f"{label}缺少模型 ID", 400)
        return provider

    async def delete_base(self, kb_id: str) -> None:
        kb = await self._lock_base(kb_id)
        inflight = (
            await self.session.execute(
                select(KbFile.id).where(
                    KbFile.kb_id == kb.id, KbFile.status.in_(IN_FLIGHT_STATUSES)
                )
            )
        ).first()
        if inflight is not None or kb.reindex_status == REINDEX_PROCESSING:
            raise ServiceError("该知识库正在入库文件，请等待处理结束后再删除", 409)
        tool_count = len(
            (
                await self.session.execute(
                    select(ScenarioTool.id).where(ScenarioTool.tool_id == kb.tool_id)
                )
            ).scalars().all()
        )
        await record_change(
            self.session,
            actor=current_actor(),
            action="bulk_delete",
            resource_type="ScenarioTool",
            resource_id=kb.tool_id,
            label=kb.name,
            changes={"count": {"old": 0, "new": tool_count}},
            source="bulk",
        )
        await self.session.execute(
            delete(ScenarioTool).where(ScenarioTool.tool_id == kb.tool_id)
        )
        await self.session.execute(
            delete(McpToolTag).where(McpToolTag.tool_id == kb.tool_id)
        )
        files = (
            await self.session.execute(select(KbFile).where(KbFile.kb_id == kb.id))
        ).scalars().all()
        # SQLite test databases do not enforce ON DELETE CASCADE, so delete explicitly.
        for file_row in files:
            await self.session.delete(file_row)
        if kb.embedding_dim > 0 or kb.file_count > 0:
            await self.meili.delete_index(kb.index_uid)
        directory = Path(settings.kb_storage_dir) / kb.id
        if directory.exists():
            shutil.rmtree(directory, ignore_errors=True)
        await self.session.delete(kb)
        await self.session.flush()

    # ------------------------------------------------------------------ files

    async def list_files(self, kb_id: str) -> list[KbFile]:
        await self.get_base(kb_id)
        rows = (
            await self.session.execute(
                select(KbFile).where(KbFile.kb_id == kb_id).order_by(KbFile.created_at.desc())
            )
        ).scalars().all()
        return list(rows)

    async def stage_upload(
        self, kb_id: str, *, file_name: str, data: bytes, smart_chunk: bool = False
    ) -> KbFile:
        """校验并落一行待处理文件；解析、切片、向量化交给后台任务。"""
        kb = await self._lock_base(kb_id)
        await self._require_upload_allowed(kb)
        if smart_chunk:
            if not kb.chunk_llm_provider_key:
                raise ServiceError(
                    "该知识库未配置智能拆分模型，无法使用智能拆分器", 400
                )
            try:
                await resolve_kb_model(
                    self.session,
                    kb.chunk_llm_provider_key,
                    llm_registry.MODEL_TYPE_TASK,
                    label="智能拆分模型",
                )
            except ServiceError as exc:
                raise ServiceError(f"无法使用智能拆分器：{exc.message}", 409) from exc
        name = Path(file_name or "").name.strip()
        if not name:
            raise ServiceError("文件名为空", 400)
        ext = Path(name).suffix.lower().lstrip(".")
        if ext not in SUPPORTED_EXTENSIONS:
            raise ServiceError(_unsupported_ext_message(ext), 400)
        if ext in kb_images.IMAGE_EXTENSIONS and smart_chunk:
            raise ServiceError("图片文件不支持智能拆分", 400)
        if len(data) == 0:
            raise ServiceError("文件为空", 400)
        max_bytes = settings.kb_max_file_mb * 1024 * 1024
        if len(data) > max_bytes:
            raise ServiceError(f"文件超过 {settings.kb_max_file_mb}MB 上限", 400)
        duplicate = (
            await self.session.execute(
                select(KbFile.id).where(KbFile.kb_id == kb.id, KbFile.file_name == name)
            )
        ).first()
        if duplicate is not None:
            raise ServiceError("该知识库已存在同名文件，请先删除后再上传", 409)
        file_id = new_id()
        relative_path = f"{kb.id}/{file_id}.{ext}"
        target_path = Path(settings.kb_storage_dir) / relative_path
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(data)
        row = KbFile(
            id=file_id,
            kb_id=kb.id,
            file_name=name,
            ext=ext,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            chunk_count=0,
            status=STATUS_PENDING,
            stage=STAGE_QUEUED,
            total_chunks=0,
            done_chunks=0,
            error_message="",
            storage_path=relative_path,
            smart_chunk=bool(smart_chunk),
        )
        self.session.add(row)
        try:
            await self.session.flush()
        except Exception:
            target_path.unlink(missing_ok=True)
            raise
        return row

    async def _require_upload_allowed(self, kb: KnowledgeBase) -> KbEmbeddingPlan:
        if not kb.is_active:
            raise ServiceError("知识库已停用", 409)
        if kb.reindex_status == REINDEX_PROCESSING:
            raise ServiceError("该知识库正在重建索引，请等待完成后再上传", 409)
        plan = await resolve_kb_embeddings(self.session, kb)
        if (kb.embedding_dim > 0 or kb.secondary_embedding_dim > 0) and (
            kb.embedding_provider_key != plan.primary.provider_key
            or kb.embedding_model_name != plan.primary.model_name
            or (
                plan.secondary is not None
                and kb.secondary_embedding_provider_key != plan.secondary.provider_key
            )
        ):
            raise ServiceError(
                f"知识库已锁定向量模型 {kb.embedding_model_name}，"
                "当前配置与入库时不一致；请先执行「重建索引」",
                409,
            )
        return plan

    async def get_file(self, kb_id: str, file_id: str) -> KbFile:
        row = (
            await self.session.execute(
                select(KbFile).where(KbFile.id == file_id, KbFile.kb_id == kb_id)
            )
        ).scalar_one_or_none()
        if row is None:
            raise ServiceError("file not found", 404)
        return row

    async def process_file(self, kb_id: str, file_id: str) -> int:
        """解析→模态盘点→向量化→建索引；缺模型时暂停等待用户确认。"""
        kb = await self._lock_base(kb_id)
        row = await self.get_file(kb.id, file_id)
        if row.status not in IN_FLIGHT_STATUSES:
            return 0
        plan = await resolve_kb_embeddings(self.session, kb)
        row.status = STATUS_PROCESSING
        row.error_message = ""
        await self.session.commit()

        manifest = None
        if row.modality_decision is not None:
            manifest = kb_images.read_manifest(kb.id, row.id)
            if manifest is None:
                # The re-parse below may produce a different modality mix.
                row.modality_decision = None
        if manifest is None:
            row.stage = STAGE_PARSING
            await self.session.commit()
            path = Path(settings.kb_storage_dir) / row.storage_path
            if not path.exists():
                raise ServiceError("原文件已丢失，请重新上传", 400)
            data = path.read_bytes()
            chunks = await self._chunk_file(kb, row, data)
            raw_images, image_stats = kb_images.extract_images(row.file_name, data)
            images = kb_images.save_images(kb.id, row.id, raw_images)
            parse_stats = {
                "version": MANIFEST_VERSION,
                "text_chars": sum(len(chunk) for chunk in chunks),
                "text_chunks": len(chunks),
                "images": len(images),
                "skipped_images": int(image_stats.get("skipped") or 0),
                "skip_reasons": image_stats.get("skip_reasons") or {},
            }
            manifest = {
                "version": MANIFEST_VERSION,
                "chunks": chunks,
                "images": images,
                "stats": parse_stats,
            }
            row.ingest_manifest_path = kb_images.write_manifest(kb.id, row.id, manifest)
            row.parse_stats = parse_stats
        else:
            chunks = [str(item) for item in manifest.get("chunks") or []]
            images = [item for item in manifest.get("images") or [] if isinstance(item, dict)]
            parse_stats = dict(manifest.get("stats") or row.parse_stats or {})

        if not chunks and not images:
            raise ServiceError("文件未解析出文本或可用图片", 400)

        missing = self._missing_modalities(plan, chunks, images)
        can_discard = self._discardable(plan, chunks, images, missing)
        parse_stats.update({"missing": missing, "can_discard": can_discard})
        row.parse_stats = parse_stats

        if missing and not row.modality_decision:
            row.status = STATUS_AWAITING_CONFIRMATION
            row.stage = STAGE_CONFIRMING
            row.total_chunks = len(chunks) + len(images)
            row.done_chunks = 0
            await self.session.commit()
            return 0

        discard = set((row.modality_decision or {}).get("discard") or [])
        if "text" in discard:
            chunks = []
        if "images" in discard:
            images = []
        if not chunks and not images:
            raise ServiceError("丢弃后没有可入库的内容，请补齐模型配置后重试", 409)

        total = len(chunks) + len(images)
        row.total_chunks = total
        row.done_chunks = 0
        row.stage = STAGE_EMBEDDING
        await self.session.commit()

        text_slot = plan.text_slot() if chunks else None
        image_slot = plan.image_slot() if images else None
        if chunks and text_slot is None:
            raise ServiceError("当前知识库没有可编码文字的向量模型", 409)
        if images and image_slot is None:
            raise ServiceError("当前知识库没有可编码图片的向量模型", 409)

        async def report_progress(done: int, total: int) -> None:
            row.done_chunks = done
            row.total_chunks = total
            await self.session.commit()

        text_vectors: list[list[float]] = []
        image_vectors: list[list[float]] = []
        try:
            if chunks and text_slot is not None:
                text_vectors = await embed_texts(
                    base_url=text_slot.base_url,
                    api_key=text_slot.api_key,
                    model=text_slot.model_name,
                    texts=chunks,
                    batch_size=settings.kb_embed_batch_size,
                    protocol=text_slot.protocol,
                    on_progress=report_progress,
                )
            if images and image_slot is not None:
                payloads: list[tuple[bytes, str]] = []
                kept_images: list[dict[str, Any]] = []
                for image in images:
                    ext = Path(str(image.get("file_name") or "")).suffix.lstrip(".")
                    path = kb_images.image_path(kb.id, row.id, str(image.get("image_id") or ""), ext)
                    if path is None:
                        raise ServiceError("图片资源已丢失，请重试该文件", 409)
                    payloads.append((path.read_bytes(), str(image.get("mime") or "image/png")))
                    kept_images.append(image)
                images = kept_images
                if payloads:

                    async def image_progress(done: int, _total: int) -> None:
                        await report_progress(len(text_vectors) + done, total)

                    use_urls = (
                        image_slot.protocol == llm_registry.EMBEDDING_PROTOCOL_DASHSCOPE
                        and bool(settings.kb_asset_public_base_url)
                    )
                    if use_urls:
                        image_vectors = await embed_image_urls(
                            base_url=image_slot.base_url,
                            api_key=image_slot.api_key,
                            model=image_slot.model_name,
                            urls=[
                                kb_images.public_image_url(
                                    kb_id=kb.id,
                                    file_id=row.id,
                                    image_id=str(image.get("image_id") or ""),
                                    ext=Path(str(image.get("file_name") or "")).suffix.lstrip("."),
                                )
                                for image in images
                            ],
                            protocol=image_slot.protocol,
                            on_progress=image_progress,
                        )
                    else:
                        image_vectors = await embed_images(
                            base_url=image_slot.base_url,
                            api_key=image_slot.api_key,
                            model=image_slot.model_name,
                            images=payloads,
                            protocol=image_slot.protocol,
                            on_progress=image_progress,
                        )
        except EmbeddingError as exc:
            raise ServiceError(f"向量化失败：{exc}", 502) from exc

        for slot, vectors in ((text_slot, text_vectors), (image_slot, image_vectors)):
            if slot is None or not vectors:
                continue
            dim = len(vectors[0])
            if slot.dim and dim != slot.dim:
                raise ServiceError(
                    f"向量化失败：{slot.model_name} 返回维度 {dim}，与模型配置 {slot.dim} 不一致",
                    502,
                )
        dim_by_slot: dict[str, int] = {}
        for slot in plan.slots:
            dim = 0
            if text_slot is not None and slot.slot == text_slot.slot and text_vectors:
                dim = len(text_vectors[0])
            if image_slot is not None and slot.slot == image_slot.slot and image_vectors:
                dim = len(image_vectors[0])
            if not dim:
                dim = kb.embedding_dim if slot.slot == "default" else kb.secondary_embedding_dim
            if not dim:
                dim = slot.dim
            if dim:
                dim_by_slot[slot.slot] = dim
        if not dim_by_slot:
            raise ServiceError("没有可入库的内容", 409)

        row.stage = STAGE_INDEXING
        await self.session.commit()
        if kb.embedding_dim > 0 or kb.secondary_embedding_dim > 0:
            # 重试可能撞上上一轮写了一半的切片，先按文件清干净再写。
            await self.meili.delete_documents_by_filter(
                kb.index_uid, f'file_id = "{row.id}"'
            )

        def vector_payload(slot_name: str, vector: list[float]) -> dict[str, Any]:
            # Meili requires every userProvided embedder to be either populated
            # or explicitly opted out per document.
            payload: dict[str, Any] = {
                slot_name: {"embeddings": vector, "regenerate": False}
            }
            for name in dim_by_slot:
                if name != slot_name:
                    payload[name] = None
            return payload

        docs: list[dict[str, Any]] = []
        for index, (chunk, vector) in enumerate(zip(chunks, text_vectors, strict=True)):
            docs.append(
                {
                    "chunk_id": f"{row.id}_{index}",
                    "file_id": row.id,
                    "file_name": row.file_name,
                    "chunk_index": index,
                    "content": chunk,
                    "modality": "text",
                    "_vectors": vector_payload(text_slot.slot, vector),
                }
            )
        for index, (image, vector) in enumerate(zip(images, image_vectors, strict=True)):
            label = (
                f"第{image.get('page')}页"
                if image.get("page")
                else f"第{index + 1}张"
            )
            docs.append(
                {
                    "chunk_id": f"{row.id}_img_{index}",
                    "file_id": row.id,
                    "file_name": row.file_name,
                    "chunk_index": index,
                    "content": f"{row.file_name} {label} 图片",
                    "modality": "image",
                    "image_id": str(image.get("image_id") or ""),
                    "image_ext": Path(str(image.get("file_name") or "")).suffix.lstrip("."),
                    "page": image.get("page"),
                    "seq": int(image.get("seq") or 0),
                    "source": str(image.get("source") or ""),
                    "_vectors": vector_payload(image_slot.slot, vector),
                }
            )
        await self.meili.ensure_index(kb.index_uid, dim_by_slot)
        await self.meili.add_documents(kb.index_uid, docs)

        row.chunk_count = total
        row.done_chunks = total
        row.status = STATUS_READY
        row.stage = ""
        row.modality_decision = None
        row.ingest_manifest_path = ""
        manifest_file = Path(settings.kb_storage_dir) / kb_images.manifest_path(kb.id, row.id)
        manifest_file.unlink(missing_ok=True)
        if not kb.embedding_modality:
            # Legacy fallback KB: remember the model for display/locking but keep
            # modality empty so it keeps following the global default.
            kb.embedding_provider_key = plan.primary.provider_key
            kb.embedding_model_name = plan.primary.model_name
        if plan.secondary is not None:
            kb.secondary_embedding_provider_key = plan.secondary.provider_key
            kb.secondary_embedding_model_name = plan.secondary.model_name
            kb.secondary_embedding_modality = plan.secondary.modality
        if text_slot is not None and text_slot.slot == "default" and text_vectors:
            kb.embedding_dim = len(text_vectors[0])
        if text_slot is not None and text_slot.slot == "secondary" and text_vectors:
            kb.secondary_embedding_dim = len(text_vectors[0])
        if image_slot is not None and image_slot.slot == "default" and image_vectors:
            kb.embedding_dim = len(image_vectors[0])
        if image_slot is not None and image_slot.slot == "secondary" and image_vectors:
            kb.secondary_embedding_dim = len(image_vectors[0])
        if plan.multimodal and text_vectors and image_vectors:
            if len(text_vectors[0]) != len(image_vectors[0]):
                raise ServiceError("多模态模型返回的文字/图片向量维度不一致", 502)
        await self._recount(kb)
        await self.session.commit()
        return total

    @staticmethod
    def _missing_modalities(
        plan: KbEmbeddingPlan, chunks: list[str], images: list[dict[str, Any]]
    ) -> list[str]:
        missing: list[str] = []
        if chunks and not plan.can_index_text:
            missing.append("text")
        if images and not plan.can_index_images:
            missing.append("images")
        return missing

    @staticmethod
    def _discardable(
        plan: KbEmbeddingPlan,
        chunks: list[str],
        images: list[dict[str, Any]],
        missing: list[str],
    ) -> list[str]:
        allowed: list[str] = []
        if "text" in missing and images and plan.can_index_images:
            allowed.append("text")
        if "images" in missing and chunks and plan.can_index_text:
            allowed.append("images")
        return allowed

    async def _chunk_file(
        self, kb: KnowledgeBase, row: KbFile, data: bytes
    ) -> list[str]:
        if row.ext in kb_images.IMAGE_EXTENSIONS:
            return []
        if not row.smart_chunk:
            return chunk_text(
                extract_document_text(row.file_name, data),
                size=settings.kb_chunk_size,
                overlap=settings.kb_chunk_overlap,
            )
        blocks = extract_document_blocks(row.file_name, data)
        plan = row.chunk_plan if isinstance(row.chunk_plan, dict) else None
        if (
            not plan
            or not plan.get("strategy")
            or int(plan.get("version") or 0) < PLAN_VERSION
        ):
            row.stage = STAGE_PLANNING
            await self.session.commit()
            plan = await self._plan_file_chunks(kb, row, blocks)
        return materialize_chunks(blocks, plan)

    async def _plan_file_chunks(
        self, kb: KnowledgeBase, row: KbFile, blocks: list[Any]
    ) -> dict[str, Any]:
        error = ""
        model = None
        model_name = kb.chunk_llm_model_name
        if kb.chunk_llm_provider_key:
            try:
                model = await resolve_kb_model(
                    self.session,
                    kb.chunk_llm_provider_key,
                    llm_registry.MODEL_TYPE_TASK,
                    label="智能拆分模型",
                )
                model_name = model.model_name
            except ServiceError as exc:
                error = exc.message
        if model is None:
            plan = fallback_plan(row.file_name, blocks)
            plan["model"] = model_name
            error = error or "知识库未配置可用的智能拆分模型"
        else:
            chat_model = get_direct_chat_model(
                base_url=model.base_url,
                api_key=model.api_key,
                model=model.model_name,
                temperature=0.0,
                provider_type=model.provider_type,
                fixed_temperature=model.fixed_temperature,
                max_tokens=800,
                meta=UsageMeta(
                    call_point=llm_registry.CALL_POINT_KB_CHUNK_PLAN,
                    provider_key=model.provider_key,
                    model_name=model.model_name,
                    vendor=model_prices.vendor_for_base_url(model.base_url),
                    input_price_micro=model.input_price_micro,
                    output_price_micro=model.output_price_micro,
                ),
            )
            plan, error = await plan_chunks(
                row.file_name, blocks, model=chat_model, model_name=model_name
            )
        plan["version"] = PLAN_VERSION
        row.chunk_plan = plan
        row.plan_error = error[:500]
        await self.session.commit()
        return plan

    async def _recount(self, kb: KnowledgeBase) -> None:
        rows = (
            await self.session.execute(
                select(KbFile.status, KbFile.chunk_count).where(KbFile.kb_id == kb.id)
            )
        ).all()
        ready = [chunk_count for status, chunk_count in rows if status == STATUS_READY]
        kb.file_count = len(ready)
        kb.chunk_count = sum(ready)

    async def retry_file(self, kb_id: str, file_id: str) -> KbFile:
        kb = await self._lock_base(kb_id)
        await self._require_upload_allowed(kb)
        row = await self.get_file(kb.id, file_id)
        if row.status in IN_FLIGHT_STATUSES:
            raise ServiceError("该文件正在处理中", 409)
        row.modality_decision = None
        row.status = STATUS_PENDING
        row.stage = STAGE_QUEUED
        row.total_chunks = 0
        row.done_chunks = 0
        row.error_message = ""
        await self.session.flush()
        return row

    async def confirm_file(
        self, kb_id: str, file_id: str, *, discard: list[str]
    ) -> KbFile:
        kb = await self._lock_base(kb_id)
        row = await self.get_file(kb.id, file_id)
        stats = row.parse_stats if isinstance(row.parse_stats, dict) else {}
        allowed = {str(item) for item in stats.get("can_discard") or []}
        requested = {str(item).strip() for item in discard if str(item).strip()}
        invalid = requested - allowed
        if invalid or not requested:
            raise ServiceError("请选择要丢弃的信息（文字或图片）", 400)
        if row.status not in (STATUS_AWAITING_CONFIRMATION, STATUS_PENDING):
            raise ServiceError("该文件不需要确认", 409)
        row.modality_decision = {"discard": sorted(requested)}
        row.status = STATUS_PENDING
        row.stage = STAGE_QUEUED
        row.error_message = ""
        await self.session.flush()
        return row

    async def update_embeddings(
        self, kb_id: str, *, primary_provider_key: str, secondary_provider_key: str = ""
    ) -> KnowledgeBase:
        kb = await self._lock_base(kb_id)
        if kb.reindex_status == REINDEX_PROCESSING:
            raise ServiceError("该知识库正在重建索引，请等待完成后再修改向量模型", 409)
        inflight = (
            await self.session.execute(
                select(KbFile.id).where(
                    KbFile.kb_id == kb.id,
                    KbFile.status.in_((*IN_FLIGHT_STATUSES, STATUS_AWAITING_CONFIRMATION)),
                )
            )
        ).first()
        if inflight is not None:
            raise ServiceError("还有文件正在入库或待确认，请处理完再修改向量模型", 409)

        primary_key = str(primary_provider_key or "").strip()
        secondary_key = str(secondary_provider_key or "").strip()
        primary_model = None
        secondary_model = None
        if primary_key:
            primary_model = await resolve_kb_model(
                self.session,
                primary_key,
                llm_registry.MODEL_TYPE_EMBEDDING,
                label="主向量模型",
            )
        if secondary_key and primary_model is None:
            raise ServiceError("配置副向量模型前请先选择主向量模型", 400)
        if secondary_key:
            if secondary_key == primary_key:
                raise ServiceError("主副向量模型不能是同一个模型", 400)
            secondary_model = await resolve_kb_model(
                self.session,
                secondary_key,
                llm_registry.MODEL_TYPE_EMBEDDING,
                label="副向量模型",
            )
        primary_modality = (
            llm_registry.normalize_embedding_modality(
                llm_registry.MODEL_TYPE_EMBEDDING, primary_model.embedding_modality
            )
            if primary_model
            else llm_registry.EMBEDDING_MODALITY_TEXT
        )
        secondary_modality = (
            llm_registry.normalize_embedding_modality(
                llm_registry.MODEL_TYPE_EMBEDDING, secondary_model.embedding_modality
            )
            if secondary_model
            else ""
        )
        if primary_modality == llm_registry.EMBEDDING_MODALITY_MULTIMODAL and secondary_model:
            raise ServiceError("多模态向量模型不需要配置副向量模型", 400)
        if secondary_model and {primary_modality, secondary_modality} != {
            llm_registry.EMBEDDING_MODALITY_TEXT,
            llm_registry.EMBEDDING_MODALITY_IMAGE,
        }:
            raise ServiceError("主副向量模型必须一个是文本模型、一个是图片模型", 400)

        kb.embedding_provider_key = primary_model.provider_key if primary_model else ""
        kb.embedding_model_name = primary_model.model_name if primary_model else ""
        kb.embedding_modality = primary_modality if primary_model else ""
        kb.embedding_dim = 0
        kb.secondary_embedding_provider_key = (
            secondary_model.provider_key if secondary_model else ""
        )
        kb.secondary_embedding_model_name = (
            secondary_model.model_name if secondary_model else ""
        )
        kb.secondary_embedding_modality = secondary_modality
        kb.secondary_embedding_dim = 0

        rows = (
            await self.session.execute(
                select(KbFile).where(KbFile.kb_id == kb.id).order_by(KbFile.created_at.asc())
            )
        ).scalars().all()
        if not rows:
            kb.reindex_status = REINDEX_IDLE
            kb.reindex_error = ""
            await self.session.flush()
            return kb

        await self.meili.delete_index(kb.index_uid)
        kb.file_count = 0
        kb.chunk_count = 0
        kb.reindex_status = REINDEX_PROCESSING
        kb.reindex_error = ""
        for row in rows:
            row.status = STATUS_PENDING
            row.stage = STAGE_QUEUED
            row.chunk_count = 0
            row.total_chunks = 0
            row.done_chunks = 0
            row.error_message = ""
            row.parse_stats = None
            row.modality_decision = None
            row.ingest_manifest_path = ""
        await self.session.flush()
        return kb

    async def rechunk_file(self, kb_id: str, file_id: str) -> KbFile:
        """Drop the stored plan and re-run this file through the smart splitter."""
        kb = await self._lock_base(kb_id)
        await self._require_upload_allowed(kb)
        if not kb.chunk_llm_provider_key:
            raise ServiceError("该知识库未配置智能拆分模型，无法使用智能拆分器", 400)
        try:
            await resolve_kb_model(
                self.session,
                kb.chunk_llm_provider_key,
                llm_registry.MODEL_TYPE_TASK,
                label="智能拆分模型",
            )
        except ServiceError as exc:
            raise ServiceError(f"无法使用智能拆分器：{exc.message}", 409) from exc
        row = await self.get_file(kb.id, file_id)
        if row.status in IN_FLIGHT_STATUSES:
            raise ServiceError("该文件正在处理中", 409)
        row.smart_chunk = True
        row.chunk_plan = None
        row.plan_error = ""
        row.parse_stats = None
        row.modality_decision = None
        row.ingest_manifest_path = ""
        (Path(settings.kb_storage_dir) / kb_images.manifest_path(kb.id, row.id)).unlink(
            missing_ok=True
        )
        row.status = STATUS_PENDING
        row.stage = STAGE_QUEUED
        row.chunk_count = 0
        row.total_chunks = 0
        row.done_chunks = 0
        row.error_message = ""
        await self.session.flush()
        return row

    async def delete_file(self, kb_id: str, file_id: str) -> None:
        kb = await self._lock_base(kb_id)
        row = await self.get_file(kb.id, file_id)
        if row.status in IN_FLIGHT_STATUSES:
            raise ServiceError("该文件正在入库，请等待处理结束后再删除", 409)
        if kb.embedding_dim > 0 or kb.secondary_embedding_dim > 0:
            await self.meili.delete_documents_by_filter(
                kb.index_uid, f'file_id = "{file_id}"'
            )
        path = Path(settings.kb_storage_dir) / row.storage_path
        if path.exists():
            path.unlink(missing_ok=True)
        kb_images.delete_file_assets(kb.id, row.id)
        await self.session.delete(row)
        await self._recount(kb)
        await self.session.flush()

    async def start_reindex(self, kb_id: str) -> KnowledgeBase:
        """清空索引并把全部文件排回待处理队列。"""
        kb = await self._lock_base(kb_id)
        if not kb.is_active:
            raise ServiceError("知识库已停用", 409)
        if kb.reindex_status == REINDEX_PROCESSING:
            raise ServiceError("该知识库正在重建索引", 409)
        await resolve_kb_embeddings(self.session, kb)
        rows = (
            await self.session.execute(
                select(KbFile).where(KbFile.kb_id == kb.id).order_by(KbFile.created_at.asc())
            )
        ).scalars().all()
        if not rows:
            raise ServiceError("知识库还没有文件，无需重建索引", 400)
        if any(row.status in IN_FLIGHT_STATUSES for row in rows):
            raise ServiceError("还有文件正在入库，请等待完成后再重建索引", 409)
        await self.meili.delete_index(kb.index_uid)
        # Slot-configured KBs keep their provider keys; legacy fallback KBs stay
        # empty and re-resolve the global default on the first file.
        if not kb.embedding_provider_key:
            kb.embedding_model_name = ""
            kb.embedding_modality = ""
        kb.embedding_dim = 0
        kb.secondary_embedding_dim = 0
        kb.file_count = 0
        kb.chunk_count = 0
        kb.reindex_status = REINDEX_PROCESSING
        kb.reindex_error = ""
        for row in rows:
            row.status = STATUS_PENDING
            row.stage = STAGE_QUEUED
            row.chunk_count = 0
            row.total_chunks = 0
            row.done_chunks = 0
            row.error_message = ""
            row.parse_stats = None
            row.modality_decision = None
            row.ingest_manifest_path = ""
            (Path(settings.kb_storage_dir) / kb_images.manifest_path(kb.id, row.id)).unlink(
                missing_ok=True
            )
        await self.session.flush()
        return kb

    async def run_reindex(self, kb_id: str) -> int:
        """后台任务：按上传顺序重跑全部待处理文件。"""
        kb = await self._lock_base(kb_id)
        file_ids = [
            row.id
            for row in (
                await self.session.execute(
                    select(KbFile.id, KbFile.created_at)
                    .where(KbFile.kb_id == kb.id, KbFile.status.in_(IN_FLIGHT_STATUSES))
                    .order_by(KbFile.created_at.asc())
                )
            ).all()
        ]
        for file_id in file_ids:
            try:
                await self.process_file(kb.id, file_id)
            except Exception as exc:
                kb = await self._lock_base(kb_id)
                row = await self.session.get(KbFile, file_id)
                message = error_text(exc)
                if row is not None:
                    row.status = STATUS_FAILED
                    row.error_message = message[:500]
                kb.reindex_status = REINDEX_FAILED
                kb.reindex_error = message[:500]
                await self._recount(kb)
                await self.session.commit()
                raise
        kb = await self._lock_base(kb_id)
        kb.reindex_status = REINDEX_IDLE
        kb.reindex_error = ""
        await self._recount(kb)
        await self.session.commit()
        return len(file_ids)

    # ------------------------------------------------------------------ search

    async def retrieve(
        self,
        kb_id: str,
        query: str,
        limit: int | None = None,
        *,
        semantic_ratio: float | None = None,
    ) -> RetrievalResult:
        kb = await self.get_base(kb_id)
        if not kb.is_active:
            raise ServiceError("知识库已停用", 409)
        empty_rerank = {
            "configured": bool(kb.rerank_provider_key),
            "applied": False,
            "model": kb.rerank_model_name,
            "candidate_count": 0,
            "degraded": False,
            "error": "",
            "took_ms": 0,
        }
        plan = await resolve_kb_embeddings(self.session, kb)
        if (kb.embedding_dim == 0 and kb.secondary_embedding_dim == 0) or kb.file_count == 0:
            return RetrievalResult(items=[], rerank=empty_rerank)
        top_k = kb.top_k if limit is None else limit
        ratio = kb.semantic_ratio if semantic_ratio is None else semantic_ratio

        rerank_model = None
        rerank_error = ""
        if kb.rerank_provider_key:
            try:
                rerank_model = await resolve_kb_model(
                    self.session,
                    kb.rerank_provider_key,
                    llm_registry.MODEL_TYPE_SPECIALIZED,
                    expected_task=llm_registry.MODEL_TASK_RERANK,
                    label="重排序模型",
                )
            except ServiceError as exc:
                rerank_error = exc.message
        candidate_limit = top_k
        if rerank_model is not None:
            candidate_limit = min(
                top_k * max(1, int(settings.kb_rerank_candidate_factor)),
                max(top_k, int(settings.kb_rerank_max_candidates)),
            )
        try:
            base_items = await self._retrieve_candidates(
                kb, plan, query, ratio, candidate_limit
            )
        except EmbeddingError as exc:
            raise ServiceError(f"向量化失败：{exc}", 502) from exc
        if not base_items:
            return RetrievalResult(items=[], rerank=empty_rerank)
        rerank_meta = {
            "configured": bool(kb.rerank_provider_key),
            "applied": False,
            "model": rerank_model.model_name if rerank_model else kb.rerank_model_name,
            "candidate_count": len(base_items),
            "degraded": bool(rerank_error),
            "error": rerank_error,
            "took_ms": 0,
        }
        if rerank_model is None:
            for index, item in enumerate(base_items[:top_k]):
                item["rank"] = index + 1
            return RetrievalResult(items=base_items[:top_k], rerank=rerank_meta)

        text_positions = [
            index for index, item in enumerate(base_items) if item["modality"] == "text"
        ]
        if not text_positions:
            for index, item in enumerate(base_items[:top_k]):
                item["rank"] = index + 1
            return RetrievalResult(items=base_items[:top_k], rerank=rerank_meta)

        started = time.perf_counter()
        try:
            ranked = await rerank_chunks(
                base_url=rerank_model.base_url,
                api_key=rerank_model.api_key,
                model=rerank_model.model_name,
                query=query,
                documents=[
                    str(base_items[index]["content"])[
                        : max(1, int(settings.kb_rerank_doc_chars))
                    ]
                    for index in text_positions
                ],
                top_n=top_k,
                protocol=rerank_model.specialized_protocol,
            )
        except RerankError as exc:
            logger.warning("[kb] rerank failed kb={} err={}", kb.id, str(exc)[:200])
            rerank_meta.update(
                degraded=True,
                error=str(exc)[:300],
                took_ms=int((time.perf_counter() - started) * 1000),
            )
            return RetrievalResult(items=base_items[:top_k], rerank=rerank_meta)
        except Exception as exc:  # noqa: BLE001 - rerank outages must degrade, not break search
            logger.warning("[kb] rerank crashed kb={} err={}", kb.id, str(exc)[:200])
            rerank_meta.update(
                degraded=True,
                error=str(exc)[:300],
                took_ms=int((time.perf_counter() - started) * 1000),
            )
            return RetrievalResult(items=base_items[:top_k], rerank=rerank_meta)

        selected_text: list[dict[str, Any]] = []
        chosen: set[int] = set()
        for row in ranked:
            position = int(row["index"])
            if not 0 <= position < len(text_positions):
                continue
            index = text_positions[position]
            if index in chosen:
                continue
            chosen.add(index)
            item = dict(base_items[index])
            item["rerank_score"] = float(row["relevance_score"])
            item["score"] = float(row["relevance_score"])
            selected_text.append(item)
            if len(selected_text) >= top_k:
                break
        images = [dict(item) for item in base_items if item["modality"] == "image"]
        images.sort(key=lambda item: item["score"], reverse=True)
        # Keep at least one image hit in a dual-model KB; otherwise reranked text
        # results can crowd every image out of the final top_k.
        reserve = min(len(images), max(1, top_k // 3))
        selected: list[dict[str, Any]] = selected_text[: max(0, top_k - reserve)]
        selected.extend(images[:reserve])
        used_images = {
            (item["file_id"], item["chunk_index"]) for item in images[:reserve]
        }
        for index, item in enumerate(base_items):
            if len(selected) >= top_k:
                break
            if index in chosen:
                continue
            if (
                item["modality"] == "image"
                and (item["file_id"], item["chunk_index"]) in used_images
            ):
                continue
            fallback = dict(item)
            if fallback["modality"] == "text":
                fallback["rerank_score"] = None
            selected.append(fallback)
        selected = selected[:top_k]
        for index, item in enumerate(selected):
            item["rank"] = index + 1
        rerank_meta.update(
            applied=True,
            degraded=False,
            error="",
            took_ms=int((time.perf_counter() - started) * 1000),
        )
        return RetrievalResult(items=selected, rerank=rerank_meta)

    async def _embed_query(self, slot: KbEmbeddingSlot, query: str) -> list[float]:
        vectors = await embed_texts(
            base_url=slot.base_url,
            api_key=slot.api_key,
            model=slot.model_name,
            texts=[query],
            batch_size=1,
            protocol=slot.protocol,
        )
        if not vectors:
            raise EmbeddingError("向量服务返回为空")
        return vectors[0]

    async def _retrieve_candidates(
        self,
        kb: KnowledgeBase,
        plan: KbEmbeddingPlan,
        query: str,
        ratio: float,
        limit: int,
    ) -> list[dict[str, Any]]:
        if plan.multimodal:
            vector = await self._embed_query(plan.primary, query)
            hits = await self.meili.search(
                kb.index_uid,
                query=query,
                vector=vector,
                limit=limit,
                semantic_ratio=ratio,
                embedder=plan.primary.slot,
            )
            return self._items_from_hits(kb, hits)

        text_slot = plan.text_slot() if plan.can_index_text else None
        image_slot = plan.image_slot() if plan.can_index_images else None
        paths: list[tuple[KbEmbeddingSlot, list[dict[str, Any]]]] = []
        if text_slot is not None:
            vector = await self._embed_query(text_slot, query)
            hits = await self.meili.search(
                kb.index_uid,
                query=query,
                vector=vector,
                limit=limit,
                semantic_ratio=ratio,
                embedder=text_slot.slot,
                filter_expr='modality = "text"',
            )
            paths.append((text_slot, hits))
        if image_slot is not None and (
            text_slot is None or image_slot.slot != text_slot.slot
        ):
            vector = await self._embed_query(image_slot, query)
            hits = await self.meili.search(
                kb.index_uid,
                query="",
                vector=vector,
                limit=limit,
                semantic_ratio=1.0,
                embedder=image_slot.slot,
                filter_expr='modality = "image"',
            )
            paths.append((image_slot, hits))
        if len(paths) == 1:
            return self._items_from_hits(kb, paths[0][1])

        merged: dict[str, dict[str, Any]] = {}
        for slot, hits in paths:
            weight = 1.0 if slot.slot == plan.primary.slot else SECONDARY_WEIGHT
            for rank, hit in enumerate(hits, start=1):
                item = self._hit_item(kb, hit)
                key = str(
                    hit.get("chunk_id")
                    or f"{item['file_id']}:{item['chunk_index']}:{item['modality']}"
                )
                entry = merged.setdefault(key, {"item": item, "score": 0.0})
                entry["score"] += weight / (RRF_K + rank)
                entry["item"]["retrieval_score"] = max(
                    float(entry["item"]["retrieval_score"]),
                    float(item["retrieval_score"]),
                )
        ordered = sorted(
            merged.values(), key=lambda entry: float(entry["score"]), reverse=True
        )[:limit]
        items: list[dict[str, Any]] = []
        for rank, entry in enumerate(ordered, start=1):
            item = entry["item"]
            item["score"] = float(entry["score"])
            item["rank"] = rank
            item["original_rank"] = rank
            items.append(item)
        return items

    def _items_from_hits(
        self, kb: KnowledgeBase, hits: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for rank, hit in enumerate(hits, start=1):
            item = self._hit_item(kb, hit)
            item["rank"] = rank
            item["original_rank"] = rank
            items.append(item)
        return items

    def _hit_item(self, kb: KnowledgeBase, hit: dict[str, Any]) -> dict[str, Any]:
        modality = str(hit.get("modality") or "text")
        item: dict[str, Any] = {
            "content": str(hit.get("content") or ""),
            "file_id": str(hit.get("file_id") or ""),
            "file_name": str(hit.get("file_name") or ""),
            "chunk_index": int(hit.get("chunk_index") or 0),
            "score": float(hit.get("_rankingScore") or 0),
            "retrieval_score": float(hit.get("_rankingScore") or 0),
            "rerank_score": None,
            "rank": 0,
            "original_rank": 0,
            "modality": modality,
            "image_url": "",
            "image_id": "",
            "page": None,
            "seq": 0,
            "source": "",
        }
        if modality == "image":
            image_id = str(hit.get("image_id") or "")
            ext = str(hit.get("image_ext") or "")
            item.update(
                {
                    "image_id": image_id,
                    "page": hit.get("page"),
                    "seq": int(hit.get("seq") or 0),
                    "source": str(hit.get("source") or ""),
                }
            )
            if image_id and ext:
                item["image_url"] = kb_images.public_image_url(
                    kb_id=kb.id,
                    file_id=str(hit.get("file_id") or ""),
                    image_id=image_id,
                    ext=ext,
                )
        return item

    async def search(
        self,
        kb_id: str,
        query: str,
        limit: int | None = None,
        *,
        semantic_ratio: float | None = None,
    ) -> list[dict[str, Any]]:
        result = await self.retrieve(
            kb_id, query, limit, semantic_ratio=semantic_ratio
        )
        return result.items

    async def preview_search(
        self,
        kb_id: str,
        query: str,
        *,
        top_k: int | None = None,
        semantic_ratio: float | None = None,
    ) -> dict[str, Any]:
        """召回测试：参数可临时覆盖，未传时用知识库自己的设置。"""
        kb = await self.get_base(kb_id)
        query = query.strip()
        if not query:
            raise ServiceError("请输入检索问题", 400)
        effective_top_k = kb.top_k if top_k is None else _validate_top_k(
            top_k, maximum=SEARCH_TEST_TOP_K_MAX
        )
        effective_ratio = (
            kb.semantic_ratio if semantic_ratio is None else _validate_semantic_ratio(semantic_ratio)
        )
        started = time.perf_counter()
        outcome = await self.retrieve(
            kb.id, query, effective_top_k, semantic_ratio=effective_ratio
        )
        items = outcome.items
        answer = await summarize(self.session, kb, query, items)
        return {
            "items": items,
            "count": len(items),
            "top_k": effective_top_k,
            "semantic_ratio": effective_ratio,
            "embedding_model": kb.embedding_model_name,
            "index_ready": (kb.embedding_dim > 0 or kb.secondary_embedding_dim > 0)
            and kb.file_count > 0,
            "took_ms": int((time.perf_counter() - started) * 1000),
            "rerank": outcome.rerank,
            **answer,
        }

    PREVIEW_MAX_BLOCKS = 600
    PREVIEW_MAX_ROWS = 2000

    async def preview_file(self, kb_id: str, file_id: str) -> dict[str, Any]:
        """Parse the stored original file into read-only blocks for display."""
        kb = await self.get_base(kb_id)
        row = await self.get_file(kb.id, file_id)
        base: dict[str, Any] = {
            "file_id": row.id,
            "file_name": row.file_name,
            "ext": row.ext,
            "kind": "document",
            "blocks": [],
            "images": [],
            "truncated": False,
            "notice": "",
        }
        path = Path(settings.kb_storage_dir) / row.storage_path
        if not path.exists():
            raise ServiceError("原文件已丢失，无法预览", 404)
        data = path.read_bytes()
        if row.ext in kb_images.IMAGE_EXTENSIONS:
            base["kind"] = "image"
            return base
        try:
            blocks = extract_document_blocks(row.file_name, data)
        except ServiceError as exc:
            base["notice"] = exc.message
            return base
        except Exception as exc:  # noqa: BLE001 - preview must not crash on odd files
            base["notice"] = f"解析预览失败：{str(exc)[:200]}"
            return base
        if row.ext == "pdf":
            base["kind"] = "pdf"
        items: list[dict[str, Any]] = []
        truncated = False
        rows_used = 0
        for block in blocks:
            if len(items) >= self.PREVIEW_MAX_BLOCKS:
                truncated = True
                break
            entry: dict[str, Any] = {
                "kind": block.kind,
                "text": block.text,
                "level": block.level,
                "page": block.page,
                "sheet": block.sheet,
                "title": block.title,
                "language": block.language,
                "header": list(block.header),
                "rows": [],
            }
            if block.kind == "table":
                room = self.PREVIEW_MAX_ROWS - rows_used
                if len(block.rows) > room:
                    entry["rows"] = [list(r) for r in block.rows[: max(0, room)]]
                    rows_used += max(0, room)
                    truncated = True
                else:
                    entry["rows"] = [list(r) for r in block.rows]
                    rows_used += len(block.rows)
            items.append(entry)
        base["blocks"] = items
        base["truncated"] = truncated
        return base

    async def file_bytes(self, kb_id: str, file_id: str) -> tuple[KbFile, Path]:
        kb = await self.get_base(kb_id)
        row = await self.get_file(kb.id, file_id)
        path = Path(settings.kb_storage_dir) / row.storage_path
        if not path.exists():
            raise ServiceError("原文件已丢失", 404)
        return row, path

    async def list_chunks(self, kb_id: str, file_id: str, *, offset: int, limit: int) -> dict[str, Any]:
        kb = await self.get_base(kb_id)
        row = await self.get_file(kb.id, file_id)
        documents = await self.meili.list_documents(
            kb.index_uid, filter_expr=f'file_id = "{file_id}"'
        )
        documents.sort(key=lambda item: int(item.get("chunk_index") or 0))
        return {
            "items": [
                {
                    "chunk_index": int(item.get("chunk_index") or 0),
                    "content": str(item.get("content") or ""),
                    "modality": str(item.get("modality") or "text"),
                    "image_url": (
                        kb_images.public_image_url(
                            kb_id=kb.id,
                            file_id=file_id,
                            image_id=str(item.get("image_id") or ""),
                            ext=str(item.get("image_ext") or ""),
                        )
                        if str(item.get("modality") or "text") == "image"
                        and item.get("image_id")
                        and item.get("image_ext")
                        else ""
                    ),
                }
                for item in documents[offset : offset + limit]
            ],
            "total": len(documents) if documents else row.chunk_count,
        }
