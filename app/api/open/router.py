from fastapi import APIRouter

from app.api.open import (
    routes_catalog,
    routes_chat,
    routes_collaboration,
    routes_enterprises,
    routes_files,
    routes_health,
    routes_memory,
    routes_releases,
    routes_scheduled_tasks,
    routes_session_outbox,
    routes_sessions,
    routes_tickets,
    routes_users,
    routes_vault,
    ws_chat,
)

open_router = APIRouter()
open_router.include_router(routes_health.router)
open_router.include_router(routes_releases.router)
open_router.include_router(routes_chat.router)
open_router.include_router(routes_files.router)
open_router.include_router(routes_catalog.router)
open_router.include_router(routes_memory.router)
open_router.include_router(routes_enterprises.router)
open_router.include_router(routes_scheduled_tasks.router)
open_router.include_router(routes_sessions.router)
open_router.include_router(routes_session_outbox.router)
open_router.include_router(routes_tickets.router)
open_router.include_router(routes_vault.router)
open_router.include_router(routes_users.router)
open_router.include_router(routes_collaboration.router)
open_router.include_router(ws_chat.router)