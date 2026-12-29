from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class McpToolResultMode(Base, TimestampMixin):
    """Admin-managed result-mode override for a registry tool."""

    __tablename__ = "oh_mcp_tool_result_mode"
    __table_args__ = {"comment": "MCP 工具结果模式的后台覆盖设置"}

    tool_id: Mapped[str] = mapped_column(String(96), primary_key=True, comment="工具 ID")
    result_mode: Mapped[str] = mapped_column(
        String(16), default="reference", nullable=False, comment="结果模式：reference / passthrough"
    )
