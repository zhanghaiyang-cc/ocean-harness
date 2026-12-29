from datetime import date, datetime

from sqlalchemy import BigInteger, Boolean, Date, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow

# SQLite only auto-increments an ``INTEGER PRIMARY KEY``; keep BIGINT on MySQL.
BigIntPK = BigInteger().with_variant(Integer, "sqlite")


class LlmUsageEvent(Base):
    """One row per real LLM call."""

    __tablename__ = "oh_llm_usage_event"
    __table_args__ = (
        Index("ix_usage_event_request_id", "request_id"),
        Index("ix_usage_event_stat_date", "stat_date"),
        Index("ix_usage_event_week_start", "week_start"),
        Index("ix_usage_event_stat_month", "stat_month"),
        Index("ix_usage_event_agent_date", "agent_id", "stat_date"),
        Index("ix_usage_event_scenario_date", "scenario_id", "stat_date"),
        Index("ix_usage_event_call_point_date", "call_point", "stat_date"),
        Index("ix_usage_event_session_time", "session_id", "occurred_at"),
        Index("ix_usage_event_user_date", "external_user_id", "stat_date"),
        Index("ix_usage_event_end_user_date", "end_user_id", "stat_date"),
        Index("ix_usage_event_api_key_date", "api_key_id", "stat_date"),
        Index("ix_usage_device_date", "device_id", "stat_date"),
        {"comment": "LLM 调用用量明细，一次真实调用一行"},
    )

    id: Mapped[int] = mapped_column(
        BigIntPK, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    request_id: Mapped[str] = mapped_column(String(32), nullable=False, comment="请求 ID")
    agent_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="智能体 ID")
    scenario_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="场景 ID")
    session_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="会话 ID")
    external_user_id: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="外部用户标识"
    )
    end_user_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="终端用户 ID（稳定标识，跨密钥重置不变）"
    )
    api_key_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="API Key ID"
    )
    device_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="设备 ID（设备令牌调用）"
    )
    call_point: Mapped[str] = mapped_column(String(40), default="", nullable=False, comment="调用点")
    plugin_id: Mapped[str] = mapped_column(String(80), default="", nullable=False, comment="插件 ID")
    provider_key: Mapped[str] = mapped_column(String(64), default="", nullable=False, comment="模型键")
    model_name: Mapped[str] = mapped_column(String(128), default="", nullable=False, comment="模型 ID")
    vendor: Mapped[str] = mapped_column(String(16), default="", nullable=False, comment="厂商标识")
    pricing_band: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, comment="计价时段（peak/off_peak）"
    )
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="输入 token 数")
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="输出 token 数")
    cache_read_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="缓存读取 token 数"
    )
    cache_creation_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="缓存写入 token 数"
    )
    reasoning_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="推理 token 数"
    )
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="总 token 数")
    input_price_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="输入单价（微元/百万 token）"
    )
    output_price_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="输出单价（微元/百万 token）"
    )
    cache_hit_price_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="缓存命中输入单价（微元/百万 token）"
    )
    amount_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="费用（微元）"
    )
    currency: Mapped[str] = mapped_column(String(8), default="CNY", nullable=False, comment="币种")
    usage_missing: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否缺失用量信息"
    )
    via_fallback: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否走了回退模型"
    )
    stream: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, comment="是否流式调用")
    status: Mapped[str] = mapped_column(String(16), default="ok", nullable=False, comment="调用状态")
    error: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="错误信息")
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="调用延迟（毫秒）")
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="调用发生时间")
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="统计日期")
    week_start: Mapped[date] = mapped_column(Date, nullable=False, comment="统计周起始日")
    stat_month: Mapped[str] = mapped_column(String(7), nullable=False, comment="统计月份（YYYY-MM）")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="记录创建时间"
    )


class VendorBalanceSnapshot(Base):
    """One vendor account balance reading, one row per currency."""

    __tablename__ = "oh_vendor_balance_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "account_key", "currency", "captured_at", name="uq_vendor_balance_snapshot"
        ),
        Index("ix_vendor_balance_account_time", "account_key", "captured_at"),
        Index("ix_vendor_balance_stat_date", "stat_date"),
        {"comment": "厂商账户余额快照"},
    )

    id: Mapped[int] = mapped_column(
        BigIntPK, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    vendor: Mapped[str] = mapped_column(String(16), default="deepseek", nullable=False, comment="厂商标识")
    account_key: Mapped[str] = mapped_column(String(64), nullable=False, comment="账户哈希")
    provider_key: Mapped[str] = mapped_column(String(64), default="", nullable=False, comment="账户代表模型键")
    currency: Mapped[str] = mapped_column(String(8), nullable=False, comment="币种")
    total_micro: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, comment="总余额（微元）")
    granted_micro: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, comment="赠金余额（微元）")
    topped_up_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="充值余额（微元）"
    )
    is_available: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="账户是否可用"
    )
    captured_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, comment="采集时间（UTC，按分钟截断）"
    )
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="统计日期")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="记录创建时间"
    )


class VendorBalanceState(Base):
    """Latest sync status for one provider, including failures."""

    __tablename__ = "oh_vendor_balance_state"
    __table_args__ = (
        Index("ix_vendor_balance_state_account", "account_key"),
        {"comment": "厂商余额同步状态"},
    )

    provider_key: Mapped[str] = mapped_column(
        String(64), primary_key=True, comment="模型键"
    )
    vendor: Mapped[str] = mapped_column(String(16), default="deepseek", nullable=False, comment="厂商标识")
    account_key: Mapped[str] = mapped_column(String(64), default="", nullable=False, comment="账户哈希")
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, comment="同步状态")
    is_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True, comment="账户是否可用")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近尝试时间")
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近成功时间")
    last_error: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="最近错误")
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="连续失败次数"
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="下次允许尝试时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False, comment="更新时间"
    )


class AgentRequestUsage(Base):
    """One row per chat request, a roll-up of its events."""

    __tablename__ = "oh_agent_request_usage"
    __table_args__ = (
        Index("ix_request_usage_session", "session_id"),
        Index("ix_request_usage_message", "message_id"),
        Index("ix_request_usage_agent_date", "agent_id", "stat_date"),
        Index("ix_request_usage_scenario_date", "scenario_id", "stat_date"),
        Index("ix_request_usage_user_date", "external_user_id", "stat_date"),
        Index("ix_request_usage_end_user_date", "end_user_id", "stat_date"),
        Index("ix_request_usage_api_key_date", "api_key_id", "stat_date"),
        Index("ix_request_usage_started_at", "started_at"),
        {"comment": "单次聊天请求的用量与费用汇总"},
    )

    request_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="请求 ID")
    session_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="会话 ID")
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="关联消息 ID")
    agent_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="智能体 ID")
    scenario_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="场景 ID")
    external_user_id: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="外部用户标识"
    )
    end_user_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="终端用户 ID（稳定标识，跨密钥重置不变）"
    )
    api_key_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="API Key ID"
    )
    pipeline: Mapped[str] = mapped_column(String(40), default="", nullable=False, comment="流水线名称")
    action: Mapped[str] = mapped_column(String(30), default="", nullable=False, comment="最终动作")
    status: Mapped[str] = mapped_column(String(16), default="ok", nullable=False, comment="请求状态")
    error: Mapped[str] = mapped_column(String(500), default="", nullable=False, comment="错误信息")
    llm_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="LLM 调用次数")
    fallback_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="回退调用次数")
    missing_usage_calls: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="缺失用量的调用次数"
    )
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="输入 token 数")
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="输出 token 数")
    cache_read_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="缓存读取 token 数"
    )
    cache_creation_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="缓存写入 token 数"
    )
    reasoning_tokens: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="推理 token 数"
    )
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="总 token 数")
    amount_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="费用合计（微元）"
    )
    currency: Mapped[str] = mapped_column(String(8), default="CNY", nullable=False, comment="币种")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="请求耗时（毫秒）")
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="开始时间")
    finished_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="结束时间")
    stat_date: Mapped[date] = mapped_column(Date, nullable=False, comment="统计日期")
    week_start: Mapped[date] = mapped_column(Date, nullable=False, comment="统计周起始日")
    stat_month: Mapped[str] = mapped_column(String(7), nullable=False, comment="统计月份（YYYY-MM）")


class TokenBudget(Base):
    __tablename__ = "oh_token_budget"
    __table_args__ = (
        UniqueConstraint(
            "scope", "agent_id", "scenario_id", "period", name="uq_token_budget_scope"
        ),
        {"comment": "token 用量预算"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键 ID")
    scope: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="预算范围（global/agent/scenario/relay）"
    )
    agent_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="智能体 ID")
    scenario_id: Mapped[str] = mapped_column(String(36), default="", nullable=False, comment="场景 ID")
    period: Mapped[str] = mapped_column(
        String(8), nullable=False, comment="预算周期（daily/weekly/monthly）"
    )
    metric: Mapped[str] = mapped_column(
        String(16), default="amount", nullable=False, comment="计量单位（amount 金额 / tokens）"
    )
    limit_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="预算上限（微元，metric=amount 时生效）"
    )
    limit_tokens: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="预算上限（token 数，metric=tokens 时生效）"
    )
    notify_emails: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="告警收件邮箱（逗号分隔）"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False, comment="更新时间"
    )


class TokenAlert(Base):
    __tablename__ = "oh_token_alert"
    __table_args__ = (
        Index("ix_token_alert_budget", "budget_id"),
        UniqueConstraint("budget_id", "period_key", name="uq_token_alert_period"),
        {"comment": "预算超限告警记录"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键 ID")
    budget_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属预算 ID")
    period_key: Mapped[str] = mapped_column(String(16), nullable=False, comment="周期标识")
    metric: Mapped[str] = mapped_column(
        String(16), default="amount", nullable=False, comment="计量单位（amount 金额 / tokens）"
    )
    used_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="已用金额（微元，metric=amount 时生效）"
    )
    limit_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="预算上限（微元，metric=amount 时生效）"
    )
    used_tokens: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="已用 token 数（metric=tokens 时生效）"
    )
    limit_tokens: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="预算上限（token 数，metric=tokens 时生效）"
    )
    recipients: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="收件人（逗号分隔）"
    )
    send_status: Mapped[str] = mapped_column(
        String(16), default="pending", nullable=False, comment="发送状态"
    )
    send_error: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="发送错误信息"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="创建时间"
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="发送时间")