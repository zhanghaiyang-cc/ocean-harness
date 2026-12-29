"""租户插件 Hook 执行器：rules→hook、超时、熔断、业务/故障分流、环形日志、告警。"""

from __future__ import annotations

import asyncio
import smtplib
import time
from collections import deque
from dataclasses import dataclass, field
from email.message import EmailMessage

from loguru import logger

from app.core.config import settings
from app.tenant_plugins import rules_engine
from app.tenant_plugins.http_proxy import HttpApi
from app.tenant_plugins.loader import LoadedPlugin
from app.tenant_plugins.sdk import Pass, PluginContext, Reject, Verdict, Warn

_ALERT_THROTTLE_S = 600.0


def _now() -> float:
    return time.monotonic()
_FAULT_MESSAGE = "服务暂时不可用，请稍后再试"


@dataclass
class _Breaker:
    failures: int = 0
    opened_at: float = 0.0
    probing: bool = False


_breakers: dict[tuple[str, str], _Breaker] = {}
_logs: dict[tuple[str, str], deque] = {}
_last_alert: dict[tuple[str, str], float] = {}


def _key(loaded: LoadedPlugin) -> tuple[str, str]:
    return (loaded.agent_id, loaded.plugin_id)


def _breaker(loaded: LoadedPlugin) -> _Breaker:
    key = _key(loaded)
    state = _breakers.get(key)
    if state is None:
        state = _Breaker()
        _breakers[key] = state
    return state


def get_logs(agent_id: str, plugin_id: str) -> list[dict]:
    return list(_logs.get((agent_id, plugin_id), ()))


def _record(loaded: LoadedPlugin, verdict_label: str, code: str, duration_ms: float, error: str) -> None:
    key = _key(loaded)
    buffer = _logs.get(key)
    if buffer is None:
        buffer = deque(maxlen=200)
        _logs[key] = buffer
    buffer.append(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "hook": loaded.hook,
            "verdict": verdict_label,
            "code": code,
            "duration_ms": round(duration_ms, 1),
            "error": error,
        }
    )


def _fault_verdict(loaded: LoadedPlugin) -> Verdict:
    if loaded.fail_mode == "open":
        return Pass()
    return Reject("PLUGIN_UNAVAILABLE", _FAULT_MESSAGE)


def _send_alert_sync(loaded: LoadedPlugin, verdict_label: str, code: str, error: str, duration_ms: float) -> None:
    recipients = [
        item.strip() for item in settings.tenant_plugin_alert_recipients.split(",") if item.strip()
    ]
    sender = settings.smtp_from or settings.smtp_username
    if not recipients or not settings.smtp_host or not sender:
        return
    message = EmailMessage()
    message["Subject"] = f"[Ocean Harness] 租户插件故障: {loaded.plugin_id}"
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content(
        f"agent_id: {loaded.agent_id}\n"
        f"plugin_id: {loaded.plugin_id}\n"
        f"hook: {loaded.hook}\n"
        f"verdict: {verdict_label}\n"
        f"code: {code}\n"
        f"error: {error}\n"
        f"duration_ms: {round(duration_ms, 1)}\n"
    )
    if settings.smtp_use_ssl:
        client: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds
        )
    else:
        client = smtplib.SMTP(
            settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds
        )
        client.starttls()
    try:
        if settings.smtp_username:
            client.login(settings.smtp_username, settings.smtp_password)
        client.send_message(message)
    finally:
        try:
            client.quit()
        except Exception:  # noqa: BLE001
            pass


async def _alert(loaded: LoadedPlugin, verdict_label: str, code: str, error: str, duration_ms: float) -> None:
    logger.warning(
        "[tenant-plugins] 故障 agent={} plugin={} verdict={} code={} error={}",
        loaded.agent_id, loaded.plugin_id, verdict_label, code, error,
    )
    key = _key(loaded)
    now = _now()
    if now - _last_alert.get(key, 0.0) < _ALERT_THROTTLE_S:
        return
    _last_alert[key] = now
    if not settings.tenant_plugin_alert_recipients.strip() or not settings.smtp_host:
        return
    try:
        await asyncio.to_thread(_send_alert_sync, loaded, verdict_label, code, error, duration_ms)
    except Exception as exc:  # noqa: BLE001 - 告警失败不影响主流程
        logger.warning("[tenant-plugins] 告警邮件发送失败 plugin={}: {}", loaded.plugin_id, exc)


async def run_hook(loaded: LoadedPlugin, ctx: PluginContext) -> Verdict:
    started = _now()
    timeout_s = loaded.timeout_ms / 1000
    state = _breaker(loaded)
    now = _now()

    if state.opened_at > 0:
        if now - state.opened_at < settings.tenant_plugin_breaker_cooldown_s:
            verdict = _fault_verdict(loaded)
            label = "breaker_open"
            _record(loaded, label, "PLUGIN_UNAVAILABLE", (_now() - started) * 1000, "breaker open")
            return verdict
        if state.probing:
            verdict = _fault_verdict(loaded)
            _record(loaded, "breaker_open", "PLUGIN_UNAVAILABLE", (_now() - started) * 1000, "half-open probe in flight")
            return verdict
        state.probing = True

    error = ""
    rules_warn: Warn | None = None
    verdict: Verdict | None = None
    fault = False
    try:
        ctx.deadline = _now() + timeout_s
        ctx.http = HttpApi(ctx)
        if loaded.rules_path is not None:
            rules_verdict = rules_engine.evaluate(
                loaded.rules_path,
                {
                    "final_reply": ctx.draft_reply,
                    "user_message": ctx.user_message,
                    "tool_results": ctx.tool_results,
                },
            )
            if isinstance(rules_verdict, Reject):
                verdict = rules_verdict
            elif isinstance(rules_verdict, Warn):
                rules_warn = rules_verdict
        if verdict is None:
            if loaded.entry is None:
                verdict = rules_warn if rules_warn is not None else Pass()
            else:
                result = await asyncio.wait_for(loaded.entry(ctx), timeout_s)
                if not isinstance(result, (Pass, Warn, Reject)):
                    raise TypeError(f"hook 返回非 Verdict 类型：{type(result).__name__}")
                if isinstance(result, Pass) and rules_warn is not None:
                    verdict = rules_warn
                else:
                    verdict = result
    except Exception as exc:  # noqa: BLE001 - 超时/异常/非 Verdict 都按故障分流
        fault = True
        error = f"{type(exc).__name__}: {exc}"
        verdict = _fault_verdict(loaded)
    finally:
        if state.probing:
            state.probing = False

    duration_ms = (_now() - started) * 1000
    if fault:
        state.failures += 1
        if state.failures >= settings.tenant_plugin_breaker_threshold or state.opened_at > 0:
            state.opened_at = _now()
            state.failures = 0
        label = "fault_open" if loaded.fail_mode == "open" else "fault_close"
        code = "" if loaded.fail_mode == "open" else "PLUGIN_UNAVAILABLE"
        _record(loaded, label, code, duration_ms, error)
        await _alert(loaded, label, code, error, duration_ms)
        return verdict

    state.failures = 0
    state.opened_at = 0.0
    if isinstance(verdict, Reject):
        label, code = "reject", verdict.code
    elif isinstance(verdict, Warn):
        label, code = "warn", verdict.code
    else:
        label, code = "pass", ""
    _record(loaded, label, code, duration_ms, "")
    if ctx.log is not None:
        try:
            ctx.log("info", f"tenant_plugin {loaded.tool_id} verdict={label} code={code}")
        except Exception:  # noqa: BLE001
            pass
    return verdict