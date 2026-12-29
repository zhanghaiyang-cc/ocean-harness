#!/usr/bin/env bash
# 用 harness-evaluations skill 的通用引擎跑本目录的评测集。
# 额外参数会透传，例如：
#   ./evals/run.sh --smoke evals/smoke.ids
#   ./evals/run.sh --ids evals/core.ids --baseline my_old:run --adapter evals.adapter:run
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENGINE="${HARNESS_EVAL_ENGINE:-$HOME/.qoder/skills/harness-evaluations/scripts/run_eval.py}"

if [[ ! -f "$ENGINE" ]]; then
  echo "找不到评测引擎：$ENGINE" >&2
  echo "安装 skill：ln -s /path/to/harness-evaluations ~/.qoder/skills/harness-evaluations" >&2
  echo "或用 HARNESS_EVAL_ENGINE=/path/to/run_eval.py 指定" >&2
  exit 2
fi

cd "$ROOT"
exec uv run python "$ENGINE" \
  --cases evals/cases.jsonl \
  --checks evals.checks:check \
  --adapter evals.adapter:run \
  "$@"
