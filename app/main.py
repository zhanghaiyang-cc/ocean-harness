from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger

from app.api.account.router import account_router
from app.api.open.router import open_router
from app.api.router import api_router
from app.api.routes.architecture_docs import router as architecture_docs_router
from app.api.v1.a2a import router as a2a_router
from app.api.v1.collaboration import router as workstation_collab_router
from app.api.v1.errors import error_response, protocol_for_path
from app.api.v1.mcp_groups import admin_groups, public_groups
from app.api.v1.routes import v1_router
from app.api.v1.skills import router as workstation_skills_router
from app.api.v1.workstation_config import router as workstation_config_router
from app.api.v1.workstation_knowledge import router as workstation_knowledge_router
from app.core import langfuse, llm_registry, model_prices, request_context
from app.core.config import settings
from app.core.database import SessionLocal, dispose_engine, init_models
from app.core.errors import ServiceError
from app.mcp import a2a_tools, agent_scenario_tools, ext_tools, kb_tools, result_modes
from app.mcp.admin_ops import ensure_ops_tags
from app.mcp.builtin_tags import ensure_builtin_tags, ensure_kb_tags
from app.services import (
    api_request_log,
    audit,
    chat_runs,
    ip_guard,
    kb_jobs,
    memory_tasks,
    pipeline_checkpoints,
    runtime,
    scheduled_scheduler,
    vendor_balance,
)
from app.services.audit_hooks import AuditMiddleware, install_audit_hooks
from app.services.auth import AuthService
from app.services.llm_config import LlmConfigService


async def _load_llm_snapshot():
    async with SessionLocal() as session:
        return await LlmConfigService(session).load_snapshot()


async def _leader_recovery() -> None:
    """Recover interrupted rows and start leader-only loops once elected."""
    await kb_jobs.recover_interrupted_jobs()
    await chat_runs.recover_interrupted_runs()
    await chat_runs.purge_old_run_events()
    await pipeline_checkpoints.purge_old_checkpoints()
    await scheduled_scheduler.start_scheduler()
    await ip_guard.start_leader_loop()
    await audit.start_purge_loop()
    vendor_balance.start_poll_loop()


async def _leader_stop() -> None:
    await scheduled_scheduler.stop_scheduler()
    await ip_guard.stop_leader_loop()
    await audit.stop_purge_loop()
    await vendor_balance.stop_poll_loop()


def _install_idle_probes() -> None:
    from app.api.open import ws_chat as open_ws_chat
    from app.services import skill_packages, usage_alerts

    runtime.register_idle_probe("chat_runs", chat_runs.active_count)
    runtime.register_idle_probe("kb_jobs", kb_jobs.pending_jobs)
    runtime.register_idle_probe("memory_tasks", memory_tasks.pending_count)
    runtime.register_idle_probe("scheduled", scheduled_scheduler.active_count)
    runtime.register_idle_probe("ws_chat_turns", open_ws_chat.active_turns)
    runtime.register_idle_probe("skill_validation", skill_packages.pending_count)
    runtime.register_idle_probe("usage_alerts", usage_alerts.pending_count)
    # Collab sockets stay open during drain so in-flight command waits finish;
    # uvicorn closes them with 1012 after the drain (workstations reconnect ~2s).


async def _probe_langfuse() -> None:
    client = langfuse.get_client()
    if client is None:
        return
    status = await client.probe()
    if status.get("ok"):
        logger.info("[langfuse] connected host={} flavor={}", status["host"], status["flavor"])
    else:
        logger.warning("[langfuse] unavailable host={} error={}", status["host"], status["error"])


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_models()
    install_audit_hooks()
    llm_registry.configure(_load_llm_snapshot)
    async with SessionLocal() as session:
        await AuthService(session).ensure_admin()
        await LlmConfigService(session).ensure_bootstrap()
        await ensure_ops_tags(session)
        await ensure_builtin_tags(session)
        await ensure_kb_tags(session)
    _install_idle_probes()
    await llm_registry.refresh()
    llm_registry.start_refresh_loop()
    model_prices.start_refresh_loop()
    kb_tools.configure(kb_tools.load_kb_tool_rows)
    await kb_tools.refresh()
    kb_tools.start_refresh_loop()
    ext_tools.configure(ext_tools.load_ext_tool_rows)
    await ext_tools.refresh()
    ext_tools.start_refresh_loop()
    agent_scenario_tools.configure(agent_scenario_tools.load_scenario_tool_rows)
    await agent_scenario_tools.refresh()
    agent_scenario_tools.start_refresh_loop()
    a2a_tools.configure(a2a_tools.load_a2a_tool_rows)
    await a2a_tools.refresh()
    a2a_tools.start_refresh_loop()
    await result_modes.load()
    try:
        from app.tenant_plugins import loader as tenant_loader

        await tenant_loader.scan_on_startup()
    except Exception as exc:  # noqa: BLE001 - 租户插件扫描失败不阻塞启动
        logger.warning("[tenant-plugins] startup scan failed: {}", exc)
    await _probe_langfuse()
    await api_request_log.start_writer()
    await runtime.leader.start(
        on_promote=_leader_recovery, on_demote=_leader_stop
    )
    try:
        from app.services import zipkit_registry

        await zipkit_registry.sync_all()
    except Exception as exc:  # noqa: BLE001 - 工具包恢复失败不阻塞启动
        logger.warning("[zipkit] startup sync failed: {}", exc)
    try:
        yield
    finally:
        # Stop leader-only loops before releasing the lock so the next slot
        # cannot promote and run recovery while execution is still in flight.
        await api_request_log.stop_writer()
        await _leader_stop()
        await runtime.leader.stop()
        await langfuse.close_client()
        try:
            from app.tenant_plugins.http_proxy import close_shared_client

            await close_shared_client()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[tenant-plugins] http client close failed: {}", exc)
        await ext_tools.stop_refresh_loop()
        await agent_scenario_tools.stop_refresh_loop()
        await a2a_tools.stop_refresh_loop()
        await kb_tools.stop_refresh_loop()
        await llm_registry.stop_refresh_loop()
        await model_prices.stop_refresh_loop()
        await vendor_balance.stop_poll_loop()
        await dispose_engine()


def create_app() -> FastAPI:
    application = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        debug=settings.debug,
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.add_middleware(AuditMiddleware)
    application.add_middleware(request_context.RequestContextMiddleware)
    application.add_middleware(runtime.InflightMiddleware)
    application.add_middleware(ip_guard.IpBanMiddleware)

    @application.exception_handler(ServiceError)
    async def service_error_handler(_request: Request, exc: ServiceError) -> JSONResponse:
        if _request.url.path.startswith("/v1"):
            return error_response(
                exc.status_code,
                exc.message,
                protocol=protocol_for_path(_request.url.path),
            )
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ):
        if request.url.path.startswith(settings.open_api_prefix):
            errors = exc.errors()
            first = errors[0] if errors else {}
            loc = ".".join(
                str(item)
                for item in first.get("loc", ())
                if item not in ("body", "query", "path")
            )
            message = first.get("msg", "invalid request")
            detail = f"{loc}: {message}" if loc else message
            return JSONResponse(status_code=422, content={"detail": detail})
        if request.url.path.startswith("/v1"):
            errors = exc.errors()
            first = errors[0] if errors else {}
            loc = ".".join(
                str(item)
                for item in first.get("loc", ())
                if item not in ("body", "query", "path")
            )
            message = first.get("msg", "invalid request")
            detail = f"{loc}: {message}" if loc else message
            return error_response(
                400, detail, protocol=protocol_for_path(request.url.path)
            )
        return await request_validation_exception_handler(request, exc)

    @application.get("/health", tags=["health"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "env": settings.env, "app": settings.app_name}

    application.include_router(api_router, prefix=settings.api_prefix)
    application.include_router(open_router, prefix=settings.open_api_prefix)
    application.include_router(account_router, prefix=settings.account_api_prefix)
    application.include_router(admin_groups, prefix=settings.api_prefix)
    application.include_router(public_groups, prefix="/v1")
    application.include_router(v1_router, prefix="/v1")
    application.include_router(workstation_skills_router, prefix="/v1")
    application.include_router(workstation_knowledge_router, prefix="/v1")
    application.include_router(workstation_config_router, prefix="/v1")
    application.include_router(workstation_collab_router, prefix="/v1")
    application.include_router(a2a_router, prefix="/v1")
    application.include_router(architecture_docs_router, prefix="/architecture")
    return application


app = create_app()


def run() -> None:
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
    )


if __name__ == "__main__":
    run()
