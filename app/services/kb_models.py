"""Resolve KB-scoped model references (rerank / summary LLM)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import llm_registry
from app.core.errors import ServiceError
from app.core.secret_codec import SecretCodecError, decrypt_secret
from app.models.knowledge import KnowledgeBase
from app.models.llm import LlmProvider


@dataclass(frozen=True)
class KbModel:
    provider_key: str
    model_type: str
    base_url: str
    api_key: str
    model_name: str
    provider_type: str = "openai_compatible"
    model_task: str = ""
    specialized_protocol: str = ""
    embedding_modality: str = ""
    embedding_protocol: str = ""
    embedding_dim: int = 0
    fixed_temperature: float | None = None
    input_price_micro: int = 0
    output_price_micro: int = 0


async def resolve_kb_model(
    session: AsyncSession,
    provider_key: str,
    expected_type: str,
    *,
    expected_task: str = "",
    label: str,
) -> KbModel:
    key = (provider_key or "").strip()
    if not key:
        raise ServiceError(f"知识库未配置{label}", 409)
    provider = (
        await session.execute(select(LlmProvider).where(LlmProvider.provider_key == key))
    ).scalar_one_or_none()
    if provider is None:
        raise ServiceError(f"知识库配置的{label}不存在，请重新选择", 409)
    if not provider.is_active:
        raise ServiceError(f"知识库配置的{label}已停用，请恢复该模型或重新选择", 409)
    if provider.model_type != expected_type or (
        expected_task and provider.model_task != expected_task
    ):
        raise ServiceError(f"知识库配置的{label}类型不正确，请重新选择", 409)
    if not provider.model_name:
        raise ServiceError(f"知识库配置的{label}缺少模型 ID", 409)
    try:
        api_key = decrypt_secret(provider.api_key_cipher)
    except SecretCodecError as exc:
        raise ServiceError(f"知识库配置的{label}密钥无法解密", 409) from exc
    return KbModel(
        provider_key=provider.provider_key,
        model_type=provider.model_type,
        model_task=provider.model_task,
        specialized_protocol=provider.specialized_protocol,
        embedding_modality=llm_registry.normalize_embedding_modality(
            provider.model_type, provider.embedding_modality
        ),
        embedding_protocol=llm_registry.normalize_embedding_protocol(
            provider.model_type, provider.embedding_protocol
        ),
        embedding_dim=provider.embedding_dim,
        base_url=provider.base_url,
        api_key=api_key,
        model_name=provider.model_name,
        provider_type=provider.provider_type,
        fixed_temperature=provider.fixed_temperature,
        input_price_micro=provider.input_price_micro,
        output_price_micro=provider.output_price_micro,
    )


SLOT_PRIMARY = "default"
SLOT_SECONDARY = "secondary"


@dataclass(frozen=True)
class KbEmbeddingSlot:
    slot: str
    provider_key: str
    model_name: str
    base_url: str
    api_key: str
    modality: str
    protocol: str
    dim: int

    @property
    def can_encode_text(self) -> bool:
        # Image embedding models are CLIP-like and must expose a text tower;
        # this is enforced by the dual probe at configuration time.
        return True

    @property
    def can_encode_image(self) -> bool:
        return self.modality in {
            llm_registry.EMBEDDING_MODALITY_IMAGE,
            llm_registry.EMBEDDING_MODALITY_MULTIMODAL,
        }


@dataclass(frozen=True)
class KbEmbeddingPlan:
    primary: KbEmbeddingSlot
    secondary: KbEmbeddingSlot | None = None

    @property
    def slots(self) -> list[KbEmbeddingSlot]:
        return [self.primary] if self.secondary is None else [self.primary, self.secondary]

    @property
    def multimodal(self) -> bool:
        return self.primary.modality == llm_registry.EMBEDDING_MODALITY_MULTIMODAL

    @property
    def can_index_text(self) -> bool:
        return self.primary.modality != llm_registry.EMBEDDING_MODALITY_IMAGE or self.secondary is not None

    @property
    def can_index_images(self) -> bool:
        return any(slot.can_encode_image for slot in self.slots)

    def text_slot(self) -> KbEmbeddingSlot | None:
        for slot in self.slots:
            if slot.modality in {
                llm_registry.EMBEDDING_MODALITY_TEXT,
                llm_registry.EMBEDDING_MODALITY_MULTIMODAL,
            }:
                return slot
        return self.secondary

    def image_slot(self) -> KbEmbeddingSlot | None:
        for slot in self.slots:
            if slot.can_encode_image:
                return slot
        return None


def _slot_from_model(slot: str, model: KbModel) -> KbEmbeddingSlot:
    modality = model.embedding_modality or llm_registry.EMBEDDING_MODALITY_TEXT
    return KbEmbeddingSlot(
        slot=slot,
        provider_key=model.provider_key,
        model_name=model.model_name,
        base_url=model.base_url,
        api_key=model.api_key,
        modality=modality,
        protocol=model.embedding_protocol or llm_registry.EMBEDDING_PROTOCOL_OPENAI,
        dim=model.embedding_dim,
    )


async def resolve_kb_embeddings(
    session: AsyncSession, kb: KnowledgeBase
) -> KbEmbeddingPlan:
    """Resolve the KB primary/secondary embedding slots.

    An empty primary slot keeps legacy behaviour: fall back to the global
    ``embedding_default`` and treat it as a text model.
    """
    # Empty modality marks a legacy KB (or a KB that never chose an explicit
    # slot): it follows the global default text model. Explicit slots always
    # carry a modality, so they keep their own provider.
    if not kb.embedding_provider_key or not kb.embedding_modality:
        resolved = llm_registry.resolve_embedding_default()
        if resolved is None:
            raise ServiceError(
                "尚未配置默认向量模型，请先到「模型配置」新增向量模型并设为默认向量模型", 400
            )
        primary = KbEmbeddingSlot(
            slot=SLOT_PRIMARY,
            provider_key=resolved.provider_key,
            model_name=resolved.model_name,
            base_url=resolved.base_url,
            api_key=resolved.api_key,
            modality=resolved.embedding_modality or llm_registry.EMBEDDING_MODALITY_TEXT,
            protocol=resolved.embedding_protocol or llm_registry.EMBEDDING_PROTOCOL_OPENAI,
            dim=resolved.embedding_dim,
        )
        return KbEmbeddingPlan(primary=primary)

    primary_model = await resolve_kb_model(
        session,
        kb.embedding_provider_key,
        llm_registry.MODEL_TYPE_EMBEDDING,
        label="主向量模型",
    )
    primary = _slot_from_model(SLOT_PRIMARY, primary_model)
    if not kb.secondary_embedding_provider_key:
        return KbEmbeddingPlan(primary=primary)

    if primary.modality == llm_registry.EMBEDDING_MODALITY_MULTIMODAL:
        raise ServiceError("多模态向量模型不需要配置副向量模型", 409)
    secondary_model = await resolve_kb_model(
        session,
        kb.secondary_embedding_provider_key,
        llm_registry.MODEL_TYPE_EMBEDDING,
        label="副向量模型",
    )
    secondary = _slot_from_model(SLOT_SECONDARY, secondary_model)
    if {primary.modality, secondary.modality} != {
        llm_registry.EMBEDDING_MODALITY_TEXT,
        llm_registry.EMBEDDING_MODALITY_IMAGE,
    }:
        raise ServiceError("主副向量模型必须一个是文本模型、一个是图片模型", 409)
    if primary.provider_key == secondary.provider_key:
        raise ServiceError("主副向量模型不能是同一个模型", 409)
    return KbEmbeddingPlan(primary=primary, secondary=secondary)