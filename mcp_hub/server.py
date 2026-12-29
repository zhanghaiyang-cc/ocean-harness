from __future__ import annotations

import contextlib
from collections.abc import Callable

from fastmcp import FastMCP
from loguru import logger
from starlette.responses import JSONResponse, Response

from mcp_hub.auth import BearerGuard

ServiceRegistrar = Callable[[FastMCP], int]


class HubASGI:
    """Dispatch several FastMCP HTTP apps in one process.

    Every sub-app owns a streamable-HTTP session manager, so their lifespans
    must be entered by the parent. Requests are routed by full path without
    stripping, because each sub-app was built with its final path.
    """

    def __init__(self, apps: dict[str, object], mcps: dict[str, FastMCP]) -> None:
        self.apps = apps
        self.mcps = mcps

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        path = scope.get("path", "")
        if path == "/healthz":
            await self._healthz(scope, receive, send)
            return
        for prefix, app in self.apps.items():
            if path == prefix or path.startswith(prefix + "/"):
                await app(scope, receive, send)
                return
        await Response("not found", status_code=404)(scope, receive, send)

    async def _lifespan(self, scope, receive, send) -> None:
        stack = contextlib.AsyncExitStack()
        try:
            await stack.__aenter__()
            for app in self.apps.values():
                await stack.enter_async_context(app.router.lifespan_context(app))
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            message = await receive()
            if message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
        except Exception as exc:  # noqa: BLE001 - surface startup failures to uvicorn
            logger.exception("[mcp_hub] lifespan failed")
            await send({"type": "lifespan.startup.failed", "message": str(exc)[:200]})
        finally:
            await stack.aclose()

    async def _healthz(self, scope, receive, send) -> None:
        services: dict[str, int] = {}
        total = 0
        for key, mcp in self.mcps.items():
            count = len(await mcp.list_tools())
            services[key] = count
            total += count
        await JSONResponse(
            {"status": "ok", "service": "oh-mcp-hub", "tools": total, "services": services}
        )(scope, receive, send)


def _service_specs() -> tuple[tuple[str, str, str, ServiceRegistrar], ...]:
    from mcp_hub.host import register as register_host
    from mcp_hub.maps import register as register_maps
    from mcp_hub.search import register_iqs
    from mcp_hub.shopping import register_pdd
    from mcp_hub.travel import register as register_travel

    return (
        ("maps", "oh-mcp-maps", "/mcp/maps", register_maps),
        ("pdd", "oh-mcp-pdd", "/mcp/pdd", register_pdd),
        ("travel", "oh-mcp-travel", "/mcp/travel", register_travel),
        ("host", "oh-mcp-host", "/mcp/host", register_host),
        ("search", "oh-mcp-search", "/mcp/search", register_iqs),
    )


def build_mcp() -> FastMCP:
    """Aggregate instance kept for tests/tools that need every definition.

    It is not mounted on any HTTP path anymore.
    """

    from mcp_hub.host import register as register_host
    from mcp_hub.maps import register as register_maps
    from mcp_hub.search import register as register_search
    from mcp_hub.shopping import register as register_shopping
    from mcp_hub.travel import register as register_travel

    mcp = FastMCP("oh-mcp-hub")
    total = (
        register_host(mcp)
        + register_search(mcp)
        + register_maps(mcp)
        + register_travel(mcp)
        + register_shopping(mcp)
    )
    logger.info("[mcp_hub] aggregate definitions tools={}", total)
    return mcp


def create_app():
    apps: dict[str, object] = {}
    mcps: dict[str, FastMCP] = {}
    for key, name, path, register in _service_specs():
        mcp = FastMCP(name)
        count = register(mcp)
        # Stateless: any hub slot answers any request, so blue-green swaps need
        # no MCP session handoff and connected clients re-initialize per call.
        apps[path] = mcp.http_app(
            path=path, middleware=[(BearerGuard, {}, {})], stateless_http=True
        )
        mcps[key] = mcp
        logger.info("[mcp_hub] service={} path={} tools={}", key, path, count)
    return HubASGI(apps, mcps)