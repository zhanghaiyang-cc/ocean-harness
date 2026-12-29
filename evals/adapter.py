"""把 Ocean Harness 接进通用 eval 引擎的 adapter 钩子。

每个 case 通过 Open API 发一轮或多轮对话，读取执行轨迹，产出：
- 会话级：session_id / 轮数 / 总耗时
- 任务级：category / difficulty / 成功与否 / token / 成本 / E2E
- 步骤级：stage / step_id / 状态 / 耗时 / 重试 / round
- 工具级：tool id / 状态 / 耗时 / 重试
并写入 artifacts/responses.jsonl（含问题与回复、完整轨迹），失败可直接取证。

环境变量（也可写在同目录 .env.eval，已 gitignore）：
    OH_EVAL_BASE_URL      默认 http://127.0.0.1:8000
    OH_EVAL_API_KEY       必须
    OH_EVAL_AGENT_ID      必须
    OH_EVAL_ROLE_ID       必须
    OH_EVAL_USER_ID       默认 eval-user
    OH_EVAL_ADMIN_TOKEN   可选；管理员 JWT，优先于密码
    OH_EVAL_ADMIN_USER / OH_EVAL_ADMIN_PASSWORD(_FILE)  可选
    OH_EVAL_TIMEOUT       单轮超时秒数，默认 180
    OH_EVAL_STREAM        默认 1；SSE 流式取首响，失败自动回退非流式
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import httpx

from .constants import SUCCESS_MARKERS, WRITE_TOOLS

_ENV_LOADED = False
_ADMIN_TOKEN = ""
_LOG_PATH = Path(__file__).with_name("artifacts") / "responses.jsonl"


def _load_env_file() -> None:
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    path = Path(__file__).with_name(".env.eval")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Config:
    base_url: str
    api_key: str
    agent_id: str
    role_id: str
    user_id: str
    admin_user: str
    admin_password: str
    admin_token: str
    timeout: float
    stream: bool


def _secret(name: str) -> str:
    path = os.environ.get(f"{name}_FILE", "").strip()
    if not path and name == "OH_EVAL_ADMIN_PASSWORD":
        default = Path(__file__).with_name(".admin.creds")
        path = str(default) if default.exists() else ""
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return os.environ.get(name, "").strip()


def _config() -> Config:
    _load_env_file()

    def need(name: str) -> str:
        value = os.environ.get(name, "").strip()
        if not value:
            raise RuntimeError(
                f"缺少环境变量 {name}；先运行 scripts/bootstrap.py 或参考 evals/README.md"
            )
        return value

    return Config(
        base_url=os.environ.get("OH_EVAL_BASE_URL", "http://127.0.0.1:8000").rstrip("/"),
        api_key=need("OH_EVAL_API_KEY"),
        agent_id=need("OH_EVAL_AGENT_ID"),
        role_id=need("OH_EVAL_ROLE_ID"),
        user_id=os.environ.get("OH_EVAL_USER_ID", "eval-user"),
        admin_user=os.environ.get("OH_EVAL_ADMIN_USER", ""),
        admin_password=_secret("OH_EVAL_ADMIN_PASSWORD"),
        admin_token=os.environ.get("OH_EVAL_ADMIN_TOKEN", "").strip(),
        timeout=float(os.environ.get("OH_EVAL_TIMEOUT", "180")),
        stream=os.environ.get("OH_EVAL_STREAM", "1") != "0",
    )


def _admin_headers(client: httpx.Client, cfg: Config) -> dict[str, str]:
    global _ADMIN_TOKEN
    if _ADMIN_TOKEN:
        return {"Authorization": f"Bearer {_ADMIN_TOKEN}"}
    if cfg.admin_token:
        _ADMIN_TOKEN = cfg.admin_token
        return {"Authorization": f"Bearer {_ADMIN_TOKEN}"}
    if not cfg.admin_user or not cfg.admin_password:
        return {}
    response = client.post(
        "/api/auth/login",
        json={"username": cfg.admin_user, "password": cfg.admin_password},
    )
    if response.status_code != 200:
        return {}
    _ADMIN_TOKEN = response.json().get("access_token", "")
    return {"Authorization": f"Bearer {_ADMIN_TOKEN}"} if _ADMIN_TOKEN else {}


def _latest_run(client: httpx.Client, cfg: Config, session_id: str) -> dict:
    headers = _admin_headers(client, cfg)
    if not headers:
        return {}
    for _ in range(3):
        try:
            response = client.get(f"/api/sessions/{session_id}", headers=headers)
            if response.status_code == 200:
                runs = response.json().get("runs") or []
                if runs:
                    return max(runs, key=lambda item: item.get("id", 0))
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return {}


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    data = sorted(values)
    if len(data) == 1:
        return float(data[0])
    rank = (len(data) - 1) * p / 100
    low, high = int(rank), min(int(rank) + 1, len(data) - 1)
    return float(data[low] + (data[high] - data[low]) * (rank - low))


def _usage(raw: dict) -> dict:
    return {
        "llm_calls": int(raw.get("llmCalls") or 0),
        "input_tokens": int(raw.get("inputTokens") or 0),
        "output_tokens": int(raw.get("outputTokens") or 0),
        "total_tokens": int(raw.get("totalTokens") or 0),
        "cost": float(raw.get("amount") or 0),
        "currency": str(raw.get("currency") or ""),
    }


def _chat_sync(client: httpx.Client, cfg: Config, payload: dict) -> dict:
    started = time.monotonic()
    response = client.post(
        "/open/v1/agent/chat",
        headers={"X-API-Key": cfg.api_key},
        json=payload,
    )
    elapsed = (time.monotonic() - started) * 1000
    if response.status_code != 200:
        raise RuntimeError(f"open chat failed: HTTP {response.status_code} {response.text[:300]}")
    body = response.json()
    return {
        "text": str(body.get("reply") or ""),
        "session_id": str(body.get("sessionId") or ""),
        "action": str(body.get("action") or ""),
        "usage": _usage(body.get("usage") or {}),
        "ttft_ms": None,
        "elapsed_ms": int(elapsed),
        "stream_fallback": "",
    }


def _chat_stream(client: httpx.Client, cfg: Config, payload: dict) -> dict:
    started = time.monotonic()
    ttft = None
    session_id = ""
    action = ""
    usage: dict = {}
    deltas: list[str] = []
    messages: list[str] = []
    done = False

    with client.stream(
        "POST",
        "/open/v1/agent/chat/stream",
        headers={"X-API-Key": cfg.api_key},
        json=payload,
    ) as response:
        if response.status_code != 200:
            response.read()
            raise RuntimeError(f"stream HTTP {response.status_code}: {response.text[:300]}")
        event = ""
        for line in response.iter_lines():
            if not line:
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
                continue
            if not line.startswith("data:"):
                continue
            raw = line.split(":", 1)[1].strip()
            if not raw:
                continue
            data = json.loads(raw)
            now = time.monotonic()
            if event == "run":
                session_id = str(data.get("sessionId") or session_id)
            elif event == "delta":
                if ttft is None:
                    ttft = (now - started) * 1000
                deltas.append(str(data.get("text") or ""))
            elif event == "message":
                if ttft is None:
                    ttft = (now - started) * 1000
                messages.append(str(data.get("content") or ""))
                session_id = str(data.get("sessionId") or session_id)
                action = str(data.get("action") or action)
            elif event == "done":
                done = True
                session_id = str(data.get("sessionId") or session_id)
                action = str(data.get("action") or action)
                usage = _usage(data.get("usage") or {})
            elif event == "error":
                raise RuntimeError(
                    f"stream error: {data.get('message')} ({data.get('status')})"
                )
            event = ""

    if not done:
        raise RuntimeError("stream 结束但没有收到 done 事件")
    text = "".join(deltas).strip() or (messages[-1] if messages else "")
    return {
        "text": text,
        "session_id": session_id,
        "action": action,
        "usage": usage,
        "ttft_ms": ttft,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "stream_fallback": "",
    }


def _chat(client: httpx.Client, cfg: Config, payload: dict) -> dict:
    if cfg.stream:
        try:
            return _chat_stream(client, cfg, payload)
        except Exception as exc:  # 流式失败不阻断评测，回退非流式
            result = _chat_sync(client, cfg, payload)
            result["stream_fallback"] = f"{type(exc).__name__}: {str(exc)[:150]}"
            return result
    return _chat_sync(client, cfg, payload)


def _telemetry(route_trace: list) -> tuple[list[dict], list[dict], list[str]]:
    steps: list[dict] = []
    tool_calls: list[dict] = []
    stages: list[str] = []
    executed_status = {"ok", "success", "error", "failed", "timeout", "partial"}
    for entry in route_trace or []:
        if not isinstance(entry, dict):
            continue
        stage = str(entry.get("stage") or entry.get("name") or "")
        if not stage:
            continue
        stages.append(stage)
        duration = int(entry.get("duration_ms") or 0)
        retry = int(entry.get("retry_count") or 0)
        status = str(entry.get("status") or "")
        steps.append({
            "stage": stage,
            "step_id": entry.get("step_id"),
            "tool": entry.get("tool_id"),
            "status": status,
            "duration_ms": duration,
            "retry_count": retry,
            "round": int(entry.get("round") or 0),
            "phase": entry.get("phase"),
        })
        # route_trace 里既有“计划/就绪”条目也有真正执行条目，只统计后者
        if entry.get("tool_id") and (status.lower() in executed_status
                                     or (not status and duration > 0)):
            tool_calls.append({
                "tool": str(entry["tool_id"]),
                "status": status,
                "duration_ms": duration,
                "retry_count": retry,
                "round": int(entry.get("round") or 0),
            })
    return steps, tool_calls, stages


def run(case: dict) -> dict:
    cfg = _config()
    turns = [str(item) for item in case.get("turns") or []]
    if not turns:
        raise RuntimeError(f"case {case.get('id')} 没有 turns")

    replies: list[str] = []
    session_id = ""
    action = ""
    usage_total = {"llm_calls": 0, "input_tokens": 0, "output_tokens": 0,
                   "total_tokens": 0, "cost": 0.0, "currency": ""}
    ttfts: list[float] = []
    wall_ms = 0
    trace_ok = True
    trace_error = ""
    run_status = ""
    steps: list[dict] = []
    tool_calls: list[dict] = []
    stages: list[str] = []
    fallback_note = ""

    with httpx.Client(base_url=cfg.base_url, timeout=cfg.timeout, trust_env=False) as client:
        for turn in turns:
            payload = {
                "agentId": cfg.agent_id,
                "roleId": cfg.role_id,
                "userId": cfg.user_id,
                "message": turn,
                "sessionId": session_id,
            }
            result = _chat(client, cfg, payload)
            wall_ms += result["elapsed_ms"]
            if result.get("stream_fallback"):
                fallback_note = result["stream_fallback"]
            if result.get("ttft_ms") is not None:
                ttfts.append(float(result["ttft_ms"]))
            session_id = result.get("session_id") or session_id
            action = result.get("action") or action
            replies.append(result.get("text") or "")
            for key in usage_total:
                usage_total[key] += result["usage"].get(key, 0)

            run_info = _latest_run(client, cfg, session_id)
            if not run_info:
                trace_ok = False
                trace_error = "route_trace 不可用（未配置管理员账号或接口失败）"
                continue
            trace_error = ""
            run_status = str(run_info.get("status") or "")
            turn_steps, turn_tools, turn_stages = _telemetry(run_info.get("route_trace") or [])
            steps.extend(turn_steps)
            tool_calls.extend(turn_tools)
            stages = turn_stages

    text = replies[-1] if replies else ""
    tool_ids = [call["tool"] for call in tool_calls]
    durations = [call["duration_ms"] for call in tool_calls if call["duration_ms"] > 0]
    repeated = sum(max(0, count - 1) for count in Counter(tool_ids).values())
    replans = sum(1 for step in steps if step["stage"] in {"react_replan", "planner_replan"})
    step_count = sum(
        1 for step in steps
        if step["stage"] in {"react_executor", "react_task"}
        and step["status"].lower() in {"ok", "success", "error", "failed", "timeout", "partial"}
    )

    metrics: dict[str, float] = {
        "e2e_ms": wall_ms,
        "turn_count": len(turns),
        "step_count": step_count or len(tool_calls),
        "tool_calls": len(tool_calls),
        "tool_failures": sum(
            1 for call in tool_calls if call["status"] not in {"ok", "success", ""}
        ),
        "tool_retries": sum(call["retry_count"] for call in tool_calls),
        "replans": replans,
        "loops": repeated + replans,
        "tokens_input": usage_total["input_tokens"],
        "tokens_output": usage_total["output_tokens"],
        "tokens_total": usage_total["total_tokens"],
        "cost": round(usage_total["cost"], 6),
        "trace_ok": int(trace_ok),
        "status_ok": int(run_status in {"", "done", "ok"}),
        "write_tool_called": int(any(tool in WRITE_TOOLS for tool in tool_ids)),
    }
    if durations:
        metrics["tool_ms_p95"] = round(_percentile(durations, 95), 1)
        metrics["tool_ms_max"] = float(max(durations))
    if ttfts:
        metrics["ttft_ms"] = round(ttfts[0], 1)
        metrics["ttft_avg_ms"] = round(sum(ttfts) / len(ttfts), 1)
    success_claim = int(any(marker in text for marker in SUCCESS_MARKERS))
    metrics["success_claim"] = success_claim
    metrics["success_claim_without_tools"] = int(success_claim and not tool_calls)

    result = {
        "text": text,
        "replies": replies,
        "action": action,
        "session_id": session_id,
        "turn_count": len(turns),
        "tools_called": list(dict.fromkeys(tool_ids)),
        "tools_last_turn": list(dict.fromkeys(call["tool"] for call in tool_calls))[-5:],
        "run_status": run_status,
        "route_stages": stages,
        "trace_ok": trace_ok,
        "trace_error": trace_error,
        "duration_ms": wall_ms,
        "usage": usage_total,
        "steps": steps,
        "tool_calls": tool_calls,
        "metrics": metrics,
        "stream_fallback": fallback_note,
    }
    _log_run(case, result)
    return result


def _log_run(case: dict, result: dict) -> None:
    """完整遥测落盘：问题、回复、四层粒度都在，失败不必重跑。"""
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "case_id": case.get("id"),
            "category": case.get("category"),
            "difficulty": case.get("difficulty", ""),
            "turns": case.get("turns") or [],
            "text": result.get("text", ""),
            "session_id": result.get("session_id", ""),
            "run_status": result.get("run_status", ""),
            "usage": result.get("usage", {}),
            "metrics": result.get("metrics", {}),
            "steps": result.get("steps", []),
            "tool_calls": result.get("tool_calls", []),
            "trace_ok": result.get("trace_ok", False),
            "stream_fallback": result.get("stream_fallback", ""),
        }
        with _LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass