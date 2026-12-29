#!/usr/bin/env python3
"""生产会话遥测：只取聚合指标，不读取会话内容。

    uv run python evals/online_metrics.py --limit 300

输出：
- 会话量、平均消息数
- 单轮会话占比（放弃代理）
- 长会话（>=10 条消息）占比（绕圈/接管代理）
- 运行中未释放的 run 数
- 每日新增会话

真正的人机接管率、用户主动放弃率需要业务侧埋点；这里只给代理指标。
凭据复用 evals/.env.eval 的 OH_EVAL_BASE_URL / OH_EVAL_ADMIN_TOKEN（只读）。
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent


def _env() -> dict[str, str]:
    out: dict[str, str] = {}
    path = HERE / ".env.eval"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="生产会话聚合指标")
    parser.add_argument("--limit", type=int, default=300, help="最多拉取多少个会话")
    parser.add_argument("--exclude-user", default="eval-user",
                        help="排除评测账号，避免评测流量污染生产指标")
    parser.add_argument("--only-active", action="store_true",
                        help="只统计 status=active 的会话")
    args = parser.parse_args()

    env = _env()
    base = env.get("OH_EVAL_BASE_URL", "").rstrip("/")
    token = env.get("OH_EVAL_ADMIN_TOKEN", "")
    if not base or not token:
        raise SystemExit("缺少 OH_EVAL_BASE_URL 或 OH_EVAL_ADMIN_TOKEN；先跑 bootstrap")

    sessions: list[dict] = []
    offset = 0
    with httpx.Client(base_url=base, timeout=30, trust_env=False) as client:
        headers = {"Authorization": f"Bearer {token}"}
        while len(sessions) < args.limit:
            page = min(100, args.limit - len(sessions))
            response = client.get(
                "/api/sessions",
                headers=headers,
                params={"limit": page, "offset": offset},
            )
            if response.status_code != 200:
                raise SystemExit(f"拉取会话失败：HTTP {response.status_code} {response.text[:200]}")
            data = response.json()
            items = data.get("items") or []
            total = int(data.get("total") or 0)
            sessions.extend(items)
            offset += len(items)
            if not items or offset >= total:
                break

    if not sessions:
        raise SystemExit("没有会话数据")

    raw_count = len(sessions)
    if args.exclude_user:
        sessions = [s for s in sessions
                    if (s.get("external_user_id") or "") != args.exclude_user]
    excluded = raw_count - len(sessions)
    if args.only_active:
        sessions = [s for s in sessions if (s.get("status") or "") == "active"]
    if not sessions:
        raise SystemExit(f"排除 {args.exclude_user} 后没有会话数据")

    counts = [int(item.get("message_count") or 0) for item in sessions]
    one_turn = sum(1 for c in counts if c <= 2)
    long_sessions = sum(1 for c in counts if c >= 10)
    running = sum(1 for item in sessions if item.get("running_run_id"))
    days = Counter((item.get("created_at") or "")[:10] for item in sessions)
    statuses = Counter(item.get("status") or "unknown" for item in sessions)

    print(f"会话数：{len(sessions)}（拉取 {raw_count}，排除 {excluded}）")
    print(f"平均消息数：{sum(counts) / len(counts):.1f}")
    print(f"单轮会话占比（放弃代理）：{one_turn}/{len(sessions)} = {one_turn / len(sessions):.1%}")
    print(f"长会话（>=10 条）占比（绕圈/接管代理）：{long_sessions}/{len(sessions)} = {long_sessions / len(sessions):.1%}")
    print(f"运行中未释放的 run：{running}")
    print(f"状态分布：{dict(statuses)}")
    print("每日新增会话：")
    for day, count in sorted(days.items()):
        print(f"  {day or 'unknown':<12}{count}")
    print("\n注意：真正的人机接管率 / 主动放弃率需要业务埋点；以上是代理指标。")


if __name__ == "__main__":
    main()