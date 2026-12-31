from __future__ import annotations

from datetime import UTC
from typing import Annotated, Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import StreamingResponse

from app.api.deps import SessionDep
from app.api.v1.deps import RelayScope, WorkstationKey, WorkstationUser
from app.api.v1.docs_schema import (
    ANTHROPIC_MESSAGES_OPENAPI,
    EMBEDDINGS_OPENAPI,
    MODELS_OPENAPI,
    OPENAI_CHAT_OPENAPI,
    OPENAI_RESPONSES_OPENAPI,
)
from app.api.v1.schemas import (
    EmbeddingRequest,
    MemoryCandidatesIn,
    MemoryCandidatesOut,
    MemoryClearOut,
    MemoryDeleteOut,
    MemoryItemOut,
    MemoryItemUpsertIn,
    WorkstationMemoryItem,
    WorkstationMemoryList,
)
from app.core import llm_registry
from app.core.errors import ServiceError
from app.core.timeutils import utc_iso
from app.services import embedding_proxy, model_proxy, workstation_memory
from app.services.end_user_ids import (
    WORKSTATION_REF_PREFIX,
    ensure_external_user,
)
from app.services.model_proxy_wire import (
    parse_anthropic_request,
    parse_openai_request,
    parse_responses_request,
)
from app.services.user_memory import public_basic_info

v1_router = APIRouter(tags=["模型转发"])

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


def _prepare(
    req: dict[str, Any], target: model_proxy.RelayTarget
) -> None:
    if req["n"] > 1:
        raise ServiceError("n must be 1", 400)
    if req["has_image"] and not target.vision_supported:
        raise ServiceError("model does not support image input", 400)


@v1_router.get(
    "/me",
    operation_id="workstationMe",
    summary="工作站登录：返回当前 Key 对应的终端用户",
    description=(
        "供 Ocean Harness 工作站登录使用。身份按与 App 相同的规则由 API Key 派生"
        "（ohapp_ 前缀），首次登录自动创建终端用户；返回 user.name 取 basic_info.name。"
    ),
)
async def workstation_me(
    request: Request, key: WorkstationKey, session: SessionDep
) -> dict[str, Any]:
    from app.api.v1.deps import current_auth

    auth = current_auth(request)
    if auth is not None and auth.user is not None and auth.account is not None:
        user = auth.user
        account = auth.account
        return {
            "userId": user.id,
            "externalRef": "",
            "name": account.nickname,
            "apiKeyId": key.id,
            "apiKeyName": key.name,
            "created": False,
            "nickname": account.nickname,
            "email": account.email or "",
            "phone": account.phone or "",
        }
    # key_hash is sha256(plaintext); its first 40 hex match the client's
    # userIdForKey, so no raw credential has to be re-read here.
    ref = WORKSTATION_REF_PREFIX + key.key_hash[:40]
    user, created = await ensure_external_user(
        session, api_key_id=key.id, external_user_id=ref, source="workstation"
    )
    if created:
        await session.commit()
    info = public_basic_info(user.basic_info)
    return {
        "userId": user.id,
        "externalRef": ref,
        "name": str(info.get("name") or "").strip(),
        "apiKeyId": key.id,
        "apiKeyName": key.name,
        "created": created,
    }


def _memory_items(rows: list[dict[str, Any]]) -> list[WorkstationMemoryItem]:
    return [WorkstationMemoryItem(**item) for item in rows]


def _memory_list(snapshot: dict[str, Any]) -> WorkstationMemoryList:
    return WorkstationMemoryList(
        user_id=snapshot["user_id"],
        profile_text=snapshot.get("profile_text", ""),
        items=_memory_items(snapshot.get("items", [])),
        updated_at=snapshot["updated_at"],
    )


@v1_router.get(
    "/workstation/memory",
    response_model=WorkstationMemoryList,
    operation_id="workstationGetMemory",
    summary="工作台：拉取长期记忆",
    description="返回当前 Key 对应终端用户在工作台侧的全部 active 记忆与渲染文本。",
)
async def workstation_get_memory(
    key: WorkstationKey, user: WorkstationUser, session: SessionDep
) -> WorkstationMemoryList:
    return _memory_list(await workstation_memory.list_memory(session, user))


@v1_router.post(
    "/workstation/memory/candidates",
    response_model=MemoryCandidatesOut,
    operation_id="workstationIngestMemory",
    summary="工作台：上报本轮候选记忆",
    description="插件判断命中的候选走合并/压缩后落库；同 sessionId+turn 重复上报幂等。",
)
async def workstation_ingest_memory(
    body: MemoryCandidatesIn,
    key: WorkstationKey,
    user: WorkstationUser,
    session: SessionDep,
) -> MemoryCandidatesOut:
    result = await workstation_memory.ingest_candidates(
        session,
        user,
        session_id=body.session_id,
        turn=body.turn,
        candidates=body.candidates,
        context_digest=body.context_digest,
    )
    return MemoryCandidatesOut(
        accepted=result["accepted"],
        duplicated=result.get("duplicated", False),
        ops_count=result.get("ops_count", 0),
        profile_text=result.get("profile_text", ""),
        items=_memory_items(result.get("items", [])),
        updated_at=result["updated_at"],
    )


@v1_router.post(
    "/workstation/memory/items",
    response_model=MemoryItemOut,
    operation_id="workstationCreateMemoryItem",
    summary="工作台：新增一条记忆",
    description="人工新增，不经 LLM 合并；超上限返回 400。",
)
async def workstation_create_memory_item(
    body: MemoryItemUpsertIn,
    key: WorkstationKey,
    user: WorkstationUser,
    session: SessionDep,
) -> MemoryItemOut:
    result = await workstation_memory.upsert_item(
        session, user, content=body.content, category=body.category
    )
    return MemoryItemOut(
        item=WorkstationMemoryItem(**result["item"]),
        profile_text=result.get("profile_text", ""),
        items=_memory_items(result.get("items", [])),
        updated_at=result["updated_at"],
    )


@v1_router.patch(
    "/workstation/memory/items/{memoryId}",
    response_model=MemoryItemOut,
    operation_id="workstationUpdateMemoryItem",
    summary="工作台：修改一条记忆",
    description="人工修改，记为 manual；条目不存在/不属当前用户返回 404。",
)
async def workstation_update_memory_item(
    memoryId: str,
    body: MemoryItemUpsertIn,
    key: WorkstationKey,
    user: WorkstationUser,
    session: SessionDep,
) -> MemoryItemOut:
    result = await workstation_memory.upsert_item(
        session,
        user,
        content=body.content,
        category=body.category,
        memory_id=(memoryId or "").strip(),
    )
    return MemoryItemOut(
        item=WorkstationMemoryItem(**result["item"]),
        profile_text=result.get("profile_text", ""),
        items=_memory_items(result.get("items", [])),
        updated_at=result["updated_at"],
    )


@v1_router.delete(
    "/workstation/memory/items/{memoryId}",
    response_model=MemoryDeleteOut,
    operation_id="workstationDeleteMemoryItem",
    summary="工作台：删除一条记忆",
    description="软删除；已删除重复删除返回 deleted=false。",
)
async def workstation_delete_memory_item(
    memoryId: str,
    key: WorkstationKey,
    user: WorkstationUser,
    session: SessionDep,
) -> MemoryDeleteOut:
    result = await workstation_memory.delete_item(
        session, user, (memoryId or "").strip()
    )
    return MemoryDeleteOut(
        deleted=result["deleted"],
        memory_id=result["memory_id"],
        profile_text=result.get("profile_text", ""),
        items=_memory_items(result.get("items", [])),
        updated_at=result["updated_at"],
    )


@v1_router.delete(
    "/workstation/memory",
    response_model=MemoryClearOut,
    operation_id="workstationClearMemory",
    summary="工作台：清空工作台记忆",
    description="只清空 scope=workstation 的条目与 workstation_profile，不影响 App 端记忆。",
)
async def workstation_clear_memory(
    key: WorkstationKey, user: WorkstationUser, session: SessionDep
) -> MemoryClearOut:
    result = await workstation_memory.clear(session, user)
    return MemoryClearOut(
        deleted=True,
        user_id=result["user_id"],
        profile_text=result.get("profile_text", ""),
        items=_memory_items(result.get("items", [])),
        updated_at=result["updated_at"],
    )


@v1_router.get(
    "/models",
    operation_id="relayListModels",
    summary="查询可转发的模型列表",
    description=(
        "返回该 API Key 白名单内且已开启转发的模型。"
        "默认 OpenAI 列表格式；请求头带 Anthropic-Version 时返回 Anthropic 格式。"
    ),
    openapi_extra=MODELS_OPENAPI,
)
async def list_models(
    request: Request, auth: RelayScope, session: SessionDep
) -> dict[str, Any]:
    rows = await model_proxy.list_relay_models(
        session, auth.key, account=auth.account
    )
    # Anthropic and the workstation use this catalog as a chat model picker.
    if request.headers.get("anthropic-version") or (auth.auth and auth.auth.terminal == "workstation"):
        rows = [row for row in rows if row.model_type == llm_registry.MODEL_TYPE_TASK]
    if request.headers.get("anthropic-version"):
        return {
            "data": [
                {
                    "type": "model",
                    "id": row.provider_key,
                    "display_name": row.display_name or row.model_name or row.provider_key,
                    "created_at": utc_iso(row.created_at),
                    # Workstation 据此声明模型的图片输入能力；缺省为 false。
                    "vision_supported": bool(row.vision_supported),
                }
                for row in rows
            ],
            "has_more": False,
            "first_id": rows[0].provider_key if rows else None,
            "last_id": rows[-1].provider_key if rows else None,
        }
    return {
        "object": "list",
        "data": [
            {
                "id": row.provider_key,
                "object": "model",
                "model_type": row.model_type,
                "created": int(row.created_at.replace(tzinfo=UTC).timestamp()),
                "owned_by": "ocean-harness",
                # Workstation 据此声明模型的图片输入能力；缺省为 false。
                "vision_supported": bool(row.vision_supported),
            }
            for row in rows
        ],
    }


@v1_router.post(
    "/embeddings",
    operation_id="relayOpenAIEmbeddings",
    summary="OpenAI Embeddings 兼容转发",
    description=(
        "使用向量模型的 Ocean 标识，支持单条文本和批量文本。"
        "OpenAI 兼容协议支持最多 128 条输入，DashScope 原生协议最多 16 条文本。"
        "用量计入转发额度。"
    ),
    openapi_extra=EMBEDDINGS_OPENAPI,
)
async def embeddings(
    body: EmbeddingRequest, auth: RelayScope, session: SessionDep
) -> dict[str, Any]:
    target = await model_proxy.resolve_relay_provider(
        session, body.model, model_type=llm_registry.MODEL_TYPE_EMBEDDING
    )
    model_proxy.assert_key_can_use(auth.key, target.provider_key, account=auth.account)
    return await embedding_proxy.invoke_embeddings(
        key=auth.key, target=target, request=body, remaining_tokens=auth.remaining_tokens
    )


@v1_router.post(
    "/chat/completions",
    operation_id="relayChatCompletions",
    summary="OpenAI Chat Completions 兼容转发",
    description=(
        "按 OpenAI 协议转发到上游模型，支持流式、工具调用与图片输入（仅 vision 模型）。"
        "n 仅支持 1；用量按 relay_* 口径落库计费。"
    ),
    openapi_extra=OPENAI_CHAT_OPENAPI,
)
async def chat_completions(
    body: Annotated[dict[str, Any], Body(...)],
    auth: RelayScope,
    session: SessionDep,
) -> Any:
    req = parse_openai_request(body)
    target = await model_proxy.resolve_relay_provider(
        session, req["model"], can_control_reasoning=auth.key.can_control_reasoning
    )
    model_proxy.assert_key_can_use(
        auth.key, target.provider_key, account=auth.account
    )
    _prepare(req, target)
    if req["stream"]:
        return StreamingResponse(
            model_proxy.stream_frames(
                key=auth.key, target=target, req=req, protocol="openai"
            ),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )
    return await model_proxy.invoke_completion(
        key=auth.key, target=target, req=req, protocol="openai"
    )


@v1_router.post(
    "/messages",
    operation_id="relayAnthropicMessages",
    summary="Anthropic Messages 兼容转发",
    description=(
        "按 Anthropic Messages 协议转发到上游模型，支持流式、工具调用与图片输入（仅 vision 模型）。"
        "用量按 relay_* 口径落库计费。"
    ),
    openapi_extra=ANTHROPIC_MESSAGES_OPENAPI,
)
async def anthropic_messages(
    body: Annotated[dict[str, Any], Body(...)],
    auth: RelayScope,
    session: SessionDep,
) -> Any:
    req = parse_anthropic_request(body)
    target = await model_proxy.resolve_relay_provider(
        session, req["model"], can_control_reasoning=auth.key.can_control_reasoning
    )
    model_proxy.assert_key_can_use(
        auth.key, target.provider_key, account=auth.account
    )
    _prepare(req, target)
    if req["stream"]:
        return StreamingResponse(
            model_proxy.stream_frames(
                key=auth.key, target=target, req=req, protocol="anthropic"
            ),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )
    return await model_proxy.invoke_completion(
        key=auth.key, target=target, req=req, protocol="anthropic"
    )


@v1_router.post(
    "/responses",
    operation_id="relayOpenAIResponses",
    summary="OpenAI Responses API 兼容转发",
    description=(
        "按 OpenAI Responses API 协议转发到上游模型（供 Codex 等客户端使用），"
        "支持流式、工具调用与图片输入（仅 vision 模型）。"
        "用量按 relay_* 口径落库计费。"
    ),
    openapi_extra=OPENAI_RESPONSES_OPENAPI,
)
async def openai_responses(
    body: Annotated[dict[str, Any], Body(...)],
    auth: RelayScope,
    session: SessionDep,
) -> Any:
    req = parse_responses_request(body)
    target = await model_proxy.resolve_relay_provider(
        session, req["model"], can_control_reasoning=auth.key.can_control_reasoning
    )
    model_proxy.assert_key_can_use(
        auth.key, target.provider_key, account=auth.account
    )
    _prepare(req, target)
    if req["stream"]:
        return StreamingResponse(
            model_proxy.stream_frames(
                key=auth.key, target=target, req=req, protocol="responses"
            ),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )
    return await model_proxy.invoke_completion(
        key=auth.key, target=target, req=req, protocol="responses"
    )
