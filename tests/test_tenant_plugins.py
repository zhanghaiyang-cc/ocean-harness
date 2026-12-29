"""租户定制插件包：T1–T11 全部新增测试集中于此（单文件约定）。"""

from __future__ import annotations

import io
import sys
import time
import zipfile
from pathlib import Path

import pytest

from app.mcp.models import (
    ORIGIN_TENANT_PLUGIN,
    McpToolCollection,
    McpToolDefinition,
)
from app.mcp.tools.pipeline_default import PIPELINE_DEFAULT_GATEKEEPER
from app.mcp.tools.pipeline_plugin_common import (
    PLUGIN_LOOSE_INPUT_SCHEMA,
    PLUGIN_OUTPUT_SCHEMA,
)

# ---------------------------------------------------------------- T1 fixtures


async def _noop(arguments):
    return {"structuredContent": {"ok": True, "result": {}, "error": ""}, "isError": False}


def _t1_collection() -> McpToolCollection:
    dyn = McpToolDefinition(
        id="tp_test_dyn",
        title="动态测试插件",
        description="t1 夹具",
        remark="t1 夹具",
        input_schema=PLUGIN_LOOSE_INPUT_SCHEMA,
        output_schema=PLUGIN_OUTPUT_SCHEMA,
        handler=_noop,
        capability_type="handler",
        plugin_type="gatekeeper",
        hidden_from_search=True,
        output_channel="universal",
        origin=ORIGIN_TENANT_PLUGIN,
    )
    coll = McpToolCollection([PIPELINE_DEFAULT_GATEKEEPER])
    coll.set_dynamic_provider(lambda: (dyn,))
    return coll


# ---------------------------------------------------------------- shared fixtures

from app.core.config import settings
from app.core.errors import ServiceError
from app.tenant_plugins import scanner

AGENT_A = "11111111-2222-3333-4444-555555555555"
AGENT_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

MANIFEST_TEMPLATE = """\
id: {plugin_id}
version: {version}
name: 测试插件
description: 测试夹具
requires_core: "^1.0.0"
hook: {hook}
entry: hook.py:check
fail_mode: {fail_mode}
"""

HOOK_PASS = "from app.tenant_plugins.sdk import Pass\nasync def check(ctx):\n    return Pass()\n"


def make_manifest(plugin_id="risk_gate", version="1.0.0", hook="gatekeeper", fail_mode="open", **extra):
    text = MANIFEST_TEMPLATE.format(
        plugin_id=plugin_id, version=version, hook=hook, fail_mode=fail_mode
    )
    for key, value in extra.items():
        text += f"{key}: {value}\n"
    return text


def make_zip(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def gate_zip(plugin_id="risk_gate", version="1.0.0", hook_src=HOOK_PASS, **manifest_extra):
    return make_zip(
        {
            "manifest.yaml": make_manifest(plugin_id=plugin_id, version=version, **manifest_extra),
            "hook.py": hook_src,
        }
    )


@pytest.fixture
def plugin_root(tmp_path, monkeypatch):
    root = tmp_path / "plugins"
    root.mkdir()
    monkeypatch.setattr(settings, "tenant_plugin_dir", str(root))
    return root


# ---------------------------------------------------------------- T3 scanner


def test_t3_scanner_zip_slip_rejected(plugin_root):
    data = make_zip({"manifest.yaml": make_manifest(), "../evil.py": HOOK_PASS})
    with pytest.raises(ServiceError) as exc:
        scanner.validate_zip(data)
    assert exc.value.status_code == 400


# ---------------------------------------------------------------- T4 sdk

from app.tenant_plugins import sdk


def _sample_ctx(**overrides) -> sdk.PluginContext:
    values = dict(
        tenant=AGENT_A,
        plugin_id="risk_gate",
        scenario_id="sc-1",
        session_id="se-1",
        user_id="u-1",
        user_message="你好",
        history_messages=[],
        deadline=time.monotonic() + 5,
    )
    values.update(overrides)
    return sdk.PluginContext(**values)


# ---------------------------------------------------------------- T7 http proxy

import httpx

from app.tenant_plugins import http_proxy


@pytest.fixture
async def mock_http(monkeypatch):
    state = {"count": 0, "status": 200, "payload": {"blocked": False}}

    def handler(request: httpx.Request) -> httpx.Response:
        state["count"] += 1
        return httpx.Response(state["status"], json=state["payload"])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(http_proxy, "_client", client)
    yield state
    await client.aclose()


# ---------------------------------------------------------------- T8 rules engine

import yaml

from app.tenant_plugins import rules_engine


def write_rules(tmp_path, doc, name="rules.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    return path


def _rule(field, op, value=None, code="BAD", message="违规", level="reject"):
    rule = {"field": field, "op": op, "code": code, "message": message, "level": level}
    if op != "required":
        rule["value"] = value
    return rule


# ---------------------------------------------------------------- T5 loader

from app.tenant_plugins import loader


@pytest.fixture
def clean_registry(monkeypatch):
    saved = dict(loader._loaded)
    loader._loaded.clear()
    saved_modules = {name: mod for name, mod in sys.modules.items() if name.startswith("oh_plugin_")}
    for name in saved_modules:
        del sys.modules[name]
    rules_engine._cache.clear()
    yield
    loader._loaded.clear()
    loader._loaded.update(saved)
    for name in [name for name in sys.modules if name.startswith("oh_plugin_")]:
        del sys.modules[name]
    sys.modules.update(saved_modules)


# ---------------------------------------------------------------- T6 executor

from app.tenant_plugins import executor


@pytest.fixture
def clean_executor():
    executor._breakers.clear()
    executor._logs.clear()
    executor._last_alert.clear()
    yield
    executor._breakers.clear()
    executor._logs.clear()
    executor._last_alert.clear()


def make_loaded(
    entry=None,
    hook="gatekeeper",
    fail_mode="open",
    timeout_ms=3000,
    rules_path=None,
    plugin_id="t6_pkg",
    agent_id=AGENT_A,
) -> loader.LoadedPlugin:
    return loader.LoadedPlugin(
        agent_id=agent_id,
        plugin_id=plugin_id,
        version="1.0.0",
        tool_id=loader.tool_id_for(agent_id, plugin_id),
        manifest={},
        hook=hook,
        entry=entry,
        fail_mode=fail_mode,
        timeout_ms=timeout_ms,
        rules_path=rules_path,
        enabled=True,
        module_name="",
    )


async def test_t6_executor_pass(clean_executor):
    async def entry(ctx):
        return sdk.Pass()

    verdict = await executor.run_hook(make_loaded(entry), _sample_ctx())
    assert isinstance(verdict, sdk.Pass)
    assert executor.get_logs(AGENT_A, "t6_pkg")[-1]["verdict"] == "pass"


async def test_t6_executor_breaker_opens(clean_executor):
    calls = {"n": 0}

    async def entry(ctx):
        calls["n"] += 1
        raise RuntimeError("boom")

    loaded = make_loaded(entry, fail_mode="open", plugin_id="t6_breaker")
    for _ in range(5):
        await executor.run_hook(loaded, _sample_ctx())
    verdict = await executor.run_hook(loaded, _sample_ctx())
    assert calls["n"] == 5  # 第 6 次不执行 hook
    assert isinstance(verdict, sdk.Pass)  # fail_mode=open 降级放行
    assert executor.get_logs(AGENT_A, "t6_breaker")[-1]["verdict"] == "breaker_open"


# ---------------------------------------------------------------- T9 adapter

from types import SimpleNamespace

from app.pipeline.context import (
    PipelineContext,
    PipelineOutcome,
    ReplySegment,
    StreamDelta,
    build_segment_id,
)
from app.tenant_plugins import adapter


class _StubFinalizerBase:
    sse = False

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        cls.instances = []
        cls.finalize_calls = []

    def __init__(self, factory):
        self.factory = factory
        type(self).instances.append(self)

    async def finalize(self, ctx, intents, tool_results, *, executed_intents=None):
        type(self).finalize_calls.append((ctx, intents, tool_results))
        segment = ReplySegment(
            segment_id=build_segment_id(0, ctx.segment_nonce),
            intent_type="chat",
            action="reply",
            reply="草稿回复",
        )
        if self.sse and ctx.emit_stream_delta is not None:
            await ctx.emit_stream_delta(
                StreamDelta(segment_id=segment.segment_id, index=0, intent_type="chat", text="草稿")
            )
        writer = ctx.emit_stream_segment if self.sse else ctx.emit_reply_segment
        if writer is not None:
            await writer(segment)
        return PipelineOutcome(
            action="reply",
            final_reply="草稿回复",
            segments=[segment],
            segments_emitted=writer is not None,
        )


class StubSseFinalizer(_StubFinalizerBase):
    sse = True


class StubAsyncFinalizer(_StubFinalizerBase):
    sse = False


@pytest.fixture
def stub_finalizers(monkeypatch):
    for cls in (StubSseFinalizer, StubAsyncFinalizer):
        cls.instances = []
        cls.finalize_calls = []
    monkeypatch.setattr(adapter, "SseReplyFinalizer", StubSseFinalizer)
    monkeypatch.setattr(adapter, "AsyncTaskReplyFinalizer", StubAsyncFinalizer)
    yield


def make_pipeline_ctx(sse=False, pushed=None) -> PipelineContext:
    ctx = PipelineContext(
        scenario_id="sc-1", session_id="se-1", user_message="你好", agent_id=AGENT_A, user_id="u-1"
    )
    if sse:
        async def push_segment(segment):
            pushed.append(segment)

        async def push_delta(delta):
            pushed.append(delta)

        ctx.emit_reply_segment = push_segment
        ctx.emit_stream_segment = push_segment
        ctx.emit_stream_delta = push_delta
    return ctx


def make_arguments(ctx, **extra):
    runtime = SimpleNamespace(model_for=lambda stage: (lambda **kwargs: None))
    args = {
        "_pipeline_ctx": ctx,
        "_pipeline_runtime": {"ctx": ctx, "runtime": runtime, "candidates": []},
        "intents": [],
        "tool_results": [],
    }
    args.update(extra)
    return args


def _result(payload):
    assert payload["structuredContent"]["ok"] is True, payload["structuredContent"]["error"]
    return payload["structuredContent"]["result"]


# ---------------------------------------------------------------- T10 wiring

from app.mcp import registry
from app.models.agent import Agent, AgentScenario


async def _seed_scenario(session, scenario_id: str, agent_id: str) -> None:
    session.add(Agent(id=agent_id, name=f"agent-{agent_id[:8]}"))
    session.add(AgentScenario(id=scenario_id, agent_id=agent_id, name="测试场景"))
    await session.flush()


async def test_t10_wiring_registry_tenant_failure_isolated(plugin_root, clean_registry, monkeypatch):
    result = await loader.install(AGENT_A, gate_zip())

    def boom():
        raise RuntimeError("tenant definitions down")

    monkeypatch.setattr(loader, "definitions", boom)
    ids = [d.id for d in registry._dynamic_definitions()]  # 不得抛异常
    assert result.tool_id not in ids


# ---------------------------------------------------------------- T11 admin API

from httpx import ASGITransport, AsyncClient

from app.core.database import SessionLocal
from app.main import app
from app.services.auth import AuthService


@pytest.fixture
async def client(prepared_db):
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _login(client) -> dict[str, str]:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _upload(client, headers, agent_id, zip_bytes):
    return await client.post(
        "/api/tenant-plugins/upload",
        headers=headers,
        data={"agent_id": agent_id},
        files={"file": ("plugin.zip", zip_bytes, "application/zip")},
    )


