from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class McpToolConfig(Base, TimestampMixin):
    """Encrypted runtime settings for a code-defined MCP tool.

    Only values declared in the tool's ``config_schema`` are stored; secrets
    never leave the server in plaintext.
    """

    __tablename__ = "oh_mcp_tool_config"
    __table_args__ = {"comment": "MCP 工具运行配置（密钥等，加密存储）"}

    tool_id: Mapped[str] = mapped_column(
        String(96), primary_key=True, comment="工具 ID"
    )
    values_cipher: Mapped[str] = mapped_column(
        Text, default="", nullable=False, comment="加密后的配置 JSON"
    )
    values_hint: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="配置掩码提示（不含明文）"
    )
