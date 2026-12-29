from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class KnowledgeBase(Base, TimestampMixin):
    __tablename__ = "oh_knowledge_base"
    __table_args__ = {"comment": "知识库：一个知识库对应一个 Meilisearch 索引与一个 MCP 工具"}

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id, comment="知识库 ID")
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, comment="知识库名称（唯一）")
    description: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="描述")
    tool_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False, comment="MCP 工具 ID")
    index_uid: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, comment="Meili 索引名")
    embedding_provider_key: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="主向量模型键（空=回退全局默认）"
    )
    embedding_model_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="主向量厂商模型 ID"
    )
    embedding_modality: Mapped[str] = mapped_column(
        String(16),
        default="",
        nullable=False,
        comment="主向量模态：空=text / text / image / multimodal",
    )
    embedding_dim: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="主向量维度，0=未初始化")
    secondary_embedding_provider_key: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="副向量模型键（仅文字/图片互补）"
    )
    secondary_embedding_model_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="副向量厂商模型 ID"
    )
    secondary_embedding_modality: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, comment="副向量模态：text / image"
    )
    secondary_embedding_dim: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="副向量维度，0=未初始化"
    )
    rerank_provider_key: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="重排序模型键，空=不启用"
    )
    rerank_model_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="重排序模型 ID 快照"
    )
    llm_provider_key: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="智能回答 LLM 模型键，空=不启用"
    )
    llm_model_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="智能回答 LLM 模型 ID 快照"
    )
    chunk_llm_provider_key: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="智能拆分 LLM 模型键，空=不启用"
    )
    chunk_llm_model_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="智能拆分 LLM 模型 ID 快照"
    )
    file_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="已入库文件数")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="已入库切片数")
    top_k: Mapped[int] = mapped_column(Integer, default=5, nullable=False, comment="检索返回片段数默认值（1-10）")
    semantic_ratio: Mapped[float] = mapped_column(
        Float, default=0.7, nullable=False, comment="混合检索语义权重（0-1，越大越偏语义）"
    )
    reindex_status: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, comment="重建索引状态：空=空闲 / processing / failed"
    )
    reindex_error: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="上次重建失败原因")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, comment="是否启用")
    mcp_exposed: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否暴露为 MCP 工具"
    )


class KbFile(Base, TimestampMixin):
    __tablename__ = "oh_kb_file"
    __table_args__ = (
        UniqueConstraint("kb_id", "file_name", name="uq_kb_file_name"),
        {"comment": "知识库文件：保留原文件与切片统计，正文在 Meilisearch"},
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id, comment="文件 ID")
    kb_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_knowledge_base.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="知识库 ID",
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False, comment="原始文件名")
    ext: Mapped[str] = mapped_column(String(16), nullable=False, comment="扩展名")
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="字节数")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, comment="内容哈希")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="切片数")
    status: Mapped[str] = mapped_column(
        String(32),
        default="pending",
        nullable=False,
        comment="处理状态：pending/processing/awaiting_confirmation/ready/failed",
    )
    stage: Mapped[str] = mapped_column(
        String(16),
        default="queued",
        nullable=False,
        comment="当前阶段：queued/parsing/planning/confirming/embedding/indexing",
    )
    total_chunks: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="待向量化切片数")
    done_chunks: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="已向量化切片数")
    error_message: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="失败原因")
    storage_path: Mapped[str] = mapped_column(String(512), nullable=False, comment="相对存储根目录的路径")
    smart_chunk: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="上传时是否启用智能拆分器"
    )
    chunk_plan: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="实际执行的切片方案（含来源与模型）"
    )
    plan_error: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="智能切片规划失败原因"
    )
    parse_stats: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="解析盘点：文字/图片数量、跳过原因与待确认项"
    )
    modality_decision: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="待确认时用户选择丢弃的模态"
    )
    ingest_manifest_path: Mapped[str] = mapped_column(
        String(255), default="", nullable=False, comment="解析清单相对路径（恢复时免重复解析）"
    )