from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow
from app.models.usage import BigIntPK


class EmailAudit(Base):
    """每一封进入发送流程的邮件一行（含失败；配置缺失拦截不落行）。"""

    __tablename__ = "oh_email_audit"
    __table_args__ = (
        Index("idx_email_audit_created", "created_at"),
        {"comment": "邮件发送审计"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True, comment="主键 ID")
    sender: Mapped[str] = mapped_column(String(255), nullable=False, comment="发信邮箱")
    recipient: Mapped[str] = mapped_column(String(512), nullable=False, comment="收件人(逗号分隔)")
    subject: Mapped[str] = mapped_column(String(255), nullable=False, comment="主题")
    body: Mapped[str] = mapped_column(Text, nullable=False, comment="邮件内容")
    template_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="ticket_payment_reminder/ticket_login_expired/ticket_grab_failed/budget_alert/test",
    )
    source: Mapped[str] = mapped_column(String(20), nullable=False, comment="system / manual")
    triggered_by: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="manual 时=API Key id 或用户标识；system 为 NULL"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", comment="pending/success/failed/skipped"
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True, comment="失败原因")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, comment="创建时间")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="发送成功时间")
