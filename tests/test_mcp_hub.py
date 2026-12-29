"""MCP Hub 一期：鉴权、凭证只读通道、host wire 契约、上下文通道与 harness 语义映射。
二期：21 个迁移工具的 wire 契约保真、配置元数据透传与重绑脚本。"""

import json
from pathlib import Path

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import CallToolResult
from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.secret_codec import encrypt_secret
from app.mcp.ext_tools import ExtToolRow
from app.models.agent import Agent, AgentScenario
from app.models.mcp_server import McpServer, McpServerTool
from app.models.tool_binding import ScenarioTool
from app.models.tool_config import McpToolConfig
from app.scripts import rebind_ext_tools
from app.services.mcp_servers import McpServerService
from mcp_hub import credentials
from mcp_hub.maps import register as register_maps
from mcp_hub.search import register as register_search
from mcp_hub.server import build_mcp, create_app
from mcp_hub.settings import get_settings
from mcp_hub.shopping import register as register_shopping
from mcp_hub.travel import register as register_travel

HUB_TOKEN = "dev-token"
HOST_TOOL_NAMES = ["host_disk", "host_memory", "host_overview", "host_service_status", "host_top_processes"]


@pytest.fixture(autouse=True)
def hub_env(monkeypatch):
    monkeypatch.setenv("OH_HUB_TOKEN", HUB_TOKEN)
    get_settings.cache_clear()
    credentials.reset_cache()
    yield
    credentials.reset_cache()
    get_settings.cache_clear()


def _wire(result: ToolResult) -> dict:
    out = result.to_mcp_result()
    if isinstance(out, CallToolResult):
        return out.model_dump(mode="json", by_alias=True)
    content, structured = out
    return {
        "content": [block.model_dump(mode="json", by_alias=True) for block in content],
        "structuredContent": structured,
        "isError": False,
    }


def _ext_row(annotations: dict) -> ExtToolRow:
    return ExtToolRow(
        tool_id="ext_ab12cd_host_overview",
        server_id="srv-hub",
        server_name="OH Hub",
        remote_name="host_overview",
        title="主机运行概览",
        description="查看主机概览",
        base_url="http://127.0.0.1:8090/mcp",
        annotations=annotations,
    )


async def test_healthz_without_token() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as client:
        resp = await client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["tools"] == 24
    assert body["services"] == {
        "maps": 9,
        "pdd": 4,
        "travel": 4,
        "host": 5,
        "search": 2,
    }


async def test_mcp_rejects_missing_or_bad_token() -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as client:
        for path in ("/mcp/maps", "/mcp/pdd", "/mcp/search"):
            for headers in ({}, {"Authorization": "Bearer wrong-token"}):
                resp = await client.post(path, json=payload, headers=headers)
                assert resp.status_code == 401
                assert resp.json() == {"error": "unauthorized"}


async def test_credentials_decrypts_row(session, monkeypatch) -> None:
    values = {"systemd_units": "oh-harness.service", "command_timeout_seconds": 5}
    session.add(
        McpToolConfig(
            tool_id="host_monitor",
            values_cipher=encrypt_secret(json.dumps(values)),
            values_hint="",
        )
    )
    await session.commit()
    monkeypatch.setattr(credentials, "_factory", lambda: SessionLocal)
    assert await credentials.get_config("host_monitor") == values


async def test_host_tools_wire_contract() -> None:
    tools = [t for t in await build_mcp().list_tools() if t.name in HOST_TOOL_NAMES]
    assert sorted(t.name for t in tools) == HOST_TOOL_NAMES
    for tool in tools:
        assert tool.meta["oh"]["resultMode"] == "passthrough"
        assert tool.meta["oh"]["crossScenario"] is True
        assert tool.annotations.read_only_hint is True


async def test_store_tools_merges_remote_meta(session) -> None:
    server = McpServer(id="srv-hub", name="OH Hub", tool_slug="ab12cd", base_url="http://127.0.0.1:8090/mcp")
    session.add(server)
    await session.flush()
    service = McpServerService(session)
    await service._store_tools(
        server,
        [
            {
                "name": "host_overview",
                "description": "主机概览",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True},
                "_meta": {"oh": {"resultMode": "passthrough", "crossScenario": True}},
            }
        ],
    )
    await session.commit()
    rows = await service.list_tools(server.id)
    assert len(rows) == 1
    annotations = rows[0].annotations
    assert annotations["readOnlyHint"] is True
    assert annotations["resultMode"] == "passthrough"
    assert annotations["crossScenario"] is True


# ---------------------------------------------------------------------------
# 二期：21 个迁移工具的 wire 契约与重绑脚本
# ---------------------------------------------------------------------------

MIGRATED_IDS = set(rebind_ext_tools.MIGRATED_TOOL_IDS)
_SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / ".tmp_trace" / "mcpHub模块拆分-第二期" / "t0-toolspecs.json"


async def _migrated_tools() -> dict:
    mcp = FastMCP("phase2")
    register_search(mcp) + register_maps(mcp) + register_travel(mcp) + register_shopping(mcp)
    tools = {t.name: t for t in await mcp.list_tools()}
    assert MIGRATED_IDS <= set(tools)
    return {name: tools[name] for name in MIGRATED_IDS}


def _load_snapshot() -> dict:
    if not _SNAPSHOT_PATH.exists():
        pytest.skip("迁移前契约快照不存在（.tmp_trace/mcpHub模块拆分-第二期/t0-toolspecs.json）")
    raw = json.loads(_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    # 淘宝工具已改为工具包分发、移出内置迁移集合，快照里对应条目一并忽略。
    return {name: spec for name, spec in raw.items() if name in MIGRATED_IDS}


async def _seed_rebind_world(session, *, with_conflict: bool = False) -> None:
    server = McpServer(id="srv-rebind", name="OH Hub", tool_slug="rb0001", base_url="http://127.0.0.1:8090/mcp")
    session.add(server)
    for remote in rebind_ext_tools.MIGRATED_TOOL_IDS:
        session.add(
            McpServerTool(server_id=server.id, remote_name=remote, tool_id=f"ext_rb0001_{remote}", enabled=True)
        )
    agent = Agent(id="agent-rebind", name="重绑测试智能体")
    session.add(agent)
    session.add_all(
        [
            AgentScenario(id="sc-a", agent_id=agent.id, name="场景A"),
            AgentScenario(id="sc-b", agent_id=agent.id, name="场景B"),
        ]
    )
    session.add(ScenarioTool(scenario_id="sc-a", tool_id="web_search", stage="execute", sort=1))
    session.add(ScenarioTool(scenario_id="sc-a", tool_id="amap_weather", stage="execute", sort=2, is_enabled=False))
    session.add(ScenarioTool(scenario_id="sc-b", tool_id="web_search", stage="execute", sort=0))
    if with_conflict:
        session.add(ScenarioTool(scenario_id="sc-b", tool_id="ext_rb0001_web_search", stage="plan", sort=9))
    await session.commit()


async def _binding_rows() -> list[ScenarioTool]:
    async with SessionLocal() as session:
        return list(
            (await session.execute(select(ScenarioTool).order_by(ScenarioTool.scenario_id, ScenarioTool.tool_id)))
            .scalars()
            .all()
        )


# ---------------------------------------------------------------------------
# Built-in service split (7 endpoints) + one-off tool_id migration helpers
# ---------------------------------------------------------------------------


