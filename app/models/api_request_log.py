from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow
from app.models.usage import BigIntPK


class ApiRequestLog(Base):
    __tablename__ = "oh_api_request_log"
    __table_args__ = (
        Index("ix_api_reqlog_created", "created_at"),
        Index("ix_api_reqlog_terminal", "terminal", "created_at"),
        Index("ix_api_reqlog_auth", "auth_method", "created_at"),
        Index("ix_api_reqlog_key", "api_key_id", "created_at"),
        Index("ix_api_reqlog_device", "device_id", "created_at"),
        Index("ix_api_reqlog_account", "account_user_id", "created_at"),
        Index("ix_api_reqlog_model", "model_name", "created_at"),
        Index("ix_api_reqlog_status", "status_code", "created_at"),
        Index("ix_api_reqlog_request_id", "request_id"),
        {"comment": "对外接口（/v1 /open /account）请求审计日志"},
    )

    id: Mapped[int] = mapped_column(
        BigIntPK, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    request_id: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="请求 ID（与用量 request_id 对齐）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="请求开始时间"
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="请求结束时间"
    )
    ip: Mapped[str] = mapped_column(String(64), default="", nullable=False, comment="客户端 IP")
    user_agent: Mapped[str] = mapped_column(
        String(256), default="", nullable=False, comment="User-Agent"
    )
    device_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="设备 ID"
    )
    account_user_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="账号用户 ID"
    )
    api_key_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="所属 API Key ID"
    )
    api_key_prefix: Mapped[str] = mapped_column(
        String(24), default="", nullable=False, comment="API Key 前缀（展示用）"
    )
    auth_method: Mapped[str] = mapped_column(
        String(16),
        default="",
        nullable=False,
        comment="api_key/device_token/web_session/anonymous",
    )
    is_api_key: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否通过明文 API Key 直连"
    )
    terminal: Mapped[str] = mapped_column(
        String(16),
        default="",
        nullable=False,
        comment="app/workstation/web/open-api/account",
    )
    method: Mapped[str] = mapped_column(String(10), default="", nullable=False, comment="HTTP 方法")
    route: Mapped[str] = mapped_column(String(200), default="", nullable=False, comment="路由模板")
    path: Mapped[str] = mapped_column(String(300), default="", nullable=False, comment="请求路径")
    status_code: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="HTTP 状态码")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="耗时(ms)")
    stream: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, comment="是否流式响应")
    signed: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否带设备签名并通过校验"
    )
    auth_error: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="鉴权失败错误码"
    )
    model_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="模型名"
    )
    provider_key: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="模型 provider_key"
    )
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="输入 token")
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="输出 token")
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="总 token")
    usage_filled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否已关联用量"
    )
