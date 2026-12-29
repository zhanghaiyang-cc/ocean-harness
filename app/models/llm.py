from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class LlmProvider(Base, TimestampMixin):
    """A bound model: endpoint + model id + encrypted API key.

    One row is one selectable model. ``provider_key`` is the stable model key
    referenced by route bindings; ``model_name`` is the vendor-side model id.
    """

    __tablename__ = "oh_llm_provider"
    __table_args__ = {"comment": "已绑定模型：端点、模型标识与加密 API Key"}

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="主键 ID")
    provider_key: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, comment="模型键（路由绑定引用，唯一）"
    )
    display_name: Mapped[str] = mapped_column(
        String(80), default="", nullable=False, comment="展示名称"
    )
    provider_type: Mapped[str] = mapped_column(
        String(32),
        default="openai_compatible",
        nullable=False,
        comment="接入协议类型：openai_compatible / anthropic_compatible",
    )
    base_url: Mapped[str] = mapped_column(String(512), nullable=False, comment="接口地址")
    model_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False, comment="厂商侧模型 ID"
    )
    api_key_cipher: Mapped[str] = mapped_column(Text, nullable=False, comment="加密后的 API Key")
    api_key_hint: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, comment="API Key 掩码提示"
    )
    extra_body: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="附加请求体（JSON）"
    )
    fixed_temperature: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="固定采样温度，空=跟随调用方"
    )
    verified: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否通过连通性校验"
    )
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近校验时间"
    )
    last_latency_ms: Mapped[int] = mapped_column(
        default=0, nullable=False, comment="最近调用延迟（毫秒）"
    )
    last_error: Mapped[str] = mapped_column(
        String(500), default="", nullable=False, comment="最近错误信息"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    relay_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否允许通过 /v1 模型转发"
    )
    remark: Mapped[str] = mapped_column(
        String(255), default="", nullable=False, comment="备注"
    )
    model_type: Mapped[str] = mapped_column(
        String(16),
        default="task",
        nullable=False,
        comment="模型类型：task=文字 / embedding=向量 / specialized=专用",
    )
    model_task: Mapped[str] = mapped_column(
        String(32),
        default="",
        nullable=False,
        comment="专用任务：rerank/tool_select/decision/tts/stt/text_to_image/text_to_video",
    )
    specialized_protocol: Mapped[str] = mapped_column(
        String(32),
        default="",
        nullable=False,
        comment="专用任务协议：rerank=generic/dashscope / text_to_image=openai/dashscope",
    )
    embedding_modality: Mapped[str] = mapped_column(
        String(16),
        default="",
        nullable=False,
        comment="向量模态：空=text / text / image / multimodal",
    )
    embedding_protocol: Mapped[str] = mapped_column(
        String(16),
        default="",
        nullable=False,
        comment="向量协议：空=openai / openai / dashscope",
    )
    embedding_dim: Mapped[int] = mapped_column(
        default=0, nullable=False, comment="向量维度（仅 embedding 类型）"
    )
    context_window_tokens: Mapped[int] = mapped_column(
        default=0, nullable=False, comment="上下文窗口（token），0=未知"
    )
    max_output_tokens: Mapped[int] = mapped_column(
        default=0, nullable=False, comment="单次最大输出（token），0=跟随厂商默认"
    )
    reasoning_supported: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否允许调节思考强度"
    )
    reasoning_default: Mapped[str] = mapped_column(
        String(16),
        default="",
        nullable=False,
        comment="默认思考强度：空=不可调节 / off / low / medium / high",
    )
    reasoning_param_style: Mapped[str] = mapped_column(
        String(24),
        default="",
        nullable=False,
        comment="思考参数形态覆盖，空=按厂商自动推断",
    )
    # Prices are CNY micro-yuan per 1M tokens (2.00 CNY => 2_000_000).
    input_price_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="输入单价（微元/百万 token）"
    )
    output_price_micro: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False, comment="输出单价（微元/百万 token）"
    )
    vision_supported: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        comment="是否支持 OpenAI 兼容 image_url 多模态输入",
    )


class LlmBinding(Base, TimestampMixin):
    """Route a call point (and optional scenario / plugin) to a provider model.

    ``scenario_id`` empty means global. Plugin-specific routes use a call point
    of ``plugin:<tool_id>``.
    """

    __tablename__ = "oh_llm_binding"
    __table_args__ = (
        UniqueConstraint("call_point", "scenario_id", name="uq_llm_binding_call_scenario"),
        Index("ix_llm_binding_scenario", "scenario_id"),
        {"comment": "调用点到模型的路由绑定（可按场景/插件细化）"},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="主键 ID")
    call_point: Mapped[str] = mapped_column(String(80), nullable=False, comment="调用点标识")
    scenario_id: Mapped[str] = mapped_column(
        String(36), default="", nullable=False, comment="场景 ID，空表示全局"
    )
    provider_key: Mapped[str] = mapped_column(
        String(64), nullable=False, index=True, comment="目标模型键"
    )
    model_name: Mapped[str] = mapped_column(String(128), nullable=False, comment="模型 ID")
    temperature: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="采样温度，空表示使用默认"
    )
    extra_body: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True, comment="附加请求体（JSON）"
    )
    reasoning_level: Mapped[str] = mapped_column(
        String(16),
        default="",
        nullable=False,
        comment="思考强度覆盖：空=继承模型默认 / off / low / medium / high",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )