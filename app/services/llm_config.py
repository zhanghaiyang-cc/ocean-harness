from __future__ import annotations

import time
from asyncio import gather
from typing import Any

from langchain_core.messages import HumanMessage
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import llm_registry, model_prices, reasoning
from app.core.config import settings
from app.core.errors import ServiceError
from app.core.llm import env_llm_status, get_direct_chat_model
from app.core.secret_codec import (
    SecretCodecError,
    decrypt_secret,
    encrypt_secret,
    mask_api_key,
    redact_secret_text,
    secret_key_source,
)
from app.core.timeutils import utc_iso
from app.mcp.registry import MCP_TOOLS
from app.models.agent import Agent, AgentScenario
from app.models.api_key import ApiKey
from app.models.base import utcnow
from app.models.end_user_account import EndUserAccount
from app.models.knowledge import KnowledgeBase
from app.models.llm import LlmBinding, LlmProvider

PROVIDER_TYPES: tuple[str, ...] = llm_registry.PROVIDER_TYPES
PLUGIN_TYPE_TO_CALL_POINT: dict[str, str] = {
    "gatekeeper": llm_registry.CALL_POINT_GATEKEEPER,
    "reply_finalizer": llm_registry.CALL_POINT_REPLY_FINALIZER,
}


def _provider_view(row: LlmProvider) -> dict[str, Any]:
    style = reasoning.style_for(
        model_prices.vendor_for_base_url(row.base_url),
        row.reasoning_param_style,
        row.model_name,
    )
    control = "none"
    if row.reasoning_supported and reasoning.allowed_levels(style):
        control = "levels"
    return {
        "id": row.id,
        "provider_key": row.provider_key,
        "display_name": row.display_name,
        "provider_type": row.provider_type,
        "base_url": row.base_url,
        "model_name": row.model_name,
        "api_key_hint": row.api_key_hint,
        "extra_body": dict(row.extra_body or {}),
        "fixed_temperature": row.fixed_temperature,
        "verified": row.verified,
        "last_verified_at": utc_iso(row.last_verified_at),
        "last_latency_ms": row.last_latency_ms,
        "last_error": row.last_error,
        "is_active": row.is_active,
        "relay_enabled": row.relay_enabled and row.is_active,
        "remark": row.remark,
        "model_type": row.model_type,
        "model_task": row.model_task,
        "specialized_protocol": row.specialized_protocol,
        "embedding_modality": llm_registry.normalize_embedding_modality(
            row.model_type, row.embedding_modality
        ),
        "embedding_protocol": llm_registry.normalize_embedding_protocol(
            row.model_type, row.embedding_protocol
        ),
        "embedding_dim": row.embedding_dim,
        "context_window_tokens": row.context_window_tokens,
        "catalog_context_window": int(
            (
                model_prices.lookup(
                    model_prices.vendor_for_base_url(row.base_url), row.model_name
                )
                or {}
            ).get("context_window")
            or 0
        ),
        "max_output_tokens": row.max_output_tokens,
        "reasoning_supported": row.reasoning_supported,
        "reasoning_default": row.reasoning_default,
        "reasoning_param_style": row.reasoning_param_style,
        "reasoning_control": control,
        "reasoning_style": style,
        "reasoning_supports_levels": reasoning.supports_levels(style),
        "vision_supported": row.vision_supported,
        "input_price": row.input_price_micro / 1_000_000,
        "output_price": row.output_price_micro / 1_000_000,
        "subscription_plan": model_prices.subscription_plan_for_base_url(row.base_url),
        "created_at": utc_iso(row.created_at),
    }


def _price_to_micro(value: Any) -> int:
    try:
        price = float(value)
    except (TypeError, ValueError) as exc:
        raise ServiceError("price must be a number", 400) from exc
    if not 0 <= price <= 100_000:
        raise ServiceError("price must be between 0 and 100000 (CNY per 1M tokens)", 400)
    return int(round(price * 1_000_000))


MAX_CONTEXT_TOKENS = 10_000_000


def _token_limit(value: Any, field: str) -> int:
    try:
        tokens = int(value or 0)
    except (TypeError, ValueError) as exc:
        raise ServiceError(f"{field} must be an integer", 400) from exc
    if not 0 <= tokens <= MAX_CONTEXT_TOKENS:
        raise ServiceError(f"{field} must be between 0 and {MAX_CONTEXT_TOKENS}", 400)
    return tokens


def _fixed_temperature(
    value: Any, model_type: str, provider_type: str = llm_registry.PROVIDER_TYPE_OPENAI
) -> float | None:
    if model_type != llm_registry.MODEL_TYPE_TASK or value is None:
        return None
    try:
        fixed = float(value)
    except (TypeError, ValueError) as exc:
        raise ServiceError("fixed_temperature must be a number", 400) from exc
    upper = 1 if provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC else 2
    if not 0 <= fixed <= upper:
        raise ServiceError(f"fixed_temperature must be between 0 and {upper}", 400)
    return fixed


def _reasoning_style(value: Any) -> str:
    style = str(value or "").strip()
    if style and style not in reasoning.REASONING_STYLES:
        raise ServiceError(
            f"reasoning_param_style must be one of {reasoning.REASONING_STYLES}", 400
        )
    return style


def _capability_payload(
    data: dict[str, Any],
    *,
    base_url: str,
    model_name: str = "",
    current_style: str = "",
    provider_type: str = llm_registry.PROVIDER_TYPE_OPENAI,
) -> dict[str, Any]:
    context_window = _token_limit(data.get("context_window_tokens"), "context_window_tokens")
    max_output = _token_limit(data.get("max_output_tokens"), "max_output_tokens")
    if context_window and max_output and max_output > context_window:
        raise ServiceError("max_output_tokens 不能大于 context_window_tokens", 400)
    supported = bool(data.get("reasoning_supported", False))
    style_override = (
        _reasoning_style(data.get("reasoning_param_style"))
        if "reasoning_param_style" in data
        else current_style
    )
    raw_default = str(data.get("reasoning_default") or "").strip()
    if provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC:
        # No Anthropic thinking style exists yet; keeping the control on would
        # emit vendor-incompatible parameters.
        supported = False
        raw_default = ""
    style = reasoning.style_for(
        model_prices.vendor_for_base_url(base_url), style_override, model_name
    )
    default = reasoning.normalize_level(raw_default)
    if raw_default and not default:
        raise ServiceError(
            f"reasoning_default must be one of {reasoning.REASONING_LEVELS}", 400
        )
    if default and not supported:
        raise ServiceError("目标模型未开启思考控制，不能设置默认思考强度", 400)
    if supported:
        allowed = reasoning.allowed_levels(style)
        if not allowed:
            raise ServiceError(
                "该模型尚未选择可调节的思考参数格式（开关/档位），无法开启思考控制",
                400,
            )
        if not default:
            default = "medium"
        if default not in allowed:
            raise ServiceError(
                f"该模型只支持思考强度 {'/'.join(allowed)}", 400
            )
    else:
        default = ""
    return {
        "context_window_tokens": context_window,
        "max_output_tokens": max_output,
        "reasoning_supported": supported,
        "reasoning_default": default,
        "reasoning_param_style": style_override,
        # Anthropic message blocks need a different image shape than OpenAI's
        # image_url parts, so the capability stays off for that protocol.
        "vision_supported": bool(data.get("vision_supported", False))
        and provider_type != llm_registry.PROVIDER_TYPE_ANTHROPIC,
    }


def _binding_view(row: LlmBinding) -> dict[str, Any]:
    return {
        "id": row.id,
        "call_point": row.call_point,
        "scenario_id": row.scenario_id,
        "provider_key": row.provider_key,
        "model_name": row.model_name,
        "temperature": row.temperature,
        "extra_body": dict(row.extra_body or {}),
        "reasoning_level": row.reasoning_level,
        "is_active": row.is_active,
        "created_at": utc_iso(row.created_at),
    }


def _resolved_view(resolved: llm_registry.ResolvedModel | None) -> dict[str, Any] | None:
    if resolved is None:
        return None
    return {
        "provider_key": resolved.provider_key,
        "model_name": resolved.model_name,
        "model_label": resolved.model_label,
        "source": resolved.source,
        "temperature": resolved.temperature,
        "fixed_temperature": resolved.fixed_temperature,
        "reasoning_level": resolved.reasoning_level,
        "context_window_tokens": resolved.context_window_tokens,
        "max_output_tokens": resolved.max_output_tokens,
        "vision_supported": resolved.vision_supported,
        "embedding_dim": resolved.embedding_dim,
        "embedding_modality": resolved.embedding_modality,
        "embedding_protocol": resolved.embedding_protocol,
    }


class LlmConfigService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------------ providers

    async def list_providers(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(select(LlmProvider).order_by(LlmProvider.id.asc()))
        ).scalars().all()
        return [_provider_view(row) for row in rows]

    async def get_provider(self, provider_id: int) -> LlmProvider:
        row = await self.session.get(LlmProvider, provider_id)
        if row is None:
            raise ServiceError("provider not found", 404)
        return row

    async def get_provider_by_key(self, provider_key: str) -> LlmProvider | None:
        return (
            await self.session.execute(
                select(LlmProvider).where(LlmProvider.provider_key == provider_key)
            )
        ).scalar_one_or_none()

    async def _provider_reference_counts(self, provider_key: str) -> dict[str, int]:
        bindings = int(
            (
                await self.session.execute(
                    select(func.count(LlmBinding.id)).where(
                        LlmBinding.provider_key == provider_key
                    )
                )
            ).scalar_one()
        )
        agents = int(
            (
                await self.session.execute(
                    select(func.count(Agent.id)).where(Agent.model == provider_key)
                )
            ).scalar_one()
        )
        knowledge = int(
            (
                await self.session.execute(
                    select(func.count(KnowledgeBase.id)).where(
                        or_(
                            KnowledgeBase.embedding_provider_key == provider_key,
                            KnowledgeBase.secondary_embedding_provider_key == provider_key,
                            KnowledgeBase.rerank_provider_key == provider_key,
                            KnowledgeBase.llm_provider_key == provider_key,
                            KnowledgeBase.chunk_llm_provider_key == provider_key,
                        )
                    )
                )
            ).scalar_one()
        )
        return {"bindings": bindings, "agents": agents, "knowledge": knowledge}

    async def create_provider(self, data: dict[str, Any]) -> dict[str, Any]:
        provider_key = str(data.get("provider_key") or "").strip()
        display_name = str(data.get("display_name") or "").strip()
        base_url = str(data.get("base_url") or "").strip()
        model_name = str(data.get("model_name") or "").strip()
        api_key = str(data.get("api_key") or "").strip()
        provider_type = str(data.get("provider_type") or "openai_compatible").strip()
        raw_model_type = str(data.get("model_type") or llm_registry.MODEL_TYPE_TASK).strip()
        raw_model_task = str(data.get("model_task") or "").strip()
        if not provider_key or len(provider_key) > 64:
            raise ServiceError("provider_key is required (<=64 chars)", 400)
        if not model_name or len(model_name) > 128:
            raise ServiceError("model_name is required (<=128 chars)", 400)
        if provider_type not in PROVIDER_TYPES:
            raise ServiceError(f"provider_type must be one of {PROVIDER_TYPES}", 400)
        model_type, model_task = llm_registry.normalize_model_choice(
            raw_model_type, raw_model_task
        )
        if model_type not in llm_registry.MODEL_TYPES:
            raise ServiceError(f"model_type must be one of {llm_registry.MODEL_TYPES}", 400)
        if model_type == llm_registry.MODEL_TYPE_SPECIALIZED:
            if model_task not in llm_registry.MODEL_TASKS:
                raise ServiceError(
                    f"model_task must be one of {llm_registry.MODEL_TASKS}", 400
                )
            if model_task not in llm_registry.SUPPORTED_MODEL_TASKS:
                raise ServiceError(
                    f"专用任务「{llm_registry.MODEL_TASK_LABELS.get(model_task, model_task)}」暂未支持",
                    400,
                )
        if (
            provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC
            and model_type != llm_registry.MODEL_TYPE_TASK
        ):
            raise ServiceError("Anthropic 协议仅支持文字（task）模型", 400)
        specialized_protocol = llm_registry.normalize_specialized_protocol(
            model_type, model_task, str(data.get("specialized_protocol") or "")
        )
        allowed_protocols = llm_registry.allowed_specialized_protocols(
            model_type, model_task
        )
        if specialized_protocol and specialized_protocol not in allowed_protocols:
            raise ServiceError(
                f"specialized_protocol must be one of {allowed_protocols}",
                400,
            )
        embedding_modality = ""
        embedding_protocol = ""
        if model_type == llm_registry.MODEL_TYPE_EMBEDDING:
            raw_modality = str(data.get("embedding_modality") or "").strip()
            raw_protocol = str(data.get("embedding_protocol") or "").strip()
            if raw_modality and raw_modality not in llm_registry.EMBEDDING_MODALITIES:
                raise ServiceError(
                    f"embedding_modality must be one of {llm_registry.EMBEDDING_MODALITIES}",
                    400,
                )
            if raw_protocol and raw_protocol not in llm_registry.EMBEDDING_PROTOCOLS:
                raise ServiceError(
                    f"embedding_protocol must be one of {llm_registry.EMBEDDING_PROTOCOLS}",
                    400,
                )
            embedding_modality = llm_registry.normalize_embedding_modality(
                model_type, raw_modality
            )
            embedding_protocol = llm_registry.normalize_embedding_protocol(
                model_type, raw_protocol
            )
        if not base_url.startswith(("http://", "https://")) or len(base_url) > 512:
            raise ServiceError("base_url must start with http(s):// and be <=512 chars", 400)
        if not api_key:
            raise ServiceError("api_key is required on create", 400)
        if await self.get_provider_by_key(provider_key) is not None:
            raise ServiceError("provider_key already exists", 409)
        try:
            cipher = encrypt_secret(api_key)
        except SecretCodecError as exc:
            raise ServiceError(f"cannot encrypt api_key: {exc}", 400) from exc
        input_price = data.get("input_price")
        output_price = data.get("output_price")
        if (input_price is None or output_price is None) and not model_prices.is_subscription_base_url(
            base_url
        ):
            hit = model_prices.lookup(
                model_prices.vendor_for_base_url(base_url), model_name
            )
            if hit is not None:
                input_price = hit["input_price"] if input_price is None else input_price
                output_price = hit["output_price"] if output_price is None else output_price
        capability = (
            _capability_payload(
                data,
                base_url=base_url,
                model_name=model_name,
                provider_type=provider_type,
            )
            if model_type == llm_registry.MODEL_TYPE_TASK
            else {
                "context_window_tokens": 0,
                "max_output_tokens": 0,
                "reasoning_supported": False,
                "reasoning_default": "",
                "reasoning_param_style": "",
                "vision_supported": False,
            }
        )
        fixed_temperature = _fixed_temperature(
            data.get("fixed_temperature"), model_type, provider_type
        )
        row = LlmProvider(
            provider_key=provider_key,
            display_name=display_name or provider_key,
            provider_type=provider_type,
            base_url=base_url,
            model_name=model_name,
            api_key_cipher=cipher,
            api_key_hint=mask_api_key(api_key),
            extra_body=data.get("extra_body") if isinstance(data.get("extra_body"), dict) else None,
            fixed_temperature=fixed_temperature,
            is_active=bool(data.get("is_active", True)),
            relay_enabled=bool(data.get("relay_enabled"))
            and bool(data.get("is_active", True))
            and model_type == llm_registry.MODEL_TYPE_TASK,
            remark=str(data.get("remark") or "")[:255],
            model_type=model_type,
            model_task=model_task,
            specialized_protocol=specialized_protocol,
            embedding_modality=embedding_modality,
            embedding_protocol=embedding_protocol,
            input_price_micro=_price_to_micro(0 if input_price is None else input_price),
            output_price_micro=_price_to_micro(0 if output_price is None else output_price),
            **capability,
        )
        self.session.add(row)
        await self.session.flush()
        result = await self._run_connectivity(row, model_name)
        self._apply_verification(row, result)
        if not result["ok"]:
            error = result["error"]
            await self.session.rollback()
            raise ServiceError(f"connectivity check failed: {error}", 400)
        await self._commit_and_refresh()
        await self.session.refresh(row)
        return _provider_view(row)

    async def update_provider(self, provider_id: int, data: dict[str, Any]) -> dict[str, Any]:
        row = await self.get_provider(provider_id)
        previous_model = row.model_name
        previous_base_url = row.base_url
        if "provider_key" in data and data["provider_key"] is not None:
            key = str(data["provider_key"]).strip()
            if not key or len(key) > 64:
                raise ServiceError("provider_key is invalid", 400)
            clash = await self.get_provider_by_key(key)
            if clash is not None and clash.id != provider_id:
                raise ServiceError("provider_key already exists", 409)
            if key != row.provider_key:
                old_key = row.provider_key
                await self.session.execute(
                    update(LlmBinding)
                    .where(LlmBinding.provider_key == old_key)
                    .values(provider_key=key)
                )
                await self.session.execute(
                    update(Agent).where(Agent.model == old_key).values(model=key)
                )
                api_keys = (
                    await self.session.execute(
                        select(ApiKey).where(ApiKey.allowed_provider_keys.is_not(None))
                    )
                ).scalars().all()
                for api_key in api_keys:
                    allowed = list(api_key.allowed_provider_keys or [])
                    if old_key in allowed:
                        api_key.allowed_provider_keys = [
                            key if item == old_key else item for item in allowed
                        ]
                accounts = (
                    await self.session.execute(
                        select(EndUserAccount).where(
                            EndUserAccount.allowed_provider_keys.is_not(None)
                        )
                    )
                ).scalars().all()
                for account in accounts:
                    allowed = list(account.allowed_provider_keys or [])
                    if old_key in allowed:
                        account.allowed_provider_keys = [
                            key if item == old_key else item for item in allowed
                        ]
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.rerank_provider_key == old_key)
                    .values(rerank_provider_key=key)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.llm_provider_key == old_key)
                    .values(llm_provider_key=key)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.chunk_llm_provider_key == old_key)
                    .values(chunk_llm_provider_key=key)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.embedding_provider_key == old_key)
                    .values(embedding_provider_key=key)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.secondary_embedding_provider_key == old_key)
                    .values(secondary_embedding_provider_key=key)
                )
                # 展示名与 Ocean 标识保持一致，改标识时一并改名
                row.display_name = key
            row.provider_key = key
        if "display_name" in data and data["display_name"] is not None:
            row.display_name = str(data["display_name"]).strip()[:80] or row.provider_key
        if "base_url" in data and data["base_url"] is not None:
            base_url = str(data["base_url"]).strip()
            if not base_url.startswith(("http://", "https://")) or len(base_url) > 512:
                raise ServiceError("base_url is invalid", 400)
            row.base_url = base_url
        if "model_name" in data and data["model_name"] is not None:
            model_name = str(data["model_name"]).strip()
            if not model_name or len(model_name) > 128:
                raise ServiceError("model_name is invalid", 400)
            if model_name != row.model_name:
                row.model_name = model_name
                await self.session.execute(
                    update(LlmBinding)
                    .where(LlmBinding.provider_key == row.provider_key)
                    .values(model_name=model_name)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.rerank_provider_key == row.provider_key)
                    .values(rerank_model_name=model_name)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.llm_provider_key == row.provider_key)
                    .values(llm_model_name=model_name)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.chunk_llm_provider_key == row.provider_key)
                    .values(chunk_llm_model_name=model_name)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.embedding_provider_key == row.provider_key)
                    .values(embedding_model_name=model_name)
                )
                await self.session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.secondary_embedding_provider_key == row.provider_key)
                    .values(secondary_embedding_model_name=model_name)
                )
        if "provider_type" in data and data["provider_type"] is not None:
            provider_type = str(data["provider_type"]).strip()
            if provider_type not in PROVIDER_TYPES:
                raise ServiceError(f"provider_type must be one of {PROVIDER_TYPES}", 400)
            row.provider_type = provider_type
        type_changed = False
        if any(
            key in data
            for key in ("model_type", "model_task", "specialized_protocol")
        ):
            raw_type = (
                str(data["model_type"]).strip()
                if data.get("model_type") is not None
                else row.model_type
            )
            raw_task = (
                str(data["model_task"] or "").strip()
                if "model_task" in data
                else row.model_task
            )
            new_type, new_task = llm_registry.normalize_model_choice(raw_type, raw_task)
            if new_type not in llm_registry.MODEL_TYPES:
                raise ServiceError(f"model_type must be one of {llm_registry.MODEL_TYPES}", 400)
            if new_type == llm_registry.MODEL_TYPE_SPECIALIZED:
                if new_task not in llm_registry.MODEL_TASKS:
                    raise ServiceError(
                        f"model_task must be one of {llm_registry.MODEL_TASKS}", 400
                    )
                if (
                    new_task != row.model_task
                    and new_task not in llm_registry.SUPPORTED_MODEL_TASKS
                ):
                    raise ServiceError(
                        f"专用任务「{llm_registry.MODEL_TASK_LABELS.get(new_task, new_task)}」暂未支持",
                        400,
                    )
            else:
                new_task = ""
            raw_protocol = (
                str(data.get("specialized_protocol") or "").strip()
                if "specialized_protocol" in data
                else row.specialized_protocol
            )
            new_protocol = llm_registry.normalize_specialized_protocol(
                new_type, new_task, raw_protocol
            )
            new_allowed_protocols = llm_registry.allowed_specialized_protocols(
                new_type, new_task
            )
            if new_protocol and new_protocol not in new_allowed_protocols:
                raise ServiceError(
                    f"specialized_protocol must be one of {new_allowed_protocols}",
                    400,
                )
            type_task_changed = (
                new_type != row.model_type or new_task != row.model_task
            )
            protocol_changed = new_protocol != row.specialized_protocol
            if type_task_changed or protocol_changed:
                if type_task_changed:
                    # Type/task is part of every route's contract: reject before probing so a
                    # task->embedding switch is not first validated with a chat ping.
                    binding_count = int(
                        (
                            await self.session.execute(
                                select(func.count(LlmBinding.id)).where(
                                    LlmBinding.provider_key == row.provider_key
                                )
                            )
                        ).scalar_one()
                    )
                    agent_count = int(
                        (
                            await self.session.execute(
                                select(func.count(Agent.id)).where(Agent.model == row.provider_key)
                            )
                        ).scalar_one()
                    )
                    kb_count = int(
                        (
                            await self.session.execute(
                                select(func.count(KnowledgeBase.id)).where(
                                    or_(
                                        KnowledgeBase.rerank_provider_key == row.provider_key,
                                        KnowledgeBase.llm_provider_key == row.provider_key,
                                        KnowledgeBase.chunk_llm_provider_key == row.provider_key,
                                        KnowledgeBase.embedding_provider_key == row.provider_key,
                                        KnowledgeBase.secondary_embedding_provider_key
                                        == row.provider_key,
                                    )
                                )
                            )
                        ).scalar_one()
                    )
                    if binding_count or agent_count:
                        raise ServiceError("模型已被绑定引用，请先解除绑定再修改类型", 409)
                    if kb_count:
                        raise ServiceError(
                            "模型已被知识库引用，请先在知识库中解除模型配置再修改类型", 409
                        )
                    row.embedding_dim = 0
                row.model_type = new_type
                row.model_task = new_task
                row.specialized_protocol = new_protocol
                type_changed = True
        if (
            row.provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC
            and row.model_type != llm_registry.MODEL_TYPE_TASK
        ):
            raise ServiceError("Anthropic 协议仅支持文字（task）模型", 400)
        if row.provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC:
            # Protocol switch alone must not keep OpenAI-only capabilities.
            row.reasoning_supported = False
            row.reasoning_default = ""
            row.vision_supported = False
        if row.model_type == llm_registry.MODEL_TYPE_EMBEDDING:
            raw_modality = (
                str(data.get("embedding_modality") or "").strip()
                if "embedding_modality" in data
                else llm_registry.normalize_embedding_modality(
                    row.model_type, row.embedding_modality
                )
            )
            raw_protocol = (
                str(data.get("embedding_protocol") or "").strip()
                if "embedding_protocol" in data
                else llm_registry.normalize_embedding_protocol(
                    row.model_type, row.embedding_protocol
                )
            )
            if raw_modality and raw_modality not in llm_registry.EMBEDDING_MODALITIES:
                raise ServiceError(
                    f"embedding_modality must be one of {llm_registry.EMBEDDING_MODALITIES}",
                    400,
                )
            if raw_protocol and raw_protocol not in llm_registry.EMBEDDING_PROTOCOLS:
                raise ServiceError(
                    f"embedding_protocol must be one of {llm_registry.EMBEDDING_PROTOCOLS}",
                    400,
                )
            new_modality = llm_registry.normalize_embedding_modality(
                row.model_type, raw_modality
            )
            new_embedding_protocol = llm_registry.normalize_embedding_protocol(
                row.model_type, raw_protocol
            )
            embedding_config_changed = (
                new_modality
                != llm_registry.normalize_embedding_modality(
                    row.model_type, row.embedding_modality
                )
                or new_embedding_protocol
                != llm_registry.normalize_embedding_protocol(
                    row.model_type, row.embedding_protocol
                )
            )
            if embedding_config_changed:
                references = await self._provider_reference_counts(row.provider_key)
                if references["bindings"]:
                    raise ServiceError(
                        "模型已被路由绑定引用，请先解除绑定再修改向量模态或协议", 409
                    )
                if references["knowledge"]:
                    raise ServiceError(
                        "模型已被知识库引用，请先在知识库中解除模型配置再修改向量模态或协议",
                        409,
                    )
                row.embedding_modality = new_modality
                row.embedding_protocol = new_embedding_protocol
                row.embedding_dim = 0
                type_changed = True
        else:
            row.embedding_modality = ""
            row.embedding_protocol = ""
        capability_keys = (
            "context_window_tokens",
            "max_output_tokens",
            "reasoning_supported",
            "reasoning_default",
            "reasoning_param_style",
            "vision_supported",
            "base_url",
        )
        if row.model_type != llm_registry.MODEL_TYPE_TASK:
            row.context_window_tokens = 0
            row.max_output_tokens = 0
            row.reasoning_supported = False
            row.reasoning_default = ""
            row.reasoning_param_style = ""
            row.vision_supported = False
            row.fixed_temperature = None
        elif type_changed or any(key in data for key in capability_keys):
            context_window = (
                _token_limit(data.get("context_window_tokens"), "context_window_tokens")
                if "context_window_tokens" in data
                else row.context_window_tokens
            )
            max_output = (
                _token_limit(data.get("max_output_tokens"), "max_output_tokens")
                if "max_output_tokens" in data
                else row.max_output_tokens
            )
            if context_window and max_output and max_output > context_window:
                raise ServiceError("max_output_tokens 不能大于 context_window_tokens", 400)
            supported = row.reasoning_supported
            if "reasoning_supported" in data and data["reasoning_supported"] is not None:
                supported = bool(data["reasoning_supported"])
            raw_default = (
                data.get("reasoning_default")
                if "reasoning_default" in data
                else row.reasoning_default
            )
            if row.provider_type == llm_registry.PROVIDER_TYPE_ANTHROPIC:
                supported = False
                raw_default = ""
            # Turning capability off without touching the default should clear it
            # instead of forcing every caller to send both fields.
            if (
                not supported
                and "reasoning_supported" in data
                and "reasoning_default" not in data
            ):
                raw_default = ""
            raw_default_text = str(raw_default or "").strip()
            default = reasoning.normalize_level(raw_default_text)
            if raw_default_text and not default:
                raise ServiceError(
                    f"reasoning_default must be one of {reasoning.REASONING_LEVELS}", 400
                )
            if default and not supported:
                raise ServiceError("目标模型未开启思考控制，不能设置默认思考强度", 400)
            style = (
                _reasoning_style(data.get("reasoning_param_style"))
                if "reasoning_param_style" in data
                else row.reasoning_param_style
            )
            effective_style = reasoning.style_for(
                model_prices.vendor_for_base_url(row.base_url), style, row.model_name
            )
            if supported:
                allowed = reasoning.allowed_levels(effective_style)
                if not allowed:
                    raise ServiceError(
                        "该模型尚未选择可调节的思考参数格式（开关/档位），无法开启思考控制",
                        400,
                    )
                if not default:
                    default = "medium"
                if default not in allowed:
                    raise ServiceError(
                        f"该模型只支持思考强度 {'/'.join(allowed)}", 400
                    )
            else:
                default = ""
            row.context_window_tokens = context_window
            row.max_output_tokens = max_output
            row.reasoning_supported = supported
            row.reasoning_default = default
            row.reasoning_param_style = style
            row.vision_supported = (
                bool(data.get("vision_supported", row.vision_supported))
                if row.model_type == llm_registry.MODEL_TYPE_TASK
                and row.provider_type != llm_registry.PROVIDER_TYPE_ANTHROPIC
                else False
            )
        if "fixed_temperature" in data:
            row.fixed_temperature = _fixed_temperature(
                data.get("fixed_temperature"), row.model_type, row.provider_type
            )
        api_key = str(data.get("api_key") or "").strip()
        if api_key:
            try:
                row.api_key_cipher = encrypt_secret(api_key)
            except SecretCodecError as exc:
                raise ServiceError(f"cannot encrypt api_key: {exc}", 400) from exc
            row.api_key_hint = mask_api_key(api_key)
        if "extra_body" in data:
            value = data.get("extra_body")
            if value is not None and not isinstance(value, dict):
                raise ServiceError("extra_body must be an object", 400)
            row.extra_body = value
        if "is_active" in data and data["is_active"] is not None:
            row.is_active = bool(data["is_active"])
        if "relay_enabled" in data and data["relay_enabled"] is not None:
            row.relay_enabled = bool(data["relay_enabled"]) and (
                row.model_type == llm_registry.MODEL_TYPE_TASK
            )
        if not row.is_active:
            row.relay_enabled = False
        if "remark" in data and data["remark"] is not None:
            row.remark = str(data["remark"])[:255]
        if "input_price" in data and data["input_price"] is not None:
            row.input_price_micro = _price_to_micro(data["input_price"])
        if "output_price" in data and data["output_price"] is not None:
            row.output_price_micro = _price_to_micro(data["output_price"])
        # A model or endpoint switch usually means the old price no longer applies;
        # re-read the catalog unless the caller pinned a price explicitly.
        if (row.model_name != previous_model or row.base_url != previous_base_url) and (
            data.get("input_price") is None or data.get("output_price") is None
        ):
            if model_prices.is_subscription_base_url(row.base_url):
                row.input_price_micro = 0
                row.output_price_micro = 0
            else:
                hit = model_prices.lookup(
                    model_prices.vendor_for_base_url(row.base_url), row.model_name
                )
                if hit is not None:
                    if data.get("input_price") is None:
                        row.input_price_micro = _price_to_micro(hit["input_price"])
                    if data.get("output_price") is None:
                        row.output_price_micro = _price_to_micro(hit["output_price"])
        # Disabling a broken model must stay possible; everything else has to pass.
        deactivate_only = data.get("is_active") is False and not type_changed and not any(
            key in data for key in ("provider_key", "base_url", "model_name", "api_key")
        )
        if not deactivate_only:
            result = await self._run_connectivity(row)
            self._apply_verification(row, result)
            if not result["ok"]:
                error = result["error"]
                await self.session.rollback()
                raise ServiceError(f"connectivity check failed: {error}", 400)
        await self._commit_and_refresh()
        return _provider_view(row)

    async def toggle_provider(
        self,
        provider_id: int,
        *,
        is_active: bool | None = None,
        relay_enabled: bool | None = None,
    ) -> dict[str, Any]:
        row = await self.get_provider(provider_id)
        was_active = row.is_active
        if is_active is False:
            row.is_active = False
            row.relay_enabled = False
        else:
            if is_active is True:
                row.is_active = True
                if not was_active and relay_enabled is None:
                    row.relay_enabled = False
            if relay_enabled is True:
                if row.model_type != llm_registry.MODEL_TYPE_TASK:
                    raise ServiceError("仅文本模型支持转发", 400)
                row.relay_enabled = True
                row.is_active = True
            elif relay_enabled is False:
                row.relay_enabled = False
        await self._commit_and_refresh()
        return _provider_view(row)

    async def delete_provider(self, provider_id: int) -> None:
        row = await self.get_provider(provider_id)
        if row.is_active:
            raise ServiceError("当前模型使用中，如需删除先修改状态", 409)
        count = int(
            (
                await self.session.execute(
                    select(func.count(LlmBinding.id)).where(LlmBinding.provider_key == row.provider_key)
                )
            ).scalar_one()
        )
        if count:
            raise ServiceError("provider is referenced by bindings", 409)
        kb_count = int(
            (
                await self.session.execute(
                    select(func.count(KnowledgeBase.id)).where(
                        or_(
                            KnowledgeBase.rerank_provider_key == row.provider_key,
                            KnowledgeBase.llm_provider_key == row.provider_key,
                            KnowledgeBase.chunk_llm_provider_key == row.provider_key,
                            KnowledgeBase.embedding_provider_key == row.provider_key,
                            KnowledgeBase.secondary_embedding_provider_key
                            == row.provider_key,
                        )
                    )
                )
            ).scalar_one()
        )
        if kb_count:
            raise ServiceError("模型被知识库引用，请先在知识库中解除", 409)
        await self._drop_from_api_key_whitelists(row.provider_key)
        await self.session.delete(row)
        await self._commit_and_refresh()

    async def _drop_from_api_key_whitelists(self, provider_key: str) -> None:
        """Deleting a model must revoke it from every key, otherwise a later
        model reusing the same provider_key would be silently granted."""
        api_keys = (
            await self.session.execute(
                select(ApiKey).where(ApiKey.allowed_provider_keys.is_not(None))
            )
        ).scalars().all()
        for api_key in api_keys:
            allowed = list(api_key.allowed_provider_keys or [])
            if provider_key in allowed:
                remaining = [item for item in allowed if item != provider_key]
                api_key.allowed_provider_keys = remaining or None
        accounts = (
            await self.session.execute(
                select(EndUserAccount).where(
                    EndUserAccount.allowed_provider_keys.is_not(None)
                )
            )
        ).scalars().all()
        for account in accounts:
            allowed = list(account.allowed_provider_keys or [])
            if provider_key in allowed:
                # Keep an explicit [] as deny-all instead of flipping to inherit.
                account.allowed_provider_keys = [
                    item for item in allowed if item != provider_key
                ]

    async def test_provider(
        self, provider_id: int, model_name: str = ""
    ) -> dict[str, Any]:
        row = await self.get_provider(provider_id)
        result = await self._run_connectivity(row, model_name)
        self._apply_verification(row, result)
        await self.session.commit()
        await llm_registry.refresh()
        return result

    async def test_all_providers(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(select(LlmProvider).order_by(LlmProvider.id.asc()))
        ).scalars().all()
        results = await gather(*(self._run_connectivity(row) for row in rows))
        for row, result in zip(rows, results, strict=True):
            self._apply_verification(row, result)
        await self.session.commit()
        await llm_registry.refresh()
        return [
            {
                "provider_id": row.id,
                "provider_key": row.provider_key,
                "display_name": row.display_name or row.provider_key,
                **result,
            }
            for row, result in zip(rows, results, strict=True)
        ]

    async def _run_connectivity(self, row: LlmProvider, model_name: str = "") -> dict[str, Any]:
        target_model = (model_name or row.model_name or "").strip()
        if not target_model:
            target_model = await self._latest_binding_model(row.provider_key)
        if not target_model:
            return {
                "ok": False,
                "latency_ms": 0,
                "model": "",
                "error": "model_name is required",
            }
        try:
            api_key = decrypt_secret(row.api_key_cipher)
        except SecretCodecError as exc:
            return {
                "ok": False,
                "latency_ms": 0,
                "model": target_model,
                "error": redact_secret_text(str(exc)),
            }
        if row.model_type == llm_registry.MODEL_TYPE_EMBEDDING:
            from app.core.embedding import probe_embedding, probe_image_embedding

            modality = llm_registry.normalize_embedding_modality(
                row.model_type, row.embedding_modality
            )
            protocol = llm_registry.normalize_embedding_protocol(
                row.model_type, row.embedding_protocol
            )
            text_probe = await probe_embedding(
                base_url=row.base_url,
                api_key=api_key,
                model=target_model,
                protocol=protocol,
            )
            image_probe = None
            if modality != llm_registry.EMBEDDING_MODALITY_TEXT:
                image_probe = await probe_image_embedding(
                    base_url=row.base_url,
                    api_key=api_key,
                    model=target_model,
                    protocol=protocol,
                )
            ok = bool(text_probe["ok"])
            error = str(text_probe["error"])
            dim = int(text_probe["dim"])
            if image_probe is not None:
                ok = ok and bool(image_probe["ok"])
                if not image_probe["ok"]:
                    error = f"图片探针失败：{image_probe['error']}"
                elif int(image_probe["dim"]) != dim:
                    ok = False
                    error = (
                        "文字与图片向量维度不一致："
                        f"文字 {dim} / 图片 {int(image_probe['dim'])}"
                    )
            return {
                "ok": ok,
                "latency_ms": max(
                    int(text_probe["latency_ms"]),
                    int((image_probe or {}).get("latency_ms") or 0),
                ),
                "model": target_model,
                "error": error,
                "dim": dim if ok else 0,
                "embedding_modality": modality,
                "embedding_protocol": protocol,
                "text_ok": bool(text_probe["ok"]),
                "text_dim": int(text_probe["dim"]),
                "image_ok": bool(image_probe["ok"]) if image_probe is not None else None,
                "image_dim": int(image_probe["dim"]) if image_probe is not None else 0,
            }
        if (
            row.model_type == llm_registry.MODEL_TYPE_SPECIALIZED
            and row.model_task == llm_registry.MODEL_TASK_RERANK
        ):
            from app.core.rerank import probe_rerank

            probe = await probe_rerank(
                base_url=row.base_url,
                api_key=api_key,
                model=target_model,
                protocol=row.specialized_protocol,
            )
            return {
                "ok": bool(probe["ok"]),
                "latency_ms": int(probe["latency_ms"]),
                "model": target_model,
                "error": str(probe["error"]),
            }
        if (
            row.model_type == llm_registry.MODEL_TYPE_SPECIALIZED
            and row.model_task == llm_registry.MODEL_TASK_TEXT_TO_IMAGE
        ):
            from app.core.image_gen import probe_text_to_image

            probe = await probe_text_to_image(
                base_url=row.base_url,
                api_key=api_key,
                model=target_model,
                protocol=llm_registry.normalize_specialized_protocol(
                    row.model_type, row.model_task, row.specialized_protocol
                ),
            )
            return {
                "ok": bool(probe["ok"]),
                "latency_ms": int(probe["latency_ms"]),
                "model": target_model,
                "error": str(probe["error"]),
            }
        started = time.monotonic()
        try:
            model = get_direct_chat_model(
                base_url=row.base_url,
                api_key=api_key,
                model=target_model,
                provider_type=row.provider_type,
                fixed_temperature=row.fixed_temperature,
                max_tokens=1,
                extra_body=dict(row.extra_body or {}),
            )
            await model.ainvoke([HumanMessage(content="ping")])
            return {
                "ok": True,
                "latency_ms": int((time.monotonic() - started) * 1000),
                "model": target_model,
                "error": "",
            }
        except Exception as exc:  # noqa: BLE001 - report failures as data
            return {
                "ok": False,
                "latency_ms": int((time.monotonic() - started) * 1000),
                "model": target_model,
                "error": redact_secret_text(str(exc)),
            }

    @staticmethod
    def _apply_verification(row: LlmProvider, result: dict[str, Any]) -> None:
        row.verified = bool(result.get("ok"))
        row.last_latency_ms = int(result.get("latency_ms") or 0)
        row.last_error = str(result.get("error") or "")[:500]
        row.last_verified_at = utcnow() if row.verified else None
        if row.model_type == llm_registry.MODEL_TYPE_EMBEDDING:
            row.embedding_dim = int(result.get("dim") or 0) if row.verified else 0

    # ------------------------------------------------------------------ bindings

    async def list_bindings(
        self, *, call_point: str = "", scenario_id: str | None = None
    ) -> list[dict[str, Any]]:
        stmt = select(LlmBinding).order_by(LlmBinding.id.asc())
        if call_point:
            stmt = stmt.where(LlmBinding.call_point == call_point)
        if scenario_id is not None:
            stmt = stmt.where(LlmBinding.scenario_id == scenario_id)
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_binding_view(row) for row in rows]

    async def create_binding(self, data: dict[str, Any]) -> dict[str, Any]:
        payload = await self._validate_binding(data)
        existing = (
            await self.session.execute(
                select(LlmBinding).where(
                    LlmBinding.call_point == payload["call_point"],
                    LlmBinding.scenario_id == payload["scenario_id"],
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise ServiceError("binding already exists for this call_point/scenario", 409)
        row = LlmBinding(**payload)
        self.session.add(row)
        try:
            await self._commit_and_refresh()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ServiceError("binding already exists for this call_point/scenario", 409) from exc
        await self.session.refresh(row)
        return _binding_view(row)

    async def get_binding(self, binding_id: int) -> LlmBinding:
        row = await self.session.get(LlmBinding, binding_id)
        if row is None:
            raise ServiceError("binding not found", 404)
        return row

    async def update_binding(self, binding_id: int, data: dict[str, Any]) -> dict[str, Any]:
        row = await self.get_binding(binding_id)
        merged = {
            "call_point": data.get("call_point", row.call_point),
            "scenario_id": data.get("scenario_id", row.scenario_id),
            "provider_key": data.get("provider_key", row.provider_key),
            "model_name": data.get("model_name", row.model_name),
            "temperature": data.get("temperature", row.temperature),
            "extra_body": data.get("extra_body", row.extra_body),
            "reasoning_level": data.get("reasoning_level", row.reasoning_level),
            "is_active": data.get("is_active", row.is_active),
        }
        payload = await self._validate_binding(merged)
        for key, value in payload.items():
            setattr(row, key, value)
        try:
            await self._commit_and_refresh()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ServiceError("binding already exists for this call_point/scenario", 409) from exc
        return _binding_view(row)

    async def delete_binding(self, binding_id: int) -> None:
        row = await self.session.get(LlmBinding, binding_id)
        if row is None:
            raise ServiceError("binding not found", 404)
        await self.session.delete(row)
        await self._commit_and_refresh()

    # ------------------------------------------------------------------ routing/admin helpers

    async def describe_routing(self, *, scenario_id: str = "") -> dict[str, Any]:
        # The system default and embedding cards are always global.
        default_effective = llm_registry.resolve(llm_registry.CALL_POINT_DEFAULT, "", "")
        stages = []
        for call_point in llm_registry.STAGE_CALL_POINTS:
            if call_point == llm_registry.CALL_POINT_DEFAULT:
                continue
            stages.append(
                {
                    "call_point": call_point,
                    "label": llm_registry.CALL_POINT_LABELS.get(call_point, call_point),
                    "effective": _resolved_view(llm_registry.resolve(call_point, scenario_id)),
                }
            )
        plugins = []
        for tool in MCP_TOOLS.tools:
            if not tool.plugin_type:
                continue
            call_point = PLUGIN_TYPE_TO_CALL_POINT.get(tool.plugin_type, tool.plugin_type)
            plugins.append(
                {
                    "plugin_id": tool.id,
                    "name": tool.title,
                    "plugin_type": tool.plugin_type,
                    "call_point": call_point,
                    "effective": _resolved_view(
                        llm_registry.resolve(call_point, scenario_id, tool.id)
                    ),
                }
            )
        return {
            "scenario_id": scenario_id,
            "dynamic_enabled": settings.llm_dynamic_enabled,
            "default_effective": _resolved_view(default_effective),
            "stages": stages,
            "plugins": plugins,
            "embedding_default": {
                "call_point": llm_registry.CALL_POINT_EMBEDDING_DEFAULT,
                "label": "默认向量模型",
                "effective": _resolved_view(llm_registry.resolve_embedding_default()),
            },
            "bindings": await self.list_bindings(),
            "env": env_llm_status(),
            "secret_key_source": secret_key_source(),
            "snapshot": {
                "loaded": llm_registry.snapshot_loaded(),
                "age_seconds": int(llm_registry.snapshot_age_seconds()),
            },
        }

    async def import_env_provider(self) -> dict[str, Any]:
        if not settings.llm_api_key:
            raise ServiceError("OH_LLM_API_KEY is empty; nothing to import", 400)
        provider = await self.get_provider_by_key("env-default")
        if provider is None:
            provider = LlmProvider(
                provider_key="env-default",
                display_name=f"env:{settings.llm_model}",
                provider_type="openai_compatible",
                base_url=settings.llm_base_url,
                model_name=settings.llm_model,
                api_key_cipher=encrypt_secret(settings.llm_api_key),
                api_key_hint=mask_api_key(settings.llm_api_key),
                extra_body=None,
                verified=False,
                is_active=True,
                remark="Imported from environment variables",
            )
            self.session.add(provider)
            await self.session.flush()
        else:
            provider.base_url = settings.llm_base_url
            provider.model_name = settings.llm_model
            provider.display_name = f"env:{settings.llm_model}"
            provider.api_key_cipher = encrypt_secret(settings.llm_api_key)
            provider.api_key_hint = mask_api_key(settings.llm_api_key)
            provider.verified = False
            provider.last_error = ""
            provider.is_active = True
        if (
            not provider.input_price_micro
            and not provider.output_price_micro
            and not model_prices.is_subscription_base_url(provider.base_url)
        ):
            hit = model_prices.lookup(
                model_prices.vendor_for_base_url(provider.base_url), provider.model_name
            )
            if hit is not None:
                provider.input_price_micro = _price_to_micro(hit["input_price"])
                provider.output_price_micro = _price_to_micro(hit["output_price"])
        binding = (
            await self.session.execute(
                select(LlmBinding).where(
                    LlmBinding.call_point == llm_registry.CALL_POINT_DEFAULT,
                    LlmBinding.scenario_id == "",
                )
            )
        ).scalar_one_or_none()
        if binding is None:
            binding = LlmBinding(
                call_point=llm_registry.CALL_POINT_DEFAULT,
                scenario_id="",
                provider_key="env-default",
                model_name=settings.llm_model,
                is_active=True,
            )
            self.session.add(binding)
        else:
            binding.provider_key = "env-default"
            binding.model_name = settings.llm_model
            binding.is_active = True
        await self._commit_and_refresh()
        return {
            "provider": _provider_view(provider),
            "binding": _binding_view(binding),
        }

    async def ensure_bootstrap(self) -> None:
        if not settings.llm_bootstrap_from_env:
            return
        count = int(
            (await self.session.execute(select(func.count(LlmProvider.id)))).scalar_one()
        )
        if count or not settings.llm_api_key:
            return
        try:
            await self.import_env_provider()
        except SecretCodecError as exc:
            # A broken OH_SECRET_KEY must not prevent the app from booting; the
            # admin can still configure providers after fixing it.
            from loguru import logger

            logger.warning("[LLM] bootstrap skipped (secret codec): {}", str(exc)[:160])

    async def load_snapshot(self) -> tuple[list[llm_registry.ProviderRow], list[llm_registry.BindingRow]]:
        providers = (
            await self.session.execute(select(LlmProvider).order_by(LlmProvider.id.asc()))
        ).scalars().all()
        bindings = (
            await self.session.execute(select(LlmBinding).order_by(LlmBinding.id.asc()))
        ).scalars().all()
        return (
            [
                llm_registry.ProviderRow(
                    provider_key=row.provider_key,
                    provider_type=row.provider_type,
                    base_url=row.base_url,
                    api_key_cipher=row.api_key_cipher,
                    model_name=row.model_name,
                    display_name=row.display_name,
                    extra_body=dict(row.extra_body or {}),
                    fixed_temperature=row.fixed_temperature,
                    is_active=row.is_active,
                    input_price_micro=row.input_price_micro,
                    output_price_micro=row.output_price_micro,
                    model_type=row.model_type,
                    model_task=row.model_task,
                    specialized_protocol=row.specialized_protocol,
                    embedding_modality=row.embedding_modality,
                    embedding_protocol=row.embedding_protocol,
                    embedding_dim=row.embedding_dim,
                    context_window_tokens=row.context_window_tokens,
                    max_output_tokens=row.max_output_tokens,
                    reasoning_supported=row.reasoning_supported,
                    reasoning_default=row.reasoning_default,
                    reasoning_param_style=row.reasoning_param_style,
                    vision_supported=row.vision_supported,
                )
                for row in providers
            ],
            [
                llm_registry.BindingRow(
                    call_point=row.call_point,
                    scenario_id=row.scenario_id,
                    provider_key=row.provider_key,
                    model_name=row.model_name,
                    temperature=row.temperature,
                    extra_body=dict(row.extra_body or {}),
                    reasoning_level=row.reasoning_level,
                    is_active=row.is_active,
                )
                for row in bindings
            ],
        )

    async def _latest_binding_model(self, provider_key: str) -> str:
        row = (
            await self.session.execute(
                select(LlmBinding)
                .where(LlmBinding.provider_key == provider_key, LlmBinding.is_active.is_(True))
                .order_by(LlmBinding.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return row.model_name if row else ""

    async def _validate_binding(self, data: dict[str, Any]) -> dict[str, Any]:
        call_point = str(data.get("call_point") or "").strip()
        scenario_id = str(data.get("scenario_id") or "").strip()
        provider_key = str(data.get("provider_key") or "").strip()
        model_name = str(data.get("model_name") or "").strip()
        if call_point == llm_registry.CALL_POINT_EMBEDDING_DEFAULT:
            if scenario_id:
                raise ServiceError("default embedding binding must be global", 400)
            provider = await self.get_provider_by_key(provider_key) if provider_key else None
            if provider is None:
                raise ServiceError("model not found", 404)
            if provider.model_type != llm_registry.MODEL_TYPE_EMBEDDING:
                raise ServiceError("默认向量模型必须选择向量模型（embedding）", 409)
            if (
                llm_registry.normalize_embedding_modality(
                    provider.model_type, provider.embedding_modality
                )
                == llm_registry.EMBEDDING_MODALITY_IMAGE
            ):
                raise ServiceError(
                    "默认向量模型不能使用图片向量模型；请选择文字或多模态向量模型",
                    409,
                )
            return {
                "call_point": call_point,
                "scenario_id": "",
                "provider_key": provider_key,
                "model_name": provider.model_name,
                "temperature": None,
                "extra_body": None,
                "reasoning_level": "",
                "is_active": bool(data.get("is_active", True)),
            }
        if llm_registry.is_plugin_call_point(call_point):
            plugin_id = llm_registry.plugin_id_from_call_point(call_point)
            definition = MCP_TOOLS.get_definition(plugin_id)
            if definition is None or not definition.plugin_type:
                raise ServiceError("plugin call_point must reference a pipeline plugin", 400)
        elif call_point not in llm_registry.STAGE_CALL_POINTS:
            raise ServiceError("unknown call_point", 400)
        if scenario_id:
            if await self.session.get(AgentScenario, scenario_id) is None:
                raise ServiceError("scenario not found", 404)
            if len(scenario_id) > 36:
                raise ServiceError("scenario_id is invalid", 400)
        provider = await self.get_provider_by_key(provider_key) if provider_key else None
        if provider is None:
            raise ServiceError("model not found", 404)
        if provider.model_type != llm_registry.MODEL_TYPE_TASK:
            raise ServiceError("只能绑定文本模型；向量/专用模型不能用于管道、场景或系统默认", 409)
        model_name = provider.model_name or model_name
        if not model_name or len(model_name) > 128:
            raise ServiceError("model_name is required (<=128 chars)", 400)
        temperature = data.get("temperature")
        if temperature is not None:
            try:
                temperature = float(temperature)
            except (TypeError, ValueError) as exc:
                raise ServiceError("temperature must be a number", 400) from exc
            if not 0 <= temperature <= 2:
                raise ServiceError("temperature must be between 0 and 2", 400)
        extra_body = data.get("extra_body")
        if extra_body is not None and not isinstance(extra_body, dict):
            raise ServiceError("extra_body must be an object", 400)
        raw_reasoning = str(data.get("reasoning_level") or "").strip()
        reasoning_level = reasoning.normalize_level(raw_reasoning)
        if raw_reasoning and not reasoning_level:
            raise ServiceError(
                f"reasoning_level must be one of {reasoning.REASONING_LEVELS}", 400
            )
        style = reasoning.style_for(
            model_prices.vendor_for_base_url(provider.base_url),
            provider.reasoning_param_style,
            provider.model_name,
        )
        allowed = (
            reasoning.allowed_levels(style) if provider.reasoning_supported else ()
        )
        if reasoning_level and reasoning_level not in allowed:
            if not provider.reasoning_supported:
                raise ServiceError(
                    "目标模型未开启思考控制，不能设置思考强度", 400
                )
            raise ServiceError(f"该模型只支持思考强度 {'/'.join(allowed)}", 400)
        return {
            "call_point": call_point,
            "scenario_id": scenario_id,
            "provider_key": provider_key,
            "model_name": model_name,
            "temperature": temperature,
            "extra_body": extra_body,
            "reasoning_level": reasoning_level,
            "is_active": bool(data.get("is_active", True)),
        }

    async def _commit_and_refresh(self) -> None:
        await self.session.commit()
        try:
            await llm_registry.refresh()
        except Exception:  # noqa: BLE001 - write already committed; TTL loop retries
            pass
