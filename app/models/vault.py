from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.ulid import new_ulid
from app.models.base import Base, TimestampMixin


class Vault(Base, TimestampMixin):
    __tablename__ = "oh_vault"
    __table_args__ = (
        UniqueConstraint("owner_id", "sort", "fingerprint", name="uq_vault_owner_sort_fp"),
        Index("ix_vault_owner", "owner_id", "sort"),
        {"comment": "敏感信息保管库"},
    )

    id: Mapped[str] = mapped_column(
        String(26), primary_key=True, default=new_ulid, comment="ULID"
    )
    owner_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="oh_end_user.id，空=系统级"
    )
    api_key_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="创建作用域 API Key"
    )
    sort: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="IDCARD/PHONENUM"
    )
    ciphertext: Mapped[str] = mapped_column(
        Text, nullable=False, comment="v1.<base64url(nonce||ciphertext||tag)>"
    )
    fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="HMAC-SHA256 去重指纹"
    )
    mask: Mapped[str] = mapped_column(String(64), nullable=False, comment="展示掩码")
    status: Mapped[str] = mapped_column(
        String(16), default="active", server_default="active", nullable=False
    )
    source_kind: Mapped[str] = mapped_column(
        String(16),
        default="",
        server_default="",
        nullable=False,
        comment="user_input/tool_output/card/reply",
    )
    reveal_count: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    last_revealed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)