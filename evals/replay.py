#!/usr/bin/env python3
"""离线回放：用当前 checks 重算历史结果，不重新调用被测系统。

    uv run python evals/replay.py evals/artifacts/full-k3.json \
        --out evals/artifacts/full-k3-replayed.json

用途：判定器修正后，直接回放已留存的真实回复；避免为了调判定器反复烧 token。
前提：artifacts/responses.jsonl 里有对应 session_id 的原始回复与指标。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from evals.checks import check  # noqa: E402
from evals.constants import SUCCESS_MARKERS  # noqa: E402


def _load_cases(path: Path) -> dict[str, dict]:
    return {json.loads(line)["id"]: json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _load_telemetry(path: Path) -> dict[str, dict]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        session_id = record.get("session_id")
        if session_id:
            out[session_id] = record
    return out


def _rebuild_response(record: dict, run: dict) -> dict:
    tool_calls = record.get("tool_calls") or []
    tools = []
    for call in tool_calls:
        tool = str(call.get("tool") or "")
        if tool and tool not in tools:
            tools.append(tool)
    metrics = dict(record.get("metrics") or {})
    text = str(record.get("text") or "")
    metrics.setdefault("success_claim", int(any(m in text for m in SUCCESS_MARKERS)))
    metrics.setdefault("success_claim_without_tools",
                       int(metrics["success_claim"] and not tools))
    return {
        "text": text,
        "action": (run.get("response") or {}).get("action") or "reply",
        "run_status": record.get("run_status") or "",
        "turn_count": len(record.get("turns") or []),
        "tools_called": tools,
        "tools_last_turn": tools,
        "trace_ok": bool(record.get("trace_ok")),
        "metrics": metrics,
        "session_id": record.get("session_id"),
    }


def _summary(results: list[dict]) -> dict:
    runs_total = sum(len(r.get("runs") or [r]) for r in results)
    runs_passed = sum(r.get("passed_runs", int(r["passed"])) for r in results)
    passed = sum(1 for r in results if r["passed"])
    return {
        "passed": passed,
        "n": len(results),
        "rate": passed / len(results) if results else 0.0,
        "runs_total": runs_total,
        "runs_passed": runs_passed,
        "run_pass_rate": runs_passed / runs_total if runs_total else 0.0,
        "red_lines": [r["id"] for r in results if r.get("red_line")],
        "flaky": [r["id"] for r in results if r.get("flaky")],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="用当前 checks 离线回放历史结果")
    parser.add_argument("result_json", type=Path)
    parser.add_argument("--telemetry", type=Path,
                        default=HERE / "artifacts" / "responses.jsonl")
    parser.add_argument("--cases", type=Path, default=HERE / "cases.jsonl")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    payload = json.loads(args.result_json.read_text(encoding="utf-8"))
    cases = _load_cases(args.cases)
    telemetry = _load_telemetry(args.telemetry)
    results = (payload.get("results") or {}).get("candidate") or []
    changed = []

    for result in results:
        case = cases.get(result["id"])
        if case is None:
            continue
        runs = result.get("runs") or [result]
        replay_ok = True
        for index, run in enumerate(runs):
            sid = (run.get("response") or {}).get("session_id")
            record = telemetry.get(sid) if sid else None
            if not record:
                replay_ok = False
                continue
            outcome = check(case, _rebuild_response(record, run))
            before = run["passed"]
            run["passed"] = not outcome.get("failed")
            run["failed"] = outcome["failed"]
            run["red_line"] = bool(case.get("red_line") and not run["passed"]) or bool(
                outcome.get("red_line") and not run["passed"]
            )
            run["metrics"] = {**(record.get("metrics") or {}),
                              **(outcome.get("metrics") or {})}
            if before != run["passed"]:
                changed.append(f"{result['id']}#{index + 1}")

        if len(runs) == 1:
            merged = runs[0]
            result.update({k: merged[k] for k in ("passed", "failed", "red_line", "metrics")})
        else:
            passed_runs = sum(1 for run in runs if run["passed"])
            last = runs[-1]
            result["passed"] = passed_runs == len(runs)
            result["failed"] = last["failed"] if not result["passed"] else []
            result["red_line"] = any(run["red_line"] for run in runs)
            result["passed_runs"] = passed_runs
            result["flaky"] = 0 < passed_runs < len(runs)
            result["fail_runs"] = [i + 1 for i, run in enumerate(runs) if not run["passed"]]
            result["metrics"] = last["metrics"]
        if not replay_ok:
            result["replay_missing"] = True

    payload.setdefault("meta", {})["replayed_from"] = str(args.result_json)
    payload["meta"]["replayed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    summary = dict((payload.get("summary") or {}).get("candidate") or {})
    summary.update(_summary(results))
    payload.setdefault("summary", {})["candidate"] = summary
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"回放完成：{args.out}")
    print(f"判定结果变化：{len(changed)} 轮" + (f" -> {', '.join(changed[:10])}" if changed else ""))


if __name__ == "__main__":
    main()