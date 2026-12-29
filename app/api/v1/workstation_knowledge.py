from __future__ import annotations

from fastapi import APIRouter, Response
from sqlalchemy import select

from app.api.deps import SessionDep
from app.api.v1.deps import WorkstationKey
from app.models.knowledge import KnowledgeBase

router = APIRouter(tags=["Workstation Knowledge"])


@router.get("/workstation/knowledge")
async def list_workstation_knowledge(
    session: SessionDep, key: WorkstationKey, response: Response
) -> dict:
    """Knowledge bases this workstation key may enable (granted + exposed + active)."""
    response.headers["Cache-Control"] = "private, no-store"
    allowed = set(key.allowed_knowledge_base_ids or [])
    if not allowed:
        return {"items": []}
    rows = (
        await session.execute(
            select(KnowledgeBase)
            .where(
                KnowledgeBase.id.in_(allowed),
                KnowledgeBase.is_active.is_(True),
                KnowledgeBase.mcp_exposed.is_(True),
            )
            .order_by(KnowledgeBase.name.asc())
        )
    ).scalars().all()
    return {
        "items": [
            {
                "id": kb.id,
                "name": kb.name,
                "description": kb.description,
                "tool_id": kb.tool_id,
                "top_k": kb.top_k,
            }
            for kb in rows
        ]
    }
