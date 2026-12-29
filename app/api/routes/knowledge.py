import time
import uuid

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import FileResponse

from app.api.deps import CurrentUser, SessionDep, require_permission
from app.core.config import settings
from app.core.usage import begin_request_scope, end_request_scope, flush_scope_safely
from app.mcp import kb_tools
from app.schemas import (
    KbChunkItem,
    KbChunkList,
    KbEmbeddingConfigUpdate,
    KbFileConfirmRequest,
    KbFileList,
    KbFileOut,
    KbFilePreviewOut,
    KbSearchHit,
    KbSearchOut,
    KbSearchRequest,
    KnowledgeBaseCreate,
    KnowledgeBaseList,
    KnowledgeBaseOut,
    KnowledgeBaseUpdate,
)
from app.services import kb_jobs
from app.services.knowledge import KnowledgeService

router = APIRouter(
    prefix="/knowledge",
    tags=["knowledge"],
    dependencies=[Depends(require_permission("knowledge:view"))],
)


@router.get("/bases", response_model=KnowledgeBaseList)
async def list_bases(
    session: SessionDep, _user: CurrentUser, keyword: str = ""
) -> KnowledgeBaseList:
    bases = await KnowledgeService(session).list_bases(keyword=keyword)
    items = [KnowledgeBaseOut.model_validate(base) for base in bases]
    return KnowledgeBaseList(items=items, total=len(items))


@router.post(
    "/bases",
    response_model=KnowledgeBaseOut,
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def create_base(
    payload: KnowledgeBaseCreate, session: SessionDep, _user: CurrentUser
) -> KnowledgeBaseOut:
    base = await KnowledgeService(session).create_base(payload.model_dump())
    await session.commit()
    await kb_tools.refresh()
    return KnowledgeBaseOut.model_validate(base)


@router.put(
    "/bases/{kb_id}",
    response_model=KnowledgeBaseOut,
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def update_base(
    kb_id: str, payload: KnowledgeBaseUpdate, session: SessionDep, _user: CurrentUser
) -> KnowledgeBaseOut:
    base = await KnowledgeService(session).update_base(
        kb_id, payload.model_dump(exclude_unset=True)
    )
    await session.commit()
    await kb_tools.refresh()
    return KnowledgeBaseOut.model_validate(base)


@router.delete(
    "/bases/{kb_id}", dependencies=[Depends(require_permission("knowledge:manage"))]
)
async def delete_base(kb_id: str, session: SessionDep, _user: CurrentUser) -> dict[str, bool]:
    await KnowledgeService(session).delete_base(kb_id)
    await session.commit()
    await kb_tools.refresh()
    return {"ok": True}


@router.put(
    "/bases/{kb_id}/embeddings",
    response_model=KnowledgeBaseOut,
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def update_embeddings(
    kb_id: str,
    payload: KbEmbeddingConfigUpdate,
    session: SessionDep,
    _user: CurrentUser,
) -> KnowledgeBaseOut:
    base = await KnowledgeService(session).update_embeddings(
        kb_id,
        primary_provider_key=payload.primary_provider_key,
        secondary_provider_key=payload.secondary_provider_key,
    )
    await session.commit()
    if base.reindex_status == "processing":
        kb_jobs.schedule_reindex(kb_id)
    await kb_tools.refresh()
    return KnowledgeBaseOut.model_validate(base)


@router.get("/bases/{kb_id}/files", response_model=KbFileList)
async def list_files(kb_id: str, session: SessionDep, _user: CurrentUser) -> KbFileList:
    files = await KnowledgeService(session).list_files(kb_id)
    items = [KbFileOut.model_validate(row) for row in files]
    return KbFileList(items=items, total=len(items))


@router.post(
    "/bases/{kb_id}/files",
    response_model=KbFileOut,
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def upload_file(
    kb_id: str,
    session: SessionDep,
    _user: CurrentUser,
    file: UploadFile = File(...),
    smart_chunk: bool = Form(False),
) -> KbFileOut:
    """校验并入库为待处理，解析/向量化由后台任务推进，前端轮询文件列表看进度。"""
    data = await file.read(settings.kb_max_file_mb * 1024 * 1024 + 1)
    row = await KnowledgeService(session).stage_upload(
        kb_id,
        file_name=file.filename or "",
        data=data,
        smart_chunk=smart_chunk,
    )
    await session.commit()
    kb_jobs.schedule_file(kb_id, row.id)
    return KbFileOut.model_validate(row)


@router.post(
    "/bases/{kb_id}/files/{file_id}/retry",
    response_model=KbFileOut,
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def retry_file(
    kb_id: str, file_id: str, session: SessionDep, _user: CurrentUser
) -> KbFileOut:
    row = await KnowledgeService(session).retry_file(kb_id, file_id)
    await session.commit()
    kb_jobs.schedule_file(kb_id, file_id)
    return KbFileOut.model_validate(row)


@router.post(
    "/bases/{kb_id}/files/{file_id}/confirm",
    response_model=KbFileOut,
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def confirm_file(
    kb_id: str,
    file_id: str,
    payload: KbFileConfirmRequest,
    session: SessionDep,
    _user: CurrentUser,
) -> KbFileOut:
    row = await KnowledgeService(session).confirm_file(
        kb_id, file_id, discard=payload.discard
    )
    await session.commit()
    kb_jobs.schedule_file(kb_id, file_id)
    return KbFileOut.model_validate(row)


@router.post(
    "/bases/{kb_id}/files/{file_id}/rechunk",
    response_model=KbFileOut,
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def rechunk_file(
    kb_id: str, file_id: str, session: SessionDep, _user: CurrentUser
) -> KbFileOut:
    """Re-plan and re-index one file with the smart splitter."""
    row = await KnowledgeService(session).rechunk_file(kb_id, file_id)
    await session.commit()
    kb_jobs.schedule_file(kb_id, file_id)
    return KbFileOut.model_validate(row)


@router.delete(
    "/bases/{kb_id}/files/{file_id}",
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def delete_file(
    kb_id: str, file_id: str, session: SessionDep, _user: CurrentUser
) -> dict[str, bool]:
    await KnowledgeService(session).delete_file(kb_id, file_id)
    await session.commit()
    return {"ok": True}


@router.get("/bases/{kb_id}/files/{file_id}/chunks", response_model=KbChunkList)
async def list_file_chunks(
    kb_id: str,
    file_id: str,
    session: SessionDep,
    _user: CurrentUser,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> KbChunkList:
    result = await KnowledgeService(session).list_chunks(
        kb_id, file_id, offset=offset, limit=limit
    )
    return KbChunkList(
        items=[KbChunkItem(**item) for item in result["items"]], total=result["total"]
    )


@router.get("/bases/{kb_id}/files/{file_id}/preview", response_model=KbFilePreviewOut)
async def preview_file(
    kb_id: str, file_id: str, session: SessionDep, _user: CurrentUser
) -> KbFilePreviewOut:
    """只读渲染原文件（表格/文档/图片），供管理后台查看。"""
    result = await KnowledgeService(session).preview_file(kb_id, file_id)
    return KbFilePreviewOut(**result)


@router.get("/bases/{kb_id}/files/{file_id}/raw")
async def raw_file(
    kb_id: str, file_id: str, session: SessionDep, _user: CurrentUser
) -> FileResponse:
    row, path = await KnowledgeService(session).file_bytes(kb_id, file_id)
    return FileResponse(path, filename=row.file_name, media_type="application/octet-stream")


@router.post("/bases/{kb_id}/search", response_model=KbSearchOut)
async def search_base(
    kb_id: str, payload: KbSearchRequest, session: SessionDep, _user: CurrentUser
) -> KbSearchOut:
    started = time.monotonic()
    scope, scope_token = begin_request_scope(
        request_id=uuid.uuid4().hex,
        pipeline="knowledge_preview",
        action="search",
    )
    try:
        result = await KnowledgeService(session).preview_search(
            kb_id,
            payload.query,
            top_k=payload.top_k,
            semantic_ratio=payload.semantic_ratio,
        )
    except Exception as exc:
        if scope is not None:
            scope.status = "error"
            scope.error = str(exc)[:500]
        raise
    finally:
        await flush_scope_safely(
            session, scope, duration_ms=int((time.monotonic() - started) * 1000)
        )
        end_request_scope(scope_token)
    return KbSearchOut(
        items=[KbSearchHit(**item) for item in result["items"]],
        count=result["count"],
        top_k=result["top_k"],
        semantic_ratio=result["semantic_ratio"],
        embedding_model=result["embedding_model"],
        index_ready=result["index_ready"],
        took_ms=result["took_ms"],
        rerank=result["rerank"],
        llm_model=result.get("llm_model", ""),
        answer=result.get("answer", ""),
        answer_missing=result.get("answer_missing", False),
        answer_fallback=result.get("answer_fallback", False),
        answer_error=result.get("answer_error", ""),
    )


@router.post(
    "/bases/{kb_id}/reindex",
    response_model=KnowledgeBaseOut,
    dependencies=[Depends(require_permission("knowledge:manage"))],
)
async def reindex_base(
    kb_id: str, session: SessionDep, _user: CurrentUser
) -> KnowledgeBaseOut:
    base = await KnowledgeService(session).start_reindex(kb_id)
    await session.commit()
    kb_jobs.schedule_reindex(kb_id)
    return KnowledgeBaseOut.model_validate(base)
