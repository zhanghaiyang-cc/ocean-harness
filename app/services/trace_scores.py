"""Trace scoring: compute a 0-100 score and persist only high-value rows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.base import utcnow
from app.models.trace_score import TraceScore

PIPELINE_NAME = "ocean_pipeline_v2"
DEFAULT_WEIGHTS: tuple[float, float, float, float] = (0.5, 0.2, 0.2, 0.1)
FAILED_STATUSES = {"failed", "invalid"}


def clamp(value: int, low: int = 0, high: int = 100) -> int:
    return max(low, min(high, value))


@dataclass(frozen=True)
class ScoreBreakdown:
    outcome: int
    retry: int
    latency: int
    review: int
    total: int


def _normalize_status(status: Any) -> str:
    value = str(status or "failed")
    return "failed" if value == "running" else value


class TraceScoreService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.weights = self._resolve_weights()

    @staticmethod
    def _resolve_weights() -> tuple[float, float, float, float]:
        weights = (
            float(settings.trace_score_w_outcome),
            float(settings.trace_score_w_retry),
            float(settings.trace_score_w_latency),
            float(settings.trace_score_w_review),
        )
        if abs(sum(weights) - 1.0) > 0.01:
            logger.warning(
                "trace score weights invalid: {}, fallback to {}", weights, DEFAULT_WEIGHTS
            )
            return DEFAULT_WEIGHTS
        return weights

    def compute(self, react: dict[str, Any], duration_ms: int) -> ScoreBreakdown:
        status = _normalize_status(react.get("status"))
        step_total = int(react.get("step_total") or 0)
        step_success = int(react.get("step_success") or 0)
        replan_count = int(react.get("replan_count") or 0)
        retry_total = int(react.get("retry_total") or 0)
        success_ratio = min(1.0, step_success / step_total) if step_total else 1.0

        if status in {"ok", "partial"}:
            outcome = 100 if step_total == 0 else round(60 + 40 * success_ratio)
        elif status in {"replan_exhausted", "stalled"}:
            outcome = round(40 * success_ratio)
        elif status in {"cannot_complete", "refused", "handoff"}:
            outcome = 20
        else:  # failed / timeout
            outcome = 0

        retry = clamp(100 - 40 * replan_count - 10 * retry_total)
        target = max(1, int(settings.trace_score_latency_target_ms))
        latency = 100 if duration_ms <= target else clamp(round(100 * target / duration_ms))
        review = self._review_score(react.get("review_verdict"))

        w = self.weights
        total = round(w[0] * outcome + w[1] * retry + w[2] * latency + w[3] * review)
        return ScoreBreakdown(
            outcome=outcome, retry=retry, latency=latency, review=review, total=total
        )

    @staticmethod
    def _review_score(verdict: Any) -> int:
        if not isinstance(verdict, dict) or not verdict:
            return 100
        if bool(verdict.get("passed", True)):
            if str(verdict.get("sufficiency") or "complete") == "partial":
                return 80
            return 100
        issues = [item for item in verdict.get("issues") or [] if isinstance(item, dict)]
        blocking = sum(
            1 for item in issues if str(item.get("severity") or "blocking") == "blocking"
        )
        warning = sum(1 for item in issues if str(item.get("severity")) == "warning")
        return clamp(100 - 20 * blocking - 10 * warning)

    async def record(
        self,
        *,
        ctx: Any = None,
        outcome: Any,
        duration_ms: int,
        request_id: str = "",
        trace_id: str = "",
        session_id: str = "",
        message_id: int | None = None,
        agent_id: str = "",
        scenario_id: str = "",
    ) -> TraceScore | None:
        metadata = getattr(outcome, "runtime_metadata", None)
        react_raw = metadata.get("react") if isinstance(metadata, dict) else None
        react = react_raw if isinstance(react_raw, dict) else {}
        status = _normalize_status(react.get("status"))
        breakdown = self.compute(react, duration_ms)
        replan_count = int(react.get("replan_count") or 0)
        if (
            status == "ok"
            and replan_count <= 0
            and breakdown.total >= settings.trace_score_persist_threshold
        ):
            return None

        verdict = react.get("review_verdict")
        verdict_summary = self._verdict_summary(verdict)
        fields: dict[str, Any] = {
            "trace_id": trace_id or "",
            "request_id": request_id or "",
            "session_id": session_id or "",
            "message_id": message_id,
            "agent_id": agent_id or str(getattr(ctx, "agent_id", "") or ""),
            "scenario_id": scenario_id or str(getattr(ctx, "scenario_id", "") or ""),
            "pipeline": PIPELINE_NAME,
            "status": status,
            "score": breakdown.total,
            "outcome_score": breakdown.outcome,
            "retry_score": breakdown.retry,
            "latency_score": breakdown.latency,
            "review_score": breakdown.review,
            "replan_count": replan_count,
            "step_total": int(react.get("step_total") or 0),
            "step_success": int(react.get("step_success") or 0),
            "step_failed": int(react.get("step_failed") or 0),
            "duration_ms": int(duration_ms),
            "entry_summary": self._entry_summary(
                verdict, react, status=status, replan_count=replan_count, total=breakdown.total
            ),
            "failed_step_ids": self._failed_step_ids(react) or None,
            "reviewer_verdict": verdict_summary,
            "replan_history": list(react.get("replan_history") or []) or None,
            "created_at": utcnow(),
        }

        row: TraceScore | None = None
        if trace_id:
            row = (
                await self.session.execute(
                    select(TraceScore).where(TraceScore.trace_id == trace_id)
                )
            ).scalars().first()
        if row is not None:
            for key, value in fields.items():
                setattr(row, key, value)
        else:
            row = TraceScore(**fields)
            self.session.add(row)
        await self.session.flush()
        logger.info(
            "trace score persisted: trace_id={} score={} status={}",
            fields["trace_id"],
            breakdown.total,
            status,
        )
        return row

    _ENTRY_HEAD = {
        "partial": "审查判定部分充分",
        "stalled": "执行停滞",
        "cannot_complete": "判定无法完成",
        "refused": "拒答终止",
        "handoff": "转人工终止",
        "timeout": "执行超时",
        "failed": "执行失败",
    }

    def _entry_summary(
        self,
        verdict: Any,
        react: dict[str, Any],
        *,
        status: str,
        replan_count: int,
        total: int,
    ) -> str:
        if status == "ok":
            head = (
                f"重规划 {replan_count} 次后恢复"
                if replan_count > 0
                else f"评分偏低（{total} 分）"
            )
        elif status == "replan_exhausted":
            head = f"重规划 {replan_count} 次耗尽" if replan_count > 0 else "重规划耗尽"
        else:
            head = self._ENTRY_HEAD.get(status, status or "异常")
        detail = self._entry_detail(verdict, react)
        return f"{head}：{detail}"[:500] if detail else head[:500]

    @staticmethod
    def _entry_detail(verdict: Any, react: dict[str, Any]) -> str:
        if isinstance(verdict, dict):
            if str(verdict.get("sufficiency") or "") == "partial":
                for caveat in verdict.get("caveats") or []:
                    text = str(caveat).strip()
                    if text:
                        return text
            for issue in verdict.get("issues") or []:
                if not isinstance(issue, dict):
                    continue
                if str(issue.get("severity") or "blocking") != "blocking":
                    continue
                text = str(issue.get("detail") or issue.get("code") or "")
                if text:
                    return text
        return str(react.get("error") or "")

    @staticmethod
    def _failed_step_ids(react: dict[str, Any]) -> list[str]:
        ids: list[str] = []
        for item in react.get("step_results") or []:
            if not isinstance(item, dict) or item.get("status") not in FAILED_STATUSES:
                continue
            step_id = str(item.get("step_id") or "")
            if step_id and step_id not in ids:
                ids.append(step_id)
        return ids

    @staticmethod
    def _verdict_summary(verdict: Any) -> dict[str, Any] | None:
        if not isinstance(verdict, dict) or not verdict:
            return None
        issues = [
            {
                "step_id": str(item.get("step_id") or ""),
                "code": str(item.get("code") or ""),
                "severity": str(item.get("severity") or "blocking"),
                "detail": str(item.get("detail") or ""),
            }
            for item in verdict.get("issues") or []
            if isinstance(item, dict)
        ]
        caveats = verdict.get("caveats") or []
        if isinstance(caveats, str):
            caveats = [caveats]
        return {
            "passed": bool(verdict.get("passed", True)),
            "sufficiency": str(verdict.get("sufficiency") or "complete"),
            "caveats": [str(item) for item in caveats],
            "source": str(verdict.get("source") or ""),
            "issues": issues,
        }