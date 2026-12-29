from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, new_id, utcnow
from app.models.usage import BigIntPK


class Device(Base, TimestampMixin):
    __tablename__ = "oh_device"
    __table_args__ = (
        Index("ix_device_user_status", "user_id", "status"),
        Index("ix_device_api_key_status", "api_key_id", "status"),
        Index("ix_device_client_created", "client", "created_at"),
        UniqueConstraint("pubkey_fp", name="uq_device_pubkey_fp"),
        {"comment": "终端设备（App / 工作台设备密钥与登录记录）"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="设备 ID（UUID）"
    )
    user_id: Mapped[str] = mapped_column(
        String(36), nullable=False, comment="所属账号用户 ID（oh_end_user.id）"
    )
    api_key_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="解析到的默认 API Key ID"
    )
    client: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, comment="客户端：app/workstation"
    )
    platform: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, comment="平台：android/macos/windows"
    )
    device_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="设备名称"
    )
    model: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="设备型号"
    )
    os_version: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="系统版本"
    )
    app_version: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="客户端版本名"
    )
    app_version_code: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="客户端整数版本号"
    )
    package_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="App 包名"
    )
    cert_sha256: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="App 签名证书 SHA-256"
    )
    install_sha256: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="安装包 / 可执行文件 SHA-256"
    )
    install_hash_match: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="安装包哈希是否命中已发布版本"
    )
    pubkey_fp: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="设备公钥 SPKI DER 的 SHA-256（hex）"
    )
    pubkey_b64: Mapped[str] = mapped_column(
        String(1024), nullable=False, comment="设备公钥 SPKI DER（Base64）"
    )
    key_alg: Mapped[str] = mapped_column(
        String(16), default="ES256", nullable=False, comment="签名算法标识"
    )
    attestation_level: Mapped[str] = mapped_column(
        String(16), default="none", nullable=False, comment="hardware/software/none"
    )
    attestation_status: Mapped[str] = mapped_column(
        String(16), default="unverified", nullable=False, comment="verified/unverified/failed"
    )
    attestation_detail: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="证明校验详情"
    )
    attestation_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="硬件证明通过时间"
    )
    risk_level: Mapped[str] = mapped_column(
        String(16), default="normal", nullable=False, comment="normal/warning/high"
    )
    risk_flags: Mapped[list | None] = mapped_column(
        JSON, nullable=True, comment="风险标记列表"
    )
    status: Mapped[str] = mapped_column(
        String(16), default="active", nullable=False, comment="active/revoked"
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="吊销时间"
    )
    revoked_reason: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="吊销原因"
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近活跃时间"
    )
    last_ip: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="最近请求 IP"
    )


class DeviceEnrollSession(Base):
    __tablename__ = "oh_device_enroll_session"
    __table_args__ = (
        Index("ix_enroll_user_created", "user_id", "created_at"),
        {"comment": "设备入网待验证会话（密码通过后、发验证码前）"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="入网会话 ID"
    )
    session_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, comment="enrollId 明文哈希"
    )
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, comment="账号用户 ID")
    client: Mapped[str] = mapped_column(String(16), default="", nullable=False, comment="客户端")
    verified: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否已完成邮箱验证"
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="过期时间")
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="消费时间"
    )
    ip: Mapped[str] = mapped_column(String(64), default="", nullable=False, comment="发起 IP")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow,
        nullable=False,
        comment="创建时间",
    )


class DeviceChallenge(Base):
    __tablename__ = "oh_device_challenge"
    __table_args__ = (
        Index("ix_challenge_user_purpose", "user_id", "purpose", "expires_at"),
        Index("ix_challenge_expires", "expires_at"),
        {"comment": "设备入网 / 登录 challenge 与 WS 一次性 ticket"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="challenge ID"
    )
    purpose: Mapped[str] = mapped_column(
        String(24), default="enroll", nullable=False, comment="enroll/login/ws_ticket"
    )
    user_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="账号用户 ID")
    client: Mapped[str] = mapped_column(String(16), default="", nullable=False, comment="客户端")
    device_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="已知设备 ID")
    nonce: Mapped[str] = mapped_column(String(128), default="", nullable=False, comment="一次性随机数")
    ticket_hash: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="WS ticket 哈希"
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="过期时间")
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="消费时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow,
        nullable=False,
        comment="创建时间",
    )


class DeviceNonce(Base):
    __tablename__ = "oh_device_nonce"
    __table_args__ = (
        UniqueConstraint("device_id", "nonce", name="uq_device_nonce"),
        Index("ix_nonce_created", "created_at"),
        {"comment": "签名请求 nonce 防重放"},
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True, comment="主键")
    device_id: Mapped[str] = mapped_column(String(36), nullable=False, comment="设备 ID")
    nonce: Mapped[str] = mapped_column(String(64), nullable=False, comment="一次性随机数")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow,
        nullable=False,
        comment="创建时间",
    )


class DeviceEvent(Base):
    __tablename__ = "oh_device_event"
    __table_args__ = (
        Index("ix_device_event_user_created", "user_id", "created_at"),
        {"comment": "设备安全事件 / 通知"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="事件 ID"
    )
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, comment="账号用户 ID")
    device_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="目标设备 ID（空=账号全部）"
    )
    kind: Mapped[str] = mapped_column(String(32), default="", nullable=False, comment="事件类型")
    title: Mapped[str] = mapped_column(String(128), default="", nullable=False, comment="标题")
    body: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="内容")
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="附加数据")
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="已读时间")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow,
        nullable=False,
        comment="创建时间",
    )
