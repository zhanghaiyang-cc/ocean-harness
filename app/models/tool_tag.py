from sqlalchemy import Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class McpToolTag(Base, TimestampMixin):
    """Admin-managed tag on a registry tool; used for catalog filtering only."""

    __tablename__ = "oh_mcp_tool_tag"
    __table_args__ = (
        UniqueConstraint("tool_id", "tag", name="uq_mcp_tool_tag"),
        Index("ix_mcp_tool_tag_tag", "tag"),
        {"comment": "MCP 工具的人工标签"},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="主键 ID")
    tool_id: Mapped[str] = mapped_column(String(80), nullable=False, comment="工具 ID")
    tag: Mapped[str] = mapped_column(String(40), nullable=False, comment="标签")