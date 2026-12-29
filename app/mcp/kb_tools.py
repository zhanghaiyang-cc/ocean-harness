"""Per-knowledge-base MCP tools derived from oh_knowledge_base rows."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger

from app.core.config import settings
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import ORIGIN_KNOWLEDGE_BASE, McpToolDefinition
from app.mcp.runtime import require_session


@dataclass(frozen=True)
class KbToolRow:
    id: str
    name: str
    description: str
    tool_id: str
    index_uid: str
    top_k: int = 5
    use_llm: bool = False


_loader: Callable[[], Awaitable[list[KbToolRow]]] | None = None
_definitions: dict[str, McpToolDefinition] = {}
_refresh_task: asyncio.Task[None] | None = None
_last_rows: list[KbToolRow] | None = None

LIMIT_MIN = 1
LIMIT_MAX = 10


def _handler(kb_id: str, default_limit: int):
    async def handle(arguments: dict[str, Any] | None) -> dict[str, Any]:
        from app.core.errors import ServiceError
        from app.services.kb_answer import summarize
        from app.services.knowledge import KnowledgeService

        args = arguments or {}
        query = str(args.get("query") or "").strip()
        if not query:
            return tool_error("query is required")
        try:
            limit = int(args.get("limit") or default_limit)
        except (TypeError, ValueError):
            limit = default_limit
        limit = max(LIMIT_MIN, min(limit, LIMIT_MAX))
        service = KnowledgeService(require_session())
        try:
            kb = await service.get_base(kb_id)
            outcome = await service.retrieve(kb_id, query, limit)
            items = outcome.items
            answer = await summarize(service.session, kb, query, items)
        except ServiceError as exc:
            return tool_error(exc.message)
        except Exception as exc:  # noqa: BLE001 - tool failures are data
            logger.warning("[kb_tool] search failed kb={} err={}", kb_id, str(exc)[:200])
            return tool_error(f"知识库检索失败：{str(exc)[:200]}")

        def item_text(item: dict[str, Any]) -> str:
            if item.get("modality") == "image":
                label = (
                    f"第{item['page']}页"
                    if item.get("page")
                    else f"第{item.get('chunk_index', 0) + 1}张"
                )
                url = str(item.get("image_url") or "")
                return f"[图片: {item['file_name']} {label}]" + (
                    f"\n{url}" if url else ""
                )
            return f"[{item['file_name']} #{item['chunk_index']}]\n{item['content']}"

        chunk_text = "\n\n".join(item_text(item) for item in items)
        image_urls: list[str] = []
        for item in items:
            url = str(item.get("image_url") or "")
            if url and url not in image_urls:
                image_urls.append(url)
        structured = {
            "items": items,
            "count": len(items),
            "rerank": outcome.rerank,
            "image_urls": image_urls[: settings.chat_attachment_max_images],
        }
        if kb.llm_provider_key:
            if answer["answer"]:
                text = answer["answer"]
            else:
                note = str(answer.get("answer_error") or "总结失败")
                text = (
                    f"总结失败（{note}），以下为原始检索片段：\n\n{chunk_text}"
                    if chunk_text
                    else "知识库中未检索到相关内容。"
                )
            structured.update(
                {
                    "answer": answer["answer"],
                    "answer_missing": answer["answer_missing"],
                    "answer_fallback": answer["answer_fallback"],
                    "answer_error": answer["answer_error"],
                }
            )
            return tool_ok(text, structured, usable=True)
        if not items:
            return tool_ok("知识库中未检索到相关内容。", structured, usable=False)
        return tool_ok(chunk_text, structured, usable=True)

    return handle


def build_definition(row: KbToolRow) -> McpToolDefinition:
    description = f"检索知识库「{row.name}」中的文档片段。适用于回答与该知识库主题相关的问题。"
    if row.description.strip():
        description += row.description.strip()
    if row.use_llm:
        description += "会根据召回片段整理成答案；片段不足时明确说明知识库缺少该信息。"
    default_limit = max(LIMIT_MIN, min(int(row.top_k or LIMIT_MIN), LIMIT_MAX))
    return McpToolDefinition(
        id=row.tool_id,
        title=row.name,
        description=description,
        remark=f"由知识库自动生成：混合检索 Meilisearch 索引 {row.index_uid}",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索问题或关键词"},
                "limit": {
                    "type": "integer",
                    "description": f"返回片段数上限（{LIMIT_MIN}-{LIMIT_MAX}），不传按知识库默认 {default_limit}",
                    "default": default_limit,
                },
            },
            "required": ["query"],
        },
        output_schema={"type": "object", "properties": {"items": {"type": "array"}}},
        handler=_handler(row.id, default_limit),
        result_mode="reference",
        read_only=True,
        # 检索复用请求级共享 AsyncSession，禁止并行执行。
        parallel_safe=False,
        origin=ORIGIN_KNOWLEDGE_BASE,
        origin_name=row.name,
    )


async def load_kb_tool_rows() -> list[KbToolRow]:
    from sqlalchemy import select

    from app.core.database import SessionLocal
    from app.models.knowledge import KnowledgeBase

    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(KnowledgeBase)
                .where(
                    KnowledgeBase.is_active.is_(True),
                    KnowledgeBase.mcp_exposed.is_(True),
                )
                .order_by(KnowledgeBase.id)
            )
        ).scalars().all()
    return [
        KbToolRow(
            id=row.id,
            name=row.name,
            description=row.description,
            tool_id=row.tool_id,
            index_uid=row.index_uid,
            top_k=row.top_k,
            use_llm=bool(row.llm_provider_key),
        )
        for row in rows
    ]


async def refresh() -> bool:
    global _definitions, _last_rows
    loader = _loader
    if loader is None:
        return False
    try:
        rows = await loader()
    except Exception as exc:  # noqa: BLE001 - keep previous snapshot
        logger.warning("[kb_tool] refresh failed, keeping previous snapshot: {}", str(exc)[:200])
        return False
    definitions: dict[str, McpToolDefinition] = {}
    for row in rows:
        if not row.tool_id.startswith("kb_"):
            logger.warning("[kb_tool] skip invalid tool id {}", row.tool_id)
            continue
        try:
            definitions[row.tool_id] = build_definition(row)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[kb_tool] build {} failed: {}", row.tool_id, exc)
    _definitions = definitions
    if rows != _last_rows:
        _last_rows = list(rows)
        logger.info("[kb_tool] refreshed: {} tools", len(_definitions))
    return True


def definitions() -> tuple[McpToolDefinition, ...]:
    return tuple(_definitions.values())


def configure(loader: Callable[[], Awaitable[list[KbToolRow]]] | None) -> None:
    global _loader, _definitions, _last_rows
    _loader = loader
    _definitions = {}
    _last_rows = None


async def _loop() -> None:
    while True:
        await asyncio.sleep(max(5, int(settings.kb_tool_refresh_seconds)))
        await refresh()


def start_refresh_loop() -> None:
    global _refresh_task
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = asyncio.create_task(_loop())


async def stop_refresh_loop() -> None:
    global _refresh_task
    task, _refresh_task = _refresh_task, None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def reset_state_for_tests() -> None:
    global _loader, _definitions, _refresh_task, _last_rows
    _loader = None
    _definitions = {}
    _refresh_task = None
    _last_rows = None