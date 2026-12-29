from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id


class EndUserCancellation(Base, TimestampMixin):
    __tablename__ = "oh_end_user_cancellation"
    __table_args__ = (
        UniqueConstraint("original_email", "cancel_date", name="uq_cancel_email_day"),
        Index("ix_cancel_email", "original_email"),
        Index("ix_cancel_date", "cancel_date"),
        {"comment": "终端用户账号注销记录（原邮箱与注销日期）"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="注销记录 ID"
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_end_user.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        comment="被注销用户 ID",
    )
    original_email: Mapped[str] = mapped_column(
        String(320), nullable=False, comment="注销前规范化的原邮箱"
    )
    cancel_date: Mapped[str] = mapped_column(
        String(8), nullable=False, comment="注销自然日（Asia/Shanghai YYYYMMDD）"
    )
    cancelled_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, comment="注销时间（UTC）"
    )
