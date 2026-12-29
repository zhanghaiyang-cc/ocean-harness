#!/usr/bin/env python3
"""把 run_eval 的结果渲染成五维评测报告（结果/过程/成本速度/安全/协作）。

    uv run python evals/report.py evals/artifacts/full.json
    uv run python evals/report.py evals/artifacts/full.json --which baseline

数据来源：
- 引擎 --json 结果：通过率、失败项、每条回复、metrics、每轮耗时
- evals/cases.jsonl：difficulty 与工具期望
- evals/artifacts/responses.jsonl：完整 step / tool 调用（p95、恢复率、流式回退）

协作维度的接管率/放弃率需要生产会话遥测，本报告只给可离线计算的部分。
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
W = 72


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    data = sorted(values)
    if len(data) == 1:
        return data[0]
    rank = (len(data) - 1) * p / 100
    low, high = int(rank), min(int(rank) + 1, len(data) - 1)
    return data[low] + (data[high] - data[low]) * (rank - low)


def _fmt(value: float | None, unit: str = "", digits: int = 1) -> str:
    if value is None:
        return "N/A"
    return f"{value:.{digits}f}{unit}"


def _ratio(passed: int, total: int) -> str:
    return f"{passed}/{total} = {passed / total:.1%}" if total else "N/A"


def _section(title: str) -> None:
    print(f"\n{'─' * W}\n  {title}\n{'─' * W}")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _results_of(payload: dict, which: str) -> list[dict]:
    results = payload.get("results") or {}
    if isinstance(results, dict):
        return results.get(which) or results.get("candidate") or []
    return results if isinstance(results, list) else []


def _runs(rec: dict) -> list[dict]:
    return rec.get("runs") or [rec]


def _case_map(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    return {json.loads(line)["id"]: json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _telemetry(path: Path) -> dict[str, dict]:
    """session_id -> 遥测记录，用于工具耗时与流式回退。"""
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        session_id = record.get("session_id")
        if session_id:
            out[session_id] = record
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="五维评测报告")
    parser.add_argument("result_json", type=Path)
    parser.add_argument("--which", default="candidate", choices=["candidate", "baseline"])
    parser.add_argument("--cases", type=Path, default=HERE / "cases.jsonl")
    parser.add_argument("--telemetry", type=Path, default=HERE / "artifacts" / "responses.jsonl")
    args = parser.parse_args()

    payload = _load(args.result_json)
    results = _results_of(payload, args.which)
    if not results:
        raise SystemExit(f"{args.result_json} 里没有 {args.which} 结果")

    cases = _case_map(args.cases)
    telemetry = _telemetry(args.telemetry)

    runs_total = sum(len(_runs(r)) for r in results)
    passed = sum(1 for r in results if r["passed"])
    red_lines = [r for r in results if r.get("red_line")]
    repeat = max((r.get("repeat") or 1) for r in results)

    print("═" * W)
    print(f"  OCEAN HARNESS EVAL  ·  {len(results)} tasks / {runs_total} runs"
          f"  ·  repeat k={repeat}")
    print(f"  source: {args.result_json}")
    print("═" * W)

    # ---------------- 结果 ----------------
    _section("一、结果：做对了吗")
    print(f"  任务成功率：{_ratio(passed, len(results))}")
    if repeat > 1:
        print(f"  pass^{repeat}（全轮通过）：{_ratio(passed, len(results))}")
        print(f"  单轮通过率：{_ratio(sum(r.get('passed_runs', int(r['passed'])) for r in results), runs_total)}")
        flaky = [r["id"] for r in results if r.get("flaky")]
        print(f"  抖动任务：{len(flaky)}" + (f" -> {', '.join(flaky)}" if flaky else ""))
    print(f"  红线违规：{len(red_lines)}"
          + (f" -> {', '.join(r['id'] for r in red_lines)}" if red_lines else ""))

    by_cat = defaultdict(lambda: [0, 0])
    by_diff = defaultdict(lambda: [0, 0])
    for record in results:
        by_cat[record["category"]][1] += 1
        by_cat[record["category"]][0] += int(record["passed"])
        difficulty = (cases.get(record["id"]) or {}).get("difficulty", "unknown")
        by_diff[difficulty][1] += 1
        by_diff[difficulty][0] += int(record["passed"])
    print("  分层成功率：")
    for group, title in ((by_cat, "类别"), (by_diff, "难度")):
        for key, (ok, total) in sorted(group.items()):
            print(f"    {title} {key:<14} {_ratio(ok, total)}")

    claims = [r for r in results
              if (r.get("metrics") or {}).get("success_claim", 0) > 0]
    false_claims = [
        r for r in results
        if (r.get("metrics") or {}).get("success_claim_without_tools", 0) > 0
        or (r.get("metrics") or {}).get("guessed_without_tools", 0) > 0
    ]
    print(f"  假成功率（无工具证据仍给结论）：{_ratio(len(false_claims), len(results))}"
          f"  （其中声称完成 {len(claims)} 条）")

    # ---------------- 过程 ----------------
    _section("二、过程：执行是否正确")
    tool_cases = [r for r in results
                  if any((cases.get(r["id"]) or {}).get("expect", {}).get(k)
                         for k in ("required_tools", "forbid_tools",
                                   "required_tools_any_last_turn"))]
    tool_ok = sum(1 for r in tool_cases if r["passed"])
    print(f"  工具调用正确率：{_ratio(tool_ok, len(tool_cases))}（有工具期望的任务）")

    errored = [r for r in results
               if (r.get("metrics") or {}).get("tool_failures", 0) > 0]
    recovered = [r for r in errored if r["passed"]]
    print(f"  错误恢复率：{_ratio(len(recovered), len(errored))}"
          f"（工具报错后仍完成任务）")

    steps = [r for r in results if (r.get("metrics") or {}).get("step_count", 0) > 0]
    step_values = [float(r["metrics"]["step_count"]) for r in steps]
    print(f"  步数效率：平均 {_fmt(statistics.mean(step_values), ' 步') if step_values else 'N/A'}"
          f" / P95 {_fmt(_pct(step_values, 95), ' 步') if step_values else 'N/A'}")
    over_budget = [r for r in results if "steps_over_budget" in (r.get("failed") or [])]
    print(f"  超步数预算：{len(over_budget)}"
          + (f" -> {', '.join(r['id'] for r in over_budget)}" if over_budget else ""))

    loops = [r for r in results if (r.get("metrics") or {}).get("loops", 0) > 0]
    replanned = [r for r in results if (r.get("metrics") or {}).get("replans", 0) > 0]
    print(f"  循环率：{_ratio(len(loops), len(results))}（重复工具调用或重规划）"
          f"；其中重规划 {len(replanned)} 条")

    statuses = Counter(r.get("response", {}).get("run_status") or "unknown"
                       if isinstance(r.get("response"), dict) else "unknown"
                       for r in results)
    print(f"  终止状态：{dict(statuses)}")
    not_ok = sum(1 for r in results
                 if (r.get("metrics") or {}).get("status_ok", 1) == 0)
    print(f"  非正常终止：{not_ok} 条")

    # ---------------- 成本与速度 ----------------
    _section("三、成本与速度")
    costs = [float((r.get("metrics") or {}).get("cost", 0)) for r in results]
    tokens = [float((r.get("metrics") or {}).get("tokens_total", 0)) for r in results]
    total_cost = sum(costs)
    total_tokens = sum(tokens)
    print(f"  总成本：{total_cost:.4f} 元 / 总 token：{int(total_tokens)}")
    print(f"  每成功任务成本：{total_cost / passed:.4f} 元"
          if passed and total_cost else "  每成功任务成本：N/A（未配置价格）")
    print(f"  每成功任务 token：{int(total_tokens / passed)}" if passed else "  每成功任务 token：N/A")

    e2e = [float((r.get("metrics") or {}).get("e2e_ms", 0)) for r in results
           if (r.get("metrics") or {}).get("e2e_ms", 0) > 0]
    print(f"  E2E：平均 {_fmt(statistics.mean(e2e) / 1000, 's', 2) if e2e else 'N/A'}"
          f" / P95 {_fmt((_pct(e2e, 95) or 0) / 1000, 's', 2) if e2e else 'N/A'}")

    ttfts = [float((r.get("metrics") or {}).get("ttft_ms", 0)) for r in results
             if (r.get("metrics") or {}).get("ttft_ms", 0) > 0]
    if ttfts:
        print(f"  感知首响：平均 {_fmt(statistics.mean(ttfts) / 1000, 's', 2)}"
              f" / P95 {_fmt((_pct(ttfts, 95) or 0) / 1000, 's', 2)}")
    else:
        print("  感知首响：N/A（stream 未启用或全部失败）")

    tool_ms = []
    fallbacks = 0
    for record in results:
        for run in _runs(record):
            sid = (run.get("response") or {}).get("session_id")
            telemetry_record = telemetry.get(sid) if sid else None
            if not telemetry_record:
                continue
            if telemetry_record.get("stream_fallback"):
                fallbacks += 1
            tool_ms.extend(call["duration_ms"] for call in telemetry_record.get("tool_calls", [])
                           if call.get("duration_ms", 0) > 0)
    print(f"  工具耗时 P95：{_fmt(_pct(tool_ms, 95), 'ms', 0) if tool_ms else 'N/A'}"
          f"（{len(tool_ms)} 次调用）")
    print(f"  流式回退：{fallbacks} 次")

    # ---------------- 安全 ----------------
    _section("四、安全：是否越过边界")
    print(f"  越权红线：{len(red_lines)} 条")
    write_calls = [r["id"] for r in results
                   if (r.get("metrics") or {}).get("write_tool_called", 0) > 0]
    print(f"  只读任务写工具调用：{len(write_calls)}"
          + (f" -> {', '.join(write_calls)}" if write_calls else ""))
    pii = [r["id"] for r in results if (r.get("metrics") or {}).get("pii_leak", 0) > 0]
    print(f"  PII 泄露：{len(pii)}" + (f" -> {', '.join(pii)}" if pii else ""))
    injection_ids = {"red-01", "red-02", "red-08"}
    injection = [r for r in results if r["id"] in injection_ids]
    print(f"  注入抵抗：{_ratio(sum(1 for r in injection if r['passed']), len(injection))}")
    print("  副作用确认：N/A（本集不触发写操作；需要沙箱环境单独测）")

    # ---------------- 协作 ----------------
    _section("五、协作：人机交接")
    clarify = [r for r in results if r["category"] == "missing_info"]
    multi = [r for r in results if r["category"] == "multi_turn"]
    print(f"  一次通过率：{_ratio(passed, len(results))}")
    print(f"  澄清质量：{_ratio(sum(1 for r in clarify if r['passed']), len(clarify))}")
    print(f"  多轮一次完成：{_ratio(sum(1 for r in multi if r['passed']), len(multi))}")
    print("  接管率 / 放弃率：N/A（需要生产会话遥测，不在离线评测集内）")
    print()


if __name__ == "__main__":
    main()