from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow
from app.models.usage import BigIntPK


class IpBan(Base):
    __tablename__ = "oh_ip_ban"
    __table_args__ = (
        Index("ix_ip_ban_ip_released", "ip", "released_at"),
        Index("ix_ip_ban_active", "released_at", "expires_at"),
        Index("ix_ip_ban_banned_at", "banned_at"),
        {"comment": "IP 封禁记录（自动阶梯封禁 + 管理员手动封禁）"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    ip: Mapped[str] = mapped_column(String(64), nullable=False, comment="规范化后的封禁 IP")
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="来源：auto / manual"
    )
    category: Mapped[str] = mapped_column(
        String(32), default="", nullable=False, comment="触发类别：rate_limit / manual"
    )
    level: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="自动封禁档位 1..N；手动封禁为空"
    )
    reason: Mapped[str] = mapped_column(
        String(200), default="", nullable=False, comment="封禁原因"
    )
    duration_seconds: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="封禁时长（秒）；空表示永久"
    )
    banned_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="封禁开始时间"
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="到期时间；空表示永久"
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="解除时间；空表示仍在封禁（或未到期）"
    )
    release_reason: Mapped[str] = mapped_column(
        String(32), default="", nullable=False, comment="解除原因：expired / manual"
    )
    created_by: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="手动封禁操作人；自动封禁为空"
    )
    released_by: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="手动解封操作人"
    )
    detail: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="触发详情（请求数、窗口、样例路径等）"
    )
