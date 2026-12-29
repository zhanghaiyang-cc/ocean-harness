from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id, utcnow


class EndUserAccount(Base, TimestampMixin):
    __tablename__ = "oh_end_user_account"
    __table_args__ = (
        Index("ix_end_user_account_phone", "phone"),
        {"comment": "终端用户账号（App / 工作台登录账号）"},
    )

    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_end_user.id", ondelete="CASCADE"),
        primary_key=True,
        comment="用户 ID（同 oh_end_user.id）",
    )
    nickname: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="昵称"
    )
    email: Mapped[str | None] = mapped_column(
        String(320), nullable=True, unique=True, comment="邮箱（小写归一化）"
    )
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="邮箱验证时间"
    )
    phone: Mapped[str | None] = mapped_column(
        String(20), nullable=True, unique=True, comment="手机号（预留）"
    )
    password_hash: Mapped[str] = mapped_column(
        String(255), default="", nullable=False, comment="密码哈希（bcrypt）"
    )
    status: Mapped[str] = mapped_column(
        String(16), default="active", nullable=False, comment="账号状态 active/disabled/cancelled"
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="账号注销时间（UTC）"
    )
    failed_login_attempts: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="连续登录失败次数"
    )
    locked_until: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="登录锁定截止时间"
    )
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近改密/重置时间"
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近登录时间"
    )
    allowed_agent_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="账号级可访问 Agent ID 列表（NULL 表示继承所属 Key）"
    )
    allowed_scenario_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="账号级可访问场景 ID 列表（NULL 表示继承所属 Key）"
    )
    allowed_provider_keys: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="账号级可转发模型 provider_key 列表（NULL 表示继承所属 Key）"
    )


class EndUserToken(Base):
    __tablename__ = "oh_end_user_token"
    __table_args__ = (
        Index("ix_end_user_token_user", "user_id"),
        Index("ix_end_user_token_family", "family_id"),
        Index("ix_token_device", "device_id"),
        Index("ix_token_user_type", "user_id", "token_type"),
        {"comment": "终端用户登录临时 token"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="主键 ID"
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("oh_end_user.id", ondelete="CASCADE"),
        nullable=False,
        comment="用户 ID",
    )
    client: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, comment="登录端 app/workstation/web"
    )
    token_type: Mapped[str] = mapped_column(
        String(16), default="legacy", nullable=False, comment="access/refresh/legacy"
    )
    device_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="绑定设备 ID（账号设备令牌）"
    )
    revoked_reason: Mapped[str] = mapped_column(
        String(32), default="", nullable=False, comment="吊销原因"
    )
    replaced_by: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="轮转后的新 token ID"
    )
    token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, comment="token 的 SHA-256 哈希"
    )
    family_id: Mapped[str] = mapped_column(
        String(36), default=new_id, nullable=False, comment="刷新链 ID"
    )
    family_started_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="刷新链起始时间"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, comment="过期时间"
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="吊销时间"
    )
    last_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近刷新时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="创建时间"
    )


class EmailVerificationCode(Base):
    __tablename__ = "oh_email_verification_code"
    __table_args__ = (
        Index("ix_email_code_email_scene", "email", "scene", "created_at"),
        {"comment": "邮箱验证码（注册 / 找回密码）"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="主键 ID"
    )
    email: Mapped[str] = mapped_column(
        String(320), nullable=False, comment="邮箱（小写归一化）"
    )
    scene: Mapped[str] = mapped_column(
        String(32), nullable=False, comment="场景 register/reset_password"
    )
    code_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="验证码 SHA-256 哈希"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, comment="过期时间"
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="消费时间"
    )
    attempts: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="校验尝试次数"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="创建时间"
    )
