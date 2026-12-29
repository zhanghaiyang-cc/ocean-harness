"""Answer a KB query strictly from retrieved chunks."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from app.core import llm_registry, model_prices
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.llm import get_direct_chat_model
from app.core.secret_codec import redact_secret_text
from app.core.usage import UsageMeta
from app.models.knowledge import KnowledgeBase
from app.services.kb_models import resolve_kb_model

MISSING_ANSWER = "当前知识库缺少这部分的信息"

ANSWER_SYSTEM_PROMPT = """你是知识库问答助手。只能依据用户消息中提供的知识库片段回答问题。

要求：
1. 不得使用片段之外的任何知识，不得猜测或补充。
2. 不要输出 [文件名 #切片序号] 之类的引用标记或来源标注。
3. 如果片段不足以回答问题，必须只输出：当前知识库缺少这部分的信息
4. 用简洁、自然的中文回答，不要输出分析过程、JSON 或工具调用过程。
"""


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def _chunk_text(items: list[dict[str, Any]]) -> str:
    max_chunks = max(1, int(settings.kb_answer_max_chunks))
    max_chars = max(1000, int(settings.kb_answer_max_chars))
    parts: list[str] = []
    used = 0
    for item in items[:max_chunks]:
        part = (
            f"[{item.get('file_name') or '未知文件'} #{item.get('chunk_index') or 0}]\n"
            f"{item.get('content') or ''}"
        )
        if used + len(part) > max_chars:
            remaining = max_chars - used
            if remaining <= 0:
                break
            part = part[:remaining]
        parts.append(part)
        used += len(part)
        if used >= max_chars:
            break
    return "\n\n".join(parts)


async def summarize(
    session: Any,
    kb: KnowledgeBase,
    query: str,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return answer metadata; never raises so retrieval can degrade gracefully."""
    model_name = kb.llm_model_name
    if not kb.llm_provider_key:
        return {
            "answer": "",
            "answer_missing": False,
            "answer_fallback": False,
            "answer_error": "",
            "llm_model": "",
        }
    if not items:
        return {
            "answer": MISSING_ANSWER,
            "answer_missing": True,
            "answer_fallback": False,
            "answer_error": "",
            "llm_model": model_name,
        }
    try:
        model = await resolve_kb_model(
            session,
            kb.llm_provider_key,
            llm_registry.MODEL_TYPE_TASK,
            label="智能回答模型",
        )
        model_name = model.model_name
    except ServiceError as exc:
        return {
            "answer": "",
            "answer_missing": False,
            "answer_fallback": True,
            "answer_error": exc.message,
            "llm_model": model_name,
        }
    chat_model = get_direct_chat_model(
        base_url=model.base_url,
        api_key=model.api_key,
        model=model.model_name,
        temperature=0.1,
        provider_type=model.provider_type,
        fixed_temperature=model.fixed_temperature,
        max_tokens=800,
        meta=UsageMeta(
            call_point=llm_registry.CALL_POINT_KB_SUMMARY,
            provider_key=model.provider_key,
            model_name=model.model_name,
            vendor=model_prices.vendor_for_base_url(model.base_url),
            input_price_micro=model.input_price_micro,
            output_price_micro=model.output_price_micro,
        ),
    )
    user_prompt = (
        f"用户问题：{query.strip()}\n\n"
        f"知识库片段：\n{_chunk_text(items)}"
    )
    try:
        response = await chat_model.ainvoke(
            [
                SystemMessage(content=ANSWER_SYSTEM_PROMPT),
                HumanMessage(content=user_prompt),
            ]
        )
        answer = _content_to_text(getattr(response, "content", response)).strip()
    except Exception as exc:  # noqa: BLE001 - summary failure must fall back to chunks
        logger.warning("[kb] summary failed kb={} err={}", kb.id, str(exc)[:200])
        return {
            "answer": "",
            "answer_missing": False,
            "answer_fallback": True,
            "answer_error": redact_secret_text(str(exc))[:300],
            "llm_model": model_name,
        }
    if not answer:
        return {
            "answer": "",
            "answer_missing": False,
            "answer_fallback": True,
            "answer_error": "智能回答模型返回空回答",
            "llm_model": model_name,
        }
    if MISSING_ANSWER in answer:
        return {
            "answer": MISSING_ANSWER,
            "answer_missing": True,
            "answer_fallback": False,
            "answer_error": "",
            "llm_model": model_name,
        }
    return {
        "answer": answer,
        "answer_missing": False,
        "answer_fallback": False,
        "answer_error": "",
        "llm_model": model_name,
    }
