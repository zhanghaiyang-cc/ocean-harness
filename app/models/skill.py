from typing import Any

from sqlalchemy import JSON, Boolean, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class Skill(Base, TimestampMixin):
    """Reusable instruction block, optionally distributed as a SKILL.md package."""

    __tablename__ = "oh_skill"
    __table_args__ = {"comment": "技能：可复用指令块 / 可分发技能包"}

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="技能 ID（UUID）"
    )
    name: Mapped[str] = mapped_column(
        String(80), unique=True, nullable=False, comment="技能名称（唯一）"
    )
    description: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="技能描述"
    )
    content: Mapped[str] = mapped_column(Text, default="", nullable=False, comment="指令内容")
    input_schema: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="入参结构（JSON Schema）"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    slug: Mapped[str | None] = mapped_column(
        String(64), unique=True, nullable=True, comment="技能包标识（取自 SKILL.md name）"
    )
    display_name: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True, comment="技能名（展示名，唯一）"
    )
    version: Mapped[str] = mapped_column(
        String(32), default="", nullable=False, comment="技能包版本"
    )
    oss_key: Mapped[str] = mapped_column(
        String(512), default="", nullable=False, comment="技能包 zip 在 OSS 的对象 key"
    )
    sha256: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="技能包 sha256"
    )
    size_bytes: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="技能包字节数"
    )
    file_name: Mapped[str] = mapped_column(
        String(255), default="", nullable=False, comment="上传时的原始文件名"
    )
    status: Mapped[str] = mapped_column(
        String(16), default="ready", nullable=False, comment="校验状态：pending/ready/failed"
    )
    status_error: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="校验失败原因"
    )
    pending_update: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="待校验的更新包信息"
    )

