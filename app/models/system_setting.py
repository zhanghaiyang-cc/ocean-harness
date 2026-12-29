from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow


class SystemSetting(Base):
    __tablename__ = "oh_system_setting"
    __table_args__ = {"comment": "系统设置键值表（如 App/工作台默认 Key）"}

    key: Mapped[str] = mapped_column(String(64), primary_key=True, comment="设置键")
    value: Mapped[object | None] = mapped_column(JSON, nullable=True, comment="设置值")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人管理员 ID")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False, comment="更新时间"
    )
