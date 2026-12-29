from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow
from app.models.usage import BigIntPK


class TraceScore(Base):
    """One row per high-value pipeline trace (failures, replans, low scores)."""

    __tablename__ = "oh_trace_score"
    __table_args__ = (
        Index("ix_trace_score_trace", "trace_id"),
        Index("ix_trace_score_created", "created_at"),
        Index("ix_trace_score_status_created", "status", "created_at"),
        Index("ix_trace_score_agent_created", "agent_id", "created_at"),
        Index("ix_trace_score_scenario_created", "scenario_id", "created_at"),
        {"comment": "Agent 流程 trace 评分（仅高价值记录）"},
    )

    id: Mapped[int] = mapped_column(
        BigIntPK, primary_key=True, autoincrement=True, comment="主键 ID"
    )
    trace_id: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="Langfuse trace ID（未接入时为空）"
    )
    request_id: Mapped[str] = mapped_column(
        String(32), default="", nullable=False, comment="请求 ID"
    )
    session_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="会话 ID"
    )
    message_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="首条回复消息 ID"
    )
    agent_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="智能体 ID"
    )
    scenario_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="场景 ID"
    )
    pipeline: Mapped[str] = mapped_column(
        String(60), default="ocean_pipeline_v2", nullable=False, comment="流水线名称"
    )
    status: Mapped[str] = mapped_column(
        String(32),
        default="ok",
        nullable=False,
        comment="ok/partial/stalled/failed/timeout/replan_exhausted/manual/cannot_complete",
    )
    score: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="总分 0-100")
    outcome_score: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="执行结果分"
    )
    retry_score: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="重试/重规划分"
    )
    latency_score: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="时长分")
    review_score: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="审查结论分"
    )
    replan_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="重规划次数"
    )
    step_total: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="计划步骤总数"
    )
    step_success: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="成功步骤数"
    )
    step_failed: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="失败步骤数"
    )
    duration_ms: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="整轮耗时（毫秒）"
    )
    entry_summary: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="进入评分原因摘要"
    )
    failed_step_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="失败步骤 ID 列表"
    )
    reviewer_verdict: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="审查结论摘要（issues[].code/step_id/detail）"
    )
    replan_history: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True, comment="每轮重规划摘要（round/issue_codes/replan_hint）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, comment="记录时间"
    )