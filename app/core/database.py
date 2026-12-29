import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from uuid import uuid4

from loguru import logger
from sqlalchemy import inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings


class _PoolCancelFilter(logging.Filter):
    """SQLAlchemy 在请求被客户端取消时关闭连接会打 CancelledError 堆栈，属正常噪声。"""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, asyncio.CancelledError)


logging.getLogger("sqlalchemy.pool.impl.AsyncAdaptedQueuePool").addFilter(_PoolCancelFilter())

engine = create_async_engine(
    settings.database_url,
    echo=settings.database_echo,
    pool_pre_ping=True,
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

DB_CONNECT_RETRIES = 10
DB_CONNECT_RETRY_DELAY_SECONDS = 2.0


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


async def init_models() -> None:
    import app.models  # noqa: F401 - ensure every model is registered
    from app.models.base import Base

    last_error: OperationalError | None = None
    for attempt in range(1, DB_CONNECT_RETRIES + 1):
        try:
            async with engine.begin() as conn:
                # Must run before create_all: otherwise the ORM creates empty
                # oh_session* tables next to the legacy oh_conversation ones.
                await conn.run_sync(_migrate_conversation_to_session)
                await conn.run_sync(_migrate_client_release_app_column)
                await conn.run_sync(_migrate_client_release_hot_columns)
                await conn.run_sync(_drop_legacy_knowledge_tables)
                await conn.run_sync(Base.metadata.create_all)
                await conn.run_sync(_migrate_collab_artifact_path_hash)
                await conn.run_sync(_migrate_llm_provider_columns)
                await conn.run_sync(_migrate_llm_binding_columns)
                await conn.run_sync(_backfill_reasoning_control)
                await conn.run_sync(_migrate_agent_scenario_columns)
                await conn.run_sync(_migrate_scenario_tool_columns)
                await conn.run_sync(_migrate_scenario_tool_app_columns)
                await conn.run_sync(_migrate_skill_package_columns)
                await conn.run_sync(_migrate_api_key_skill_columns)
                await conn.run_sync(_migrate_api_key_a2a_columns)
                await conn.run_sync(_migrate_knowledge_columns)
                await conn.run_sync(_migrate_session_user_column)
                await conn.run_sync(_migrate_session_api_key_column)
                await conn.run_sync(_migrate_pipeline_run_trace_column)
                await conn.run_sync(_migrate_pipeline_run_columns)
                await conn.run_sync(_migrate_pipeline_run_terminal)
                await conn.run_sync(_migrate_mcp_server_tool_columns)
                await conn.run_sync(_migrate_mcp_server_columns)
                await conn.run_sync(_migrate_usage_event_deepseek_columns)
                await conn.run_sync(_migrate_usage_api_key_columns)
                await conn.run_sync(_migrate_usage_end_user_columns)
                await conn.run_sync(_migrate_api_key_quota_column)
                await conn.run_sync(_migrate_api_key_reasoning_column)
                await conn.run_sync(_migrate_llm_provider_relay_column)
                await conn.run_sync(_migrate_api_key_workstation_column)
                await conn.run_sync(_migrate_api_key_relay_columns)
                await conn.run_sync(_migrate_end_user_columns)
                await conn.run_sync(_migrate_end_user_workstation_columns)
                await conn.run_sync(_migrate_end_user_account_scope_columns)
                await conn.run_sync(_migrate_account_cancellation_columns)
                await conn.run_sync(_migrate_message_attachments)
                await conn.run_sync(_migrate_llm_provider_vision)
                await conn.run_sync(_backfill_end_user_agent)
                await conn.run_sync(_migrate_session_state_column)
                await conn.run_sync(_migrate_session_pinned_column)
                await conn.run_sync(_migrate_session_enterprise_column)
                await conn.run_sync(_migrate_user_memory_seen_count)
                await conn.run_sync(_migrate_trace_score_entry_summary)
                await conn.run_sync(_migrate_vault_source_kind)
                await conn.run_sync(_migrate_token_budget_metric)
                await conn.run_sync(_migrate_client_release_app_index)
                await conn.run_sync(_migrate_terminal_app_platforms_column)
                await conn.run_sync(_seed_legacy_terminal_app)
                await conn.run_sync(_backfill_skill_display_names)
                await conn.run_sync(_migrate_message_outbox_columns)
                await conn.run_sync(_migrate_device_auth_columns)
                await conn.run_sync(_revoke_legacy_account_tokens)
            return
        except OperationalError as exc:
            # MySQL container may still be starting when the app boots.
            last_error = exc
            logger.warning(
                "database not ready (attempt {}/{}): {}",
                attempt,
                DB_CONNECT_RETRIES,
                str(exc)[:200],
            )
            if attempt < DB_CONNECT_RETRIES:
                await asyncio.sleep(DB_CONNECT_RETRY_DELAY_SECONDS)
    raise RuntimeError(
        "database is not reachable; start MySQL with `docker compose up -d --wait mysql` "
        "and verify OH_DATABASE_URL"
    ) from last_error


async def dispose_engine() -> None:
    await engine.dispose()


def _migrate_conversation_to_session(sync_conn) -> None:
    """Rename legacy conversation tables/columns to the session naming."""
    tables = set(inspect(sync_conn).get_table_names())
    if "oh_conversation" in tables:
        if "oh_session" in tables:
            logger.warning("both oh_conversation and oh_session exist; skip table rename")
        else:
            sync_conn.execute(text("ALTER TABLE oh_conversation RENAME TO oh_session"))
            _rename_index(sync_conn, "oh_session", "ix_conversation_scope", "ix_session_scope")
            logger.info("renamed table oh_conversation -> oh_session")

    renames = (
        ("oh_message", "ix_message_conversation", "ix_message_session"),
        ("oh_pipeline_run", "ix_pipeline_run_conversation", "ix_pipeline_run_session"),
        ("oh_llm_usage_event", "ix_usage_event_conversation_time", "ix_usage_event_session_time"),
        ("oh_agent_request_usage", "ix_request_usage_conversation", "ix_request_usage_session"),
    )
    for table, old_index, new_index in renames:
        if table not in tables:
            continue
        columns = {column["name"] for column in inspect(sync_conn).get_columns(table)}
        if "conversation_id" not in columns or "session_id" in columns:
            continue
        sync_conn.execute(text(f"ALTER TABLE {table} RENAME COLUMN conversation_id TO session_id"))
        _rename_index(sync_conn, table, old_index, new_index)
        logger.info("renamed {}.conversation_id -> session_id", table)


def _drop_legacy_knowledge_tables(sync_conn) -> None:
    """Legacy LIKE-based knowledge tables are replaced by oh_knowledge_base/oh_kb_file."""
    tables = set(inspect(sync_conn).get_table_names())
    for table in ("oh_knowledge_document", "oh_qa_entry"):
        if table in tables:
            sync_conn.execute(text(f"DROP TABLE {table}"))
            logger.info("dropped legacy knowledge table {}", table)
    if "oh_scenario_tool" in tables:
        sync_conn.execute(
            text(
                "DELETE FROM oh_scenario_tool "
                "WHERE tool_id IN ('knowledge_search', 'qa_search', 'current_time')"
            )
        )
    if "oh_mcp_tool_tag" in tables:
        sync_conn.execute(text("DELETE FROM oh_mcp_tool_tag WHERE tool_id = 'current_time'"))


def _rename_index(sync_conn, table: str, old: str, new: str) -> None:
    # SQLite has no RENAME INDEX; its test databases are rebuilt from metadata anyway.
    if sync_conn.dialect.name != "mysql":
        return
    names = {index["name"] for index in inspect(sync_conn).get_indexes(table)}
    if old in names and new not in names:
        sync_conn.execute(text(f"ALTER TABLE {table} RENAME INDEX {old} TO {new}"))


def _migrate_llm_provider_columns(sync_conn) -> None:
    """Bring pre-existing MySQL tables up to the bound-model schema."""
    inspector = inspect(sync_conn)
    if "oh_llm_provider" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_llm_provider")}
    additions = {
        "display_name": "VARCHAR(80) NOT NULL DEFAULT ''",
        "model_name": "VARCHAR(128) NOT NULL DEFAULT ''",
        "verified": "INTEGER NOT NULL DEFAULT 0",
        "last_verified_at": "DATETIME NULL",
        "last_latency_ms": "INTEGER NOT NULL DEFAULT 0",
        "last_error": "VARCHAR(500) NOT NULL DEFAULT ''",
        "input_price_micro": "BIGINT NOT NULL DEFAULT 0",
        "output_price_micro": "BIGINT NOT NULL DEFAULT 0",
        "model_type": "VARCHAR(16) NOT NULL DEFAULT 'task'",
        "model_task": "VARCHAR(32) NOT NULL DEFAULT ''",
        "specialized_protocol": "VARCHAR(32) NOT NULL DEFAULT ''",
        "embedding_modality": "VARCHAR(16) NOT NULL DEFAULT ''",
        "embedding_protocol": "VARCHAR(16) NOT NULL DEFAULT ''",
        "embedding_dim": "INTEGER NOT NULL DEFAULT 0",
        "context_window_tokens": "INTEGER NOT NULL DEFAULT 0",
        "max_output_tokens": "INTEGER NOT NULL DEFAULT 0",
        "reasoning_supported": "INTEGER NOT NULL DEFAULT 0",
        "reasoning_default": "VARCHAR(16) NOT NULL DEFAULT ''",
        "reasoning_param_style": "VARCHAR(24) NOT NULL DEFAULT ''",
        "fixed_temperature": "FLOAT NULL",
    }
    for column, ddl in additions.items():
        if column not in existing:
            sync_conn.execute(text(f"ALTER TABLE oh_llm_provider ADD COLUMN {column} {ddl}"))
    # Legacy rerank/decision types become specialized models with an explicit task.
    for legacy_type, task in (("rerank", "rerank"), ("decision", "decision")):
        sync_conn.execute(
            text(
                "UPDATE oh_llm_provider SET model_type = 'specialized', model_task = :task "
                "WHERE model_type = :legacy_type"
            ),
            {"task": task, "legacy_type": legacy_type},
        )
    sync_conn.execute(
        text(
            "UPDATE oh_llm_provider SET specialized_protocol = 'generic' "
            "WHERE model_type = 'specialized' AND model_task = 'rerank' "
            "AND (specialized_protocol IS NULL OR specialized_protocol = '')"
        )
    )


def _migrate_llm_binding_columns(sync_conn) -> None:
    """Add per-route reasoning overrides to pre-existing binding tables."""
    inspector = inspect(sync_conn)
    if "oh_llm_binding" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_llm_binding")}
    additions = {
        "reasoning_level": "VARCHAR(16) NOT NULL DEFAULT ''",
    }
    for column, ddl in additions.items():
        if column not in existing:
            sync_conn.execute(text(f"ALTER TABLE oh_llm_binding ADD COLUMN {column} {ddl}"))


def _backfill_reasoning_control(sync_conn) -> None:
    """Concrete model defaults; drop route overrides the model can no longer apply."""
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())
    if "oh_llm_provider" not in tables:
        return
    sync_conn.execute(
        text(
            "UPDATE oh_llm_provider SET reasoning_default = 'medium' "
            "WHERE model_type = 'task' AND reasoning_supported = 1 "
            "AND (reasoning_default IS NULL OR reasoning_default = '')"
        )
    )
    if "oh_llm_binding" not in tables:
        return
    sync_conn.execute(
        text(
            "UPDATE oh_llm_binding SET reasoning_level = '' "
            "WHERE reasoning_level IS NOT NULL AND reasoning_level <> '' "
            "AND provider_key IN ("
            "SELECT provider_key FROM oh_llm_provider "
            "WHERE reasoning_supported = 0 OR model_type <> 'task'"
            ")"
        )
    )


def _migrate_agent_scenario_columns(sync_conn) -> None:
    """Retire columns removed from ``oh_agent_scenario`` on pre-existing tables.

    These columns are ``NOT NULL`` without a server default, so leaving them in
    place would break inserts once the ORM stops writing them. Indexes go first:
    a composite index is truncated in place by ``DROP COLUMN``, which would leave
    ``uq_scenario_agent_slug`` as a unique index on ``agent_id`` and block a
    second scenario per agent.
    """
    inspector = inspect(sync_conn)
    if "oh_agent_scenario" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_agent_scenario")}
    removals = (
        ("match_keywords", ""),
        ("slug", "uq_scenario_agent_slug"),
    )
    for column, index in removals:
        if column not in existing:
            continue
        if index:
            _drop_index_if_exists(sync_conn, "oh_agent_scenario", index)
        sync_conn.execute(text(f"ALTER TABLE oh_agent_scenario DROP COLUMN {column}"))
    if "priority" in existing:
        # The agent_id foreign key currently rides on this composite index, so it
        # needs a dedicated replacement before the old index can go.
        if "ix_scenario_agent" not in _index_names(sync_conn, "oh_agent_scenario"):
            sync_conn.execute(text("ALTER TABLE oh_agent_scenario ADD INDEX ix_scenario_agent (agent_id)"))
        _drop_index_if_exists(sync_conn, "oh_agent_scenario", "ix_scenario_agent_priority")
        sync_conn.execute(text("ALTER TABLE oh_agent_scenario DROP COLUMN priority"))


def _migrate_scenario_tool_columns(sync_conn) -> None:
    """Retire the per-binding config column removed from the binding model."""
    inspector = inspect(sync_conn)
    if "oh_scenario_tool" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_scenario_tool")}
    if "config" in existing:
        sync_conn.execute(text("ALTER TABLE oh_scenario_tool DROP COLUMN config"))


def _migrate_scenario_tool_app_columns(sync_conn) -> None:
    """Add app ownership markers to scenario tool bindings."""
    inspector = inspect(sync_conn)
    if "oh_scenario_tool" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_scenario_tool")}
    if "app_id" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_scenario_tool "
                "ADD COLUMN app_id VARCHAR(36) NOT NULL DEFAULT ''"
            )
        )
        logger.info("added oh_scenario_tool.app_id")
    if "claimed_from_manual" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_scenario_tool "
                "ADD COLUMN claimed_from_manual BOOL NOT NULL DEFAULT 0"
            )
        )
        logger.info("added oh_scenario_tool.claimed_from_manual")
        logger.info("dropped oh_scenario_tool.config")


def _migrate_knowledge_columns(sync_conn) -> None:
    """Add ingestion progress and per-base retrieval columns to pre-existing tables."""
    inspector = inspect(sync_conn)
    additions = {
        "oh_knowledge_base": {
            "top_k": "INTEGER NOT NULL DEFAULT 5",
            "semantic_ratio": "FLOAT NOT NULL DEFAULT 0.7",
            "reindex_status": "VARCHAR(16) NOT NULL DEFAULT ''",
            "reindex_error": "VARCHAR(500) NOT NULL DEFAULT ''",
            "rerank_provider_key": "VARCHAR(64) NOT NULL DEFAULT ''",
            "rerank_model_name": "VARCHAR(128) NOT NULL DEFAULT ''",
            "llm_provider_key": "VARCHAR(64) NOT NULL DEFAULT ''",
            "llm_model_name": "VARCHAR(128) NOT NULL DEFAULT ''",
            "chunk_llm_provider_key": "VARCHAR(64) NOT NULL DEFAULT ''",
            "chunk_llm_model_name": "VARCHAR(128) NOT NULL DEFAULT ''",
            "embedding_modality": "VARCHAR(16) NOT NULL DEFAULT ''",
            "secondary_embedding_provider_key": "VARCHAR(64) NOT NULL DEFAULT ''",
            "secondary_embedding_model_name": "VARCHAR(128) NOT NULL DEFAULT ''",
            "secondary_embedding_modality": "VARCHAR(16) NOT NULL DEFAULT ''",
            "secondary_embedding_dim": "INTEGER NOT NULL DEFAULT 0",
            "mcp_exposed": "BOOLEAN NOT NULL DEFAULT 0",
        },
        # Rows already present were indexed before progress existed, so they backfill as ready.
        "oh_kb_file": {
            "status": "VARCHAR(16) NOT NULL DEFAULT 'ready'",
            "stage": "VARCHAR(16) NOT NULL DEFAULT 'queued'",
            "total_chunks": "INTEGER NOT NULL DEFAULT 0",
            "done_chunks": "INTEGER NOT NULL DEFAULT 0",
            "error_message": "VARCHAR(500) NOT NULL DEFAULT ''",
            "smart_chunk": "TINYINT(1) NOT NULL DEFAULT 0",
            "chunk_plan": "JSON NULL",
            "plan_error": "VARCHAR(500) NOT NULL DEFAULT ''",
            "parse_stats": "JSON NULL",
            "modality_decision": "JSON NULL",
            "ingest_manifest_path": "VARCHAR(255) NOT NULL DEFAULT ''",
        },
    }
    added_columns: set[str] = set()
    for table, columns in additions.items():
        if table not in inspector.get_table_names():
            continue
        existing = {column["name"] for column in inspector.get_columns(table)}
        for column, ddl in columns.items():
            if column not in existing:
                sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
                added_columns.add(f"{table}.{column}")
    if "oh_knowledge_base.chunk_llm_provider_key" in added_columns:
        # 拆分前 LLM 配置同时承担回答与拆分，首次拆分时沿用原模型避免影响存量知识库。
        sync_conn.execute(
            text(
                "UPDATE oh_knowledge_base "
                "SET chunk_llm_provider_key = llm_provider_key, "
                "chunk_llm_model_name = llm_model_name"
            )
        )
    # awaiting_confirmation exceeds the original VARCHAR(16); widen on MySQL.
    if (
        sync_conn.dialect.name == "mysql"
        and "oh_kb_file" in inspector.get_table_names()
    ):
        status_column = next(
            (
                column
                for column in inspector.get_columns("oh_kb_file")
                if column["name"] == "status"
            ),
            None,
        )
        length = getattr((status_column or {}).get("type"), "length", None)
        if length is not None and int(length) < 32:
            sync_conn.execute(
                text(
                    "ALTER TABLE oh_kb_file MODIFY COLUMN status "
                    "VARCHAR(32) NOT NULL DEFAULT 'ready'"
                )
            )


def _migrate_usage_event_deepseek_columns(sync_conn) -> None:
    """Add DeepSeek vendor/time-band pricing columns to pre-existing usage tables."""
    inspector = inspect(sync_conn)
    if "oh_llm_usage_event" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_llm_usage_event")}
    additions = {
        "vendor": "VARCHAR(16) NOT NULL DEFAULT ''",
        "pricing_band": "VARCHAR(16) NOT NULL DEFAULT ''",
        "cache_hit_price_micro": "BIGINT NOT NULL DEFAULT 0",
    }
    for column, ddl in additions.items():
        if column not in existing:
            sync_conn.execute(text(f"ALTER TABLE oh_llm_usage_event ADD COLUMN {column} {ddl}"))
            logger.info("added oh_llm_usage_event.{}", column)


def _migrate_usage_api_key_columns(sync_conn) -> None:
    """Attribute usage rows to the calling API key on pre-existing tables."""
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())
    targets = {
        "oh_llm_usage_event": "ix_usage_event_api_key_date",
        "oh_agent_request_usage": "ix_request_usage_api_key_date",
    }
    for table, index_name in targets.items():
        if table not in tables:
            continue
        existing = {column["name"] for column in inspector.get_columns(table)}
        if "api_key_id" not in existing:
            sync_conn.execute(
                text(
                    f"ALTER TABLE {table} "
                    "ADD COLUMN api_key_id VARCHAR(36) NOT NULL DEFAULT ''"
                )
            )
            logger.info("added {}.api_key_id", table)
        if index_name in _index_names(sync_conn, table):
            continue
        if sync_conn.dialect.name == "mysql":
            sync_conn.execute(
                text(
                    f"ALTER TABLE {table} ADD INDEX {index_name} "
                    "(api_key_id, stat_date)"
                )
            )
        else:
            sync_conn.execute(
                text(
                    f"CREATE INDEX IF NOT EXISTS {index_name} "
                    f"ON {table} (api_key_id, stat_date)"
                )
            )


def _migrate_usage_end_user_columns(sync_conn) -> None:
    """Attribute usage rows to the stable end-user id on pre-existing tables.

    The external ref can drift (e.g. an API key rotation changes the App-derived
    ref), so reporting groups on ``end_user_id`` instead. Legacy rows are
    backfilled from the session/user mapping; unmatched rows keep an empty id
    and fall back to the external ref at query time.
    """
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())
    targets = {
        "oh_llm_usage_event": "ix_usage_event_end_user_date",
        "oh_agent_request_usage": "ix_request_usage_end_user_date",
    }
    for table, index_name in targets.items():
        if table not in tables:
            continue
        existing = {column["name"] for column in inspector.get_columns(table)}
        if "end_user_id" not in existing:
            sync_conn.execute(
                text(
                    f"ALTER TABLE {table} "
                    "ADD COLUMN end_user_id VARCHAR(36) NOT NULL DEFAULT ''"
                )
            )
            logger.info("added {}.end_user_id", table)
        if index_name not in _index_names(sync_conn, table):
            if sync_conn.dialect.name == "mysql":
                sync_conn.execute(
                    text(
                        f"ALTER TABLE {table} ADD INDEX {index_name} "
                        "(end_user_id, stat_date)"
                    )
                )
            else:
                sync_conn.execute(
                    text(
                        f"CREATE INDEX IF NOT EXISTS {index_name} "
                        f"ON {table} (end_user_id, stat_date)"
                    )
                )
        _backfill_usage_end_user(sync_conn, table)


def _backfill_usage_end_user(sync_conn, table: str) -> None:
    """Resolve legacy usage rows to end-user ids via the session mapping."""
    tables = set(inspect(sync_conn).get_table_names())
    if "oh_session" not in tables:
        return
    sync_conn.execute(
        text(
            f"UPDATE {table} "
            "SET end_user_id = COALESCE(("
            "SELECT s.user_id FROM oh_session s "
            f"WHERE s.id = {table}.session_id"
            "), '') "
            "WHERE (end_user_id IS NULL OR end_user_id = '') "
            "AND session_id <> ''"
        )
    )


def _migrate_api_key_quota_column(sync_conn) -> None:
    """Split the legacy per-key daily limit into agent and relay limits."""
    inspector = inspect(sync_conn)
    if "oh_api_key" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_api_key")}
    if "agent_daily_token_limit" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_api_key "
                "ADD COLUMN agent_daily_token_limit INTEGER NOT NULL DEFAULT 0"
            )
        )
        logger.info("added oh_api_key.agent_daily_token_limit")
    if "relay_daily_token_limit" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_api_key "
                "ADD COLUMN relay_daily_token_limit INTEGER NOT NULL DEFAULT 0"
            )
        )
        logger.info("added oh_api_key.relay_daily_token_limit")
    if "daily_token_limit" in existing:
        # Preserve the old single cap as the agent limit; relay opt-in separately.
        sync_conn.execute(
            text(
                "UPDATE oh_api_key SET agent_daily_token_limit = daily_token_limit "
                "WHERE agent_daily_token_limit = 0 AND daily_token_limit > 0"
            )
        )
        sync_conn.execute(text("ALTER TABLE oh_api_key DROP COLUMN daily_token_limit"))
        logger.info("migrated oh_api_key.daily_token_limit -> agent_daily_token_limit")


def _migrate_api_key_reasoning_column(sync_conn) -> None:
    """Per-key permission for overriding agent reasoning strength."""
    inspector = inspect(sync_conn)
    if "oh_api_key" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_api_key")}
    if "can_control_reasoning" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_api_key "
                "ADD COLUMN can_control_reasoning BOOLEAN NOT NULL DEFAULT 0"
            )
        )
        logger.info("added oh_api_key.can_control_reasoning")


def _migrate_skill_package_columns(sync_conn) -> None:
    """Add skill-package metadata columns to oh_skill."""
    inspector = inspect(sync_conn)
    if "oh_skill" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_skill")}
    additions = {
        "slug": "VARCHAR(64) NULL",
        "version": "VARCHAR(32) NOT NULL DEFAULT ''",
        "oss_key": "VARCHAR(512) NOT NULL DEFAULT ''",
        "sha256": "VARCHAR(64) NOT NULL DEFAULT ''",
        "size_bytes": "INTEGER NOT NULL DEFAULT 0",
        "file_name": "VARCHAR(255) NOT NULL DEFAULT ''",
        "status": "VARCHAR(16) NOT NULL DEFAULT 'ready'",
        "status_error": "VARCHAR(500) NOT NULL DEFAULT ''",
        "display_name": "VARCHAR(128) NULL",
        "pending_update": "JSON NULL",
    }
    for column, ddl in additions.items():
        if column in existing:
            continue
        sync_conn.execute(text(f"ALTER TABLE oh_skill ADD COLUMN {column} {ddl}"))
        logger.info("added oh_skill.{}", column)
    if "uq_skill_display_name" not in _index_names(sync_conn, "oh_skill"):
        try:
            sync_conn.execute(
                text(
                    "CREATE UNIQUE INDEX uq_skill_display_name "
                    "ON oh_skill (display_name)"
                )
            )
            logger.info("added oh_skill.uq_skill_display_name")
        except Exception as exc:  # noqa: BLE001 - duplicate/unsupported is non-fatal
            if (
                "Duplicate key name" not in str(exc)
                and "already exists" not in str(exc)
                and "Duplicate entry" not in str(exc)
            ):
                raise


def _migrate_api_key_skill_columns(sync_conn) -> None:
    """Per-key list of downloadable skill packages."""
    inspector = inspect(sync_conn)
    if "oh_api_key" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_api_key")}
    if "allowed_skill_ids" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_api_key ADD COLUMN allowed_skill_ids JSON NULL")
        )
        logger.info("added oh_api_key.allowed_skill_ids")
    if "allowed_knowledge_base_ids" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_api_key ADD COLUMN allowed_knowledge_base_ids JSON NULL")
        )
        logger.info("added oh_api_key.allowed_knowledge_base_ids")


def _migrate_api_key_a2a_columns(sync_conn) -> None:
    """Per-key whitelist of scenarios callable via A2A."""
    inspector = inspect(sync_conn)
    if "oh_api_key" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_api_key")}
    if "allowed_a2a_scenario_ids" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_api_key ADD COLUMN allowed_a2a_scenario_ids JSON NULL")
        )
        logger.info("added oh_api_key.allowed_a2a_scenario_ids")


def _migrate_api_key_workstation_column(sync_conn) -> None:
    """Per-key switch allowing the desktop workstation to authenticate."""
    inspector = inspect(sync_conn)
    if "oh_api_key" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_api_key")}
    if "allowed_mcp_tool_ids" not in existing:
        sync_conn.execute(text("ALTER TABLE oh_api_key ADD COLUMN allowed_mcp_tool_ids JSON NULL"))
    if "workstation_enabled" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_api_key "
                "ADD COLUMN workstation_enabled BOOLEAN NOT NULL DEFAULT 0"
            )
        )
        logger.info("added oh_api_key.workstation_enabled")


def _migrate_llm_provider_relay_column(sync_conn) -> None:
    """Per-model switch exposing the model on the /v1 relay endpoints."""
    inspector = inspect(sync_conn)
    if "oh_llm_provider" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_llm_provider")}
    if "relay_enabled" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_llm_provider "
                "ADD COLUMN relay_enabled BOOLEAN NOT NULL DEFAULT 0"
            )
        )
        logger.info("added oh_llm_provider.relay_enabled")


def _migrate_api_key_relay_columns(sync_conn) -> None:
    """Per-key whitelist of models reachable through the /v1 relay."""
    inspector = inspect(sync_conn)
    if "oh_api_key" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_api_key")}
    if "allowed_provider_keys" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_api_key "
                "ADD COLUMN allowed_provider_keys JSON NULL"
            )
        )
        logger.info("added oh_api_key.allowed_provider_keys")


def _migrate_session_user_column(sync_conn) -> None:
    """Bind sessions to end users on pre-existing tables."""
    inspector = inspect(sync_conn)
    if "oh_session" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_session")}
    if "user_id" not in existing:
        sync_conn.execute(text("ALTER TABLE oh_session ADD COLUMN user_id VARCHAR(36) NULL"))
    if "ix_session_user" in _index_names(sync_conn, "oh_session"):
        return
    if sync_conn.dialect.name == "mysql":
        sync_conn.execute(
            text("ALTER TABLE oh_session ADD INDEX ix_session_user (user_id, last_message_at)")
        )
    else:
        sync_conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_session_user "
                "ON oh_session (user_id, last_message_at)"
            )
        )


def _migrate_session_api_key_column(sync_conn) -> None:
    """Bind external sessions to the calling API key on pre-existing tables."""
    inspector = inspect(sync_conn)
    if "oh_session" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_session")}
    if "api_key_id" not in existing:
        sync_conn.execute(text("ALTER TABLE oh_session ADD COLUMN api_key_id VARCHAR(36) NULL"))
        logger.info("added oh_session.api_key_id")
    if "ix_session_api_key" in _index_names(sync_conn, "oh_session"):
        return
    if sync_conn.dialect.name == "mysql":
        sync_conn.execute(
            text("ALTER TABLE oh_session ADD INDEX ix_session_api_key (api_key_id, last_message_at)")
        )
    else:
        sync_conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_session_api_key "
                "ON oh_session (api_key_id, last_message_at)"
            )
        )


def _migrate_session_pinned_column(sync_conn) -> None:
    """Pin flag so pinned sessions sort first in user session lists."""
    inspector = inspect(sync_conn)
    if "oh_session" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_session")}
    if "pinned" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_session ADD COLUMN pinned BOOLEAN NOT NULL DEFAULT 0")
        )
        logger.info("added oh_session.pinned")


def _migrate_pipeline_run_trace_column(sync_conn) -> None:
    """Store the Langfuse trace id on pre-existing pipeline run tables."""
    inspector = inspect(sync_conn)
    if "oh_pipeline_run" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_pipeline_run")}
    if "trace_id" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_pipeline_run ADD COLUMN trace_id VARCHAR(64) NOT NULL DEFAULT ''")
        )


def _migrate_pipeline_run_columns(sync_conn) -> None:
    """Promote pipeline runs to addressable chat runs on pre-existing tables."""
    inspector = inspect(sync_conn)
    if "oh_pipeline_run" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_pipeline_run")}
    additions = {
        "public_id": "VARCHAR(32) NULL",
        "user_message_id": "INTEGER NULL",
        "status": "VARCHAR(16) NOT NULL DEFAULT 'done'",
        "error": "VARCHAR(500) NOT NULL DEFAULT ''",
        "request_id": "VARCHAR(64) NOT NULL DEFAULT ''",
        "started_at": "DATETIME NULL",
        "finished_at": "DATETIME NULL",
    }
    for column, ddl in additions.items():
        if column not in existing:
            sync_conn.execute(text(f"ALTER TABLE oh_pipeline_run ADD COLUMN {column} {ddl}"))
    rows = sync_conn.execute(
        text("SELECT id FROM oh_pipeline_run WHERE public_id IS NULL OR public_id = ''")
    ).fetchall()
    for (pk,) in rows:
        sync_conn.execute(
            text("UPDATE oh_pipeline_run SET public_id = :value WHERE id = :pk"),
            {"value": uuid4().hex, "pk": pk},
        )
    if "ix_pipeline_run_public_id" in _index_names(sync_conn, "oh_pipeline_run"):
        return
    if sync_conn.dialect.name == "mysql":
        sync_conn.execute(
            text(
                "ALTER TABLE oh_pipeline_run "
                "ADD UNIQUE INDEX ix_pipeline_run_public_id (public_id)"
            )
        )
    else:
        sync_conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_pipeline_run_public_id "
                "ON oh_pipeline_run (public_id)"
            )
        )


def _migrate_mcp_server_tool_columns(sync_conn) -> None:
    """Keep remote annotations and the per-tool parallel switch on existing rows."""
    inspector = inspect(sync_conn)
    if "oh_mcp_server_tool" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_mcp_server_tool")}
    if "annotations" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_mcp_server_tool ADD COLUMN annotations JSON NULL")
        )
    if "parallel_safe" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_mcp_server_tool "
                "ADD COLUMN parallel_safe BOOLEAN NOT NULL DEFAULT 0"
            )
        )


def _migrate_mcp_server_columns(sync_conn) -> None:
    """Keep operator aliases and the remote transport on existing rows."""
    inspector = inspect(sync_conn)
    if "oh_mcp_server" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_mcp_server")}
    if "display_name" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_mcp_server "
                "ADD COLUMN display_name VARCHAR(80) NOT NULL DEFAULT ''"
            )
        )
        logger.info("added oh_mcp_server.display_name")
    if "transport" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_mcp_server "
                "ADD COLUMN transport VARCHAR(16) NOT NULL DEFAULT 'streamable_http'"
            )
        )
        logger.info("added oh_mcp_server.transport")
    if "auth_type" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_mcp_server "
                "ADD COLUMN auth_type VARCHAR(16) NOT NULL DEFAULT ''"
            )
        )
        logger.info("added oh_mcp_server.auth_type")
    if "oauth_client_id" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_mcp_server "
                "ADD COLUMN oauth_client_id VARCHAR(128) NOT NULL DEFAULT ''"
            )
        )
        logger.info("added oh_mcp_server.oauth_client_id")
    if "oauth_state_hash" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_mcp_server "
                "ADD COLUMN oauth_state_hash VARCHAR(64) NOT NULL DEFAULT ''"
            )
        )
        logger.info("added oh_mcp_server.oauth_state_hash")
    if "oauth_pending_cipher" not in existing:
        # MySQL 的 TEXT 不能带 DEFAULT，代码统一按空串读取。
        sync_conn.execute(
            text("ALTER TABLE oh_mcp_server ADD COLUMN oauth_pending_cipher TEXT NULL")
        )
        logger.info("added oh_mcp_server.oauth_pending_cipher")
    if "oauth_token_cipher" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_mcp_server ADD COLUMN oauth_token_cipher TEXT NULL")
        )
        logger.info("added oh_mcp_server.oauth_token_cipher")


def _migrate_end_user_account_scope_columns(sync_conn) -> None:
    """Per-account overrides for accessible agents/scenarios and relay models."""
    inspector = inspect(sync_conn)
    if "oh_end_user_account" not in inspector.get_table_names():
        return
    existing = {
        column["name"] for column in inspector.get_columns("oh_end_user_account")
    }
    for column in (
        "allowed_agent_ids",
        "allowed_scenario_ids",
        "allowed_provider_keys",
    ):
        if column not in existing:
            sync_conn.execute(
                text(
                    f"ALTER TABLE oh_end_user_account ADD COLUMN {column} JSON NULL"
                )
            )
            logger.info("added oh_end_user_account.{}", column)


def _migrate_account_cancellation_columns(sync_conn) -> None:
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())

    def add_column(table: str, column: str, ddl: str) -> None:
        if table not in tables:
            return
        existing = {item["name"] for item in inspector.get_columns(table)}
        if column not in existing:
            sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))
            logger.info("added {}.{}", table, column)

    add_column("oh_end_user_account", "cancelled_at", "cancelled_at DATETIME NULL")
    add_column("oh_end_user", "deleted_at", "deleted_at DATETIME NULL")
    add_column(
        "oh_end_user_enterprise", "deleted_at", "deleted_at DATETIME NULL"
    )


def _migrate_end_user_columns(sync_conn) -> None:
    """Add business-id mapping columns to pre-existing end-user tables."""
    inspector = inspect(sync_conn)
    if "oh_end_user" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_end_user")}
    if "external_ref" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_end_user ADD COLUMN external_ref VARCHAR(64) NULL")
        )
        logger.info("added oh_end_user.external_ref")
    if "api_key_id" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_end_user ADD COLUMN api_key_id VARCHAR(36) NULL")
        )
        logger.info("added oh_end_user.api_key_id")
    indexes = _index_names(sync_conn, "oh_end_user")
    uniques = {
        item["name"] for item in inspect(sync_conn).get_unique_constraints("oh_end_user")
    }
    # MySQL reports a unique constraint either as an index or a constraint.
    if "uq_end_user_external_ref" not in indexes | uniques:
        suffix = "" if sync_conn.dialect.name != "sqlite" else " IF NOT EXISTS"
        try:
            sync_conn.execute(
                text(
                    f"CREATE UNIQUE INDEX{suffix} uq_end_user_external_ref "
                    "ON oh_end_user (api_key_id, external_ref)"
                )
            )
        except Exception as exc:  # noqa: BLE001 - duplicate index name is harmless
            if "Duplicate key name" not in str(exc) and "already exists" not in str(exc):
                raise
    if "ix_end_user_external_ref" not in indexes:
        suffix = "" if sync_conn.dialect.name != "sqlite" else " IF NOT EXISTS"
        try:
            sync_conn.execute(
                text(
                    f"CREATE INDEX{suffix} ix_end_user_external_ref "
                    "ON oh_end_user (external_ref)"
                )
            )
        except Exception as exc:  # noqa: BLE001 - same idempotency guard
            if "Duplicate key name" not in str(exc) and "already exists" not in str(exc):
                raise


def _migrate_end_user_workstation_columns(sync_conn) -> None:
    """Add workstation-memory columns and widen the extraction ledger key.

    Workstation memory shares the two App-side tables but is isolated by a
    ``scope`` column; the snapshot lives in its own column so App and desktop
    can never overwrite each other. ``create_all`` already builds the new shape
    for SQLite tests, so this only has to reconcile pre-existing MySQL tables.
    """
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())

    if "oh_end_user" in tables:
        existing = {column["name"] for column in inspector.get_columns("oh_end_user")}
        if "workstation_profile" not in existing:
            sync_conn.execute(
                text(
                    "ALTER TABLE oh_end_user "
                    "ADD COLUMN workstation_profile VARCHAR(2048) NOT NULL DEFAULT ''"
                )
            )
            logger.info("added oh_end_user.workstation_profile")

    if "oh_end_user_memory" in tables:
        existing = {column["name"] for column in inspector.get_columns("oh_end_user_memory")}
        if "scope" not in existing:
            sync_conn.execute(
                text(
                    "ALTER TABLE oh_end_user_memory "
                    "ADD COLUMN scope VARCHAR(16) NOT NULL DEFAULT 'app'"
                )
            )
            logger.info("added oh_end_user_memory.scope")
        if "manual" not in existing:
            sync_conn.execute(
                text(
                    "ALTER TABLE oh_end_user_memory "
                    "ADD COLUMN manual BOOLEAN NOT NULL DEFAULT 0"
                )
            )
            logger.info("added oh_end_user_memory.manual")
        if "ix_user_memory_scope_status" not in _index_names(sync_conn, "oh_end_user_memory"):
            suffix = "" if sync_conn.dialect.name != "sqlite" else " IF NOT EXISTS"
            try:
                sync_conn.execute(
                    text(
                        f"CREATE INDEX{suffix} ix_user_memory_scope_status "
                        "ON oh_end_user_memory (user_id, scope, status, sort_order)"
                    )
                )
            except Exception as exc:  # noqa: BLE001 - duplicate index name is harmless
                if "Duplicate key name" not in str(exc) and "already exists" not in str(exc):
                    raise

    if "oh_end_user_memory_extraction" in tables:
        existing = {
            column["name"] for column in inspector.get_columns("oh_end_user_memory_extraction")
        }
        if "scope" not in existing:
            sync_conn.execute(
                text(
                    "ALTER TABLE oh_end_user_memory_extraction "
                    "ADD COLUMN scope VARCHAR(16) NOT NULL DEFAULT 'app'"
                )
            )
            logger.info("added oh_end_user_memory_extraction.scope")
        if "manual" not in existing:
            sync_conn.execute(
                text(
                    "ALTER TABLE oh_end_user_memory_extraction "
                    "ADD COLUMN manual BOOLEAN NOT NULL DEFAULT 0"
                )
            )
            logger.info("added oh_end_user_memory_extraction.manual")
        _rebuild_extraction_turn_key(sync_conn)


def _rebuild_extraction_turn_key(sync_conn) -> None:
    """Widen uq_memory_extraction_turn to include scope (MySQL only).

    SQLite test DBs never reach here: they are built by ``create_all`` with the
    new composite key already in place. The old key would reject a workstation
    and an App row that happen to share (user, session, message), so it must be
    dropped and rebuilt in one pass.
    """
    if sync_conn.dialect.name != "mysql":
        return
    table = "oh_end_user_memory_extraction"
    name = "uq_memory_extraction_turn"
    wanted = ["user_id", "scope", "session_id", "user_message_id"]
    if _mysql_index_columns(sync_conn, table, name) == wanted:
        return
    _drop_index_if_exists(sync_conn, table, name)
    sync_conn.execute(
        text(
            f"CREATE UNIQUE INDEX {name} ON {table} "
            "(user_id, scope, session_id, user_message_id)"
        )
    )
    logger.info("rebuilt {}.{} to include scope", table, name)


def _mysql_index_columns(sync_conn, table: str, name: str) -> list[str]:
    """Ordered column list of an index/unique key on MySQL, empty when absent.

    ``get_unique_constraints`` only reports constraints DDL; indexes created via
    ``CREATE UNIQUE INDEX`` show up in ``information_schema.statistics`` instead,
    so both are covered by reading that catalog directly.
    """
    rows = sync_conn.execute(
        text(
            "SELECT column_name FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = :table "
            "AND index_name = :name ORDER BY seq_in_index"
        ),
        {"table": table, "name": name},
    )
    return [row[0] for row in rows]


def _migrate_pipeline_run_terminal(sync_conn) -> None:
    inspector = inspect(sync_conn)
    if "oh_pipeline_run" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_pipeline_run")}
    if "terminal" not in existing:
        sync_conn.execute(text("ALTER TABLE oh_pipeline_run ADD COLUMN terminal JSON NULL"))
        logger.info("added oh_pipeline_run.terminal")


def _migrate_message_attachments(sync_conn) -> None:
    """Store attachment metadata on pre-existing message tables."""
    inspector = inspect(sync_conn)
    if "oh_message" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_message")}
    if "attachments" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_message ADD COLUMN attachments JSON NULL")
        )
        logger.info("added oh_message.attachments")


def _migrate_llm_provider_vision(sync_conn) -> None:
    """Add the multimodal capability flag to pre-existing provider tables."""
    inspector = inspect(sync_conn)
    if "oh_llm_provider" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_llm_provider")}
    if "vision_supported" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_llm_provider "
                "ADD COLUMN vision_supported INTEGER NOT NULL DEFAULT 0"
            )
        )
        logger.info("added oh_llm_provider.vision_supported")


def _migrate_session_state_column(sync_conn) -> None:
    """Structured task state for pre-existing session tables."""
    inspector = inspect(sync_conn)
    if "oh_session" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_session")}
    if "state_json" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_session ADD COLUMN state_json JSON NULL")
        )
        logger.info("added oh_session.state_json")


def _migrate_session_enterprise_column(sync_conn) -> None:
    """Current counterpart enterprise for pre-existing session tables."""
    inspector = inspect(sync_conn)
    if "oh_session" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_session")}
    if "enterprise_id" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_session ADD COLUMN enterprise_id VARCHAR(36) NULL")
        )
        logger.info("added oh_session.enterprise_id")


def _migrate_user_memory_seen_count(sync_conn) -> None:
    """Candidate recurrence counter for pre-existing memory tables."""
    inspector = inspect(sync_conn)
    if "oh_end_user_memory" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_end_user_memory")}
    if "seen_count" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_end_user_memory "
                "ADD COLUMN seen_count INTEGER NOT NULL DEFAULT 1"
            )
        )
        logger.info("added oh_end_user_memory.seen_count")


def _migrate_trace_score_entry_summary(sync_conn) -> None:
    """Repurpose the failure-only reason column into an entry-reason summary."""
    inspector = inspect(sync_conn)
    if "oh_trace_score" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_trace_score")}
    if "entry_summary" in existing or "failure_reason" not in existing:
        return
    sync_conn.execute(
        text("ALTER TABLE oh_trace_score RENAME COLUMN failure_reason TO entry_summary")
    )
    logger.info("renamed oh_trace_score.failure_reason to entry_summary")


def _migrate_vault_source_kind(sync_conn) -> None:
    """Track where a vault value came from so only user-typed values are referenced."""
    inspector = inspect(sync_conn)
    if "oh_vault" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_vault")}
    if "source_kind" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_vault ADD COLUMN source_kind "
                "VARCHAR(16) NOT NULL DEFAULT ''"
            )
        )
        logger.info("added oh_vault.source_kind")
    if "ix_vault_owner_kind" in _index_names(sync_conn, "oh_vault"):
        return
    if sync_conn.dialect.name == "mysql":
        sync_conn.execute(
            text(
                "ALTER TABLE oh_vault ADD INDEX ix_vault_owner_kind "
                "(owner_id, source_kind, status)"
            )
        )
    else:
        sync_conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_vault_owner_kind "
                "ON oh_vault (owner_id, source_kind, status)"
            )
        )


def _migrate_token_budget_metric(sync_conn) -> None:
    """Add token-metric columns so a budget can cap tokens instead of money."""
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())

    def _add(table: str, columns: dict[str, str]) -> None:
        if table not in tables:
            return
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name, ddl in columns.items():
            if name in existing:
                continue
            sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
            logger.info("added {}.{}", table, name)

    _add(
        "oh_token_budget",
        {
            "metric": "VARCHAR(16) NOT NULL DEFAULT 'amount'",
            "limit_tokens": "BIGINT NOT NULL DEFAULT 0",
        },
    )
    _add(
        "oh_token_alert",
        {
            "metric": "VARCHAR(16) NOT NULL DEFAULT 'amount'",
            "used_tokens": "BIGINT NOT NULL DEFAULT 0",
            "limit_tokens": "BIGINT NOT NULL DEFAULT 0",
        },
    )


def _index_names(sync_conn, table: str) -> set[str]:
    if sync_conn.dialect.name == "mysql":
        rows = sync_conn.execute(
            text(
                "SELECT DISTINCT index_name FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = :table"
            ),
            {"table": table},
        )
        return {row[0] for row in rows}
    return {index["name"] for index in inspect(sync_conn).get_indexes(table)}


def _drop_index_if_exists(sync_conn, table: str, name: str) -> None:
    if name in _index_names(sync_conn, table):
        sync_conn.execute(text(f"ALTER TABLE {table} DROP INDEX {name}"))


def _migrate_client_release_app_column(sync_conn) -> None:
    """Add app_id to pre-existing client release tables (before create_all)."""
    inspector = inspect(sync_conn)
    if "oh_client_release" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_client_release")}
    if "app_id" not in existing:
        sync_conn.execute(
            text(
                "ALTER TABLE oh_client_release "
                "ADD COLUMN app_id VARCHAR(36) NOT NULL DEFAULT ''"
            )
        )
        logger.info("added oh_client_release.app_id")


def _migrate_client_release_hot_columns(sync_conn) -> None:
    """Add hot-update columns to pre-existing client release tables."""
    inspector = inspect(sync_conn)
    if "oh_client_release" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_client_release")}
    additions = {
        "hot_file_name": "VARCHAR(255) NOT NULL DEFAULT ''",
        "hot_size_bytes": "BIGINT NOT NULL DEFAULT 0",
        "hot_sha256": "VARCHAR(64) NOT NULL DEFAULT ''",
        "hot_oss_key": "VARCHAR(512) NOT NULL DEFAULT ''",
        "hot_min_base_version_code": "INTEGER NOT NULL DEFAULT 0",
    }
    for column, ddl in additions.items():
        if column not in existing:
            sync_conn.execute(
                text(f"ALTER TABLE oh_client_release ADD COLUMN {column} {ddl}")
            )
            logger.info("added oh_client_release.{}", column)


def _migrate_collab_artifact_path_hash(sync_conn) -> None:
    """Add path_hash to pre-existing collab artifact tables and backfill digests."""
    inspector = inspect(sync_conn)
    if "oh_collab_artifact" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_collab_artifact")}
    if "path_hash" in existing:
        return
    sync_conn.execute(
        text(
            "ALTER TABLE oh_collab_artifact "
            "ADD COLUMN path_hash VARCHAR(64) NOT NULL DEFAULT ''"
        )
    )
    rows = sync_conn.execute(text("SELECT id, path FROM oh_collab_artifact")).all()
    for row_id, path in rows:
        digest = hashlib.sha256((path or "").encode("utf-8")).hexdigest()
        sync_conn.execute(
            text("UPDATE oh_collab_artifact SET path_hash = :h WHERE id = :id"),
            {"h": digest, "id": row_id},
        )
    logger.info("added oh_collab_artifact.path_hash")


def _mysql_unique_columns(sync_conn, table: str, name: str) -> list[str]:
    return _mysql_index_columns(sync_conn, table, name)


def _migrate_client_release_app_index(sync_conn) -> None:
    """Rebuild release unique/lookup indexes to include app_id (MySQL only)."""
    if sync_conn.dialect.name != "mysql":
        return
    table = "oh_client_release"
    unique = "uq_client_release_ver"
    wanted = ["app_id", "platform", "arch", "version_code"]
    if _mysql_unique_columns(sync_conn, table, unique) != wanted:
        _drop_index_if_exists(sync_conn, table, unique)
        sync_conn.execute(
            text(
                f"CREATE UNIQUE INDEX {unique} ON {table} "
                "(app_id, platform, arch, version_code)"
            )
        )
        logger.info("rebuilt {}.{} to include app_id", table, unique)
    lookup = "ix_client_release_lookup"
    if lookup in _index_names(sync_conn, table) and _mysql_index_columns(
        sync_conn, table, lookup
    ) != wanted:
        _drop_index_if_exists(sync_conn, table, lookup)
        sync_conn.execute(
            text(
                f"CREATE INDEX {lookup} ON {table} "
                "(app_id, platform, arch, version_code)"
            )
        )
        logger.info("rebuilt {}.{} to include app_id", table, lookup)


def _migrate_message_outbox_columns(sync_conn) -> None:
    """Add cancelled_at and widen status on pre-existing message outbox tables."""
    inspector = inspect(sync_conn)
    if "oh_message_outbox" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_message_outbox")}
    if "cancelled_at" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_message_outbox ADD COLUMN cancelled_at DATETIME NULL")
        )
        logger.info("added oh_message_outbox.cancelled_at")
    # 旧数据用 consumed 表示已消费，统一为新状态值 completed。
    sync_conn.execute(
        text(
            "UPDATE oh_message_outbox SET status = 'completed' "
            "WHERE status = 'consumed'"
        )
    )


def _migrate_terminal_app_platforms_column(sync_conn) -> None:
    """Add supported_platforms to pre-existing terminal app tables."""
    inspector = inspect(sync_conn)
    if "oh_terminal_app" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("oh_terminal_app")}
    if "supported_platforms" not in existing:
        sync_conn.execute(
            text("ALTER TABLE oh_terminal_app ADD COLUMN supported_platforms JSON NULL")
        )
        logger.info("added oh_terminal_app.supported_platforms")


def _seed_legacy_terminal_app(sync_conn) -> None:
    """Create the default terminal app and adopt legacy release rows."""
    tables = set(inspect(sync_conn).get_table_names())
    if "oh_terminal_app" not in tables or "oh_client_release" not in tables:
        return
    default = sync_conn.execute(
        text("SELECT id FROM oh_terminal_app WHERE slug = 'haiyu'")
    ).first()
    if default is None:
        sync_conn.execute(
            text(
                "INSERT INTO oh_terminal_app "
                "(id, name, slug, description, long_description, icon_url, "
                "icon_oss_key, package_name, version_source_notes, is_active, "
                "created_by, created_at, updated_at) "
                "VALUES (:id, :name, :slug, '', '', '', '', '', '', 1, NULL, "
                ":now, :now)"
            ),
            {
                "id": str(uuid4()),
                "name": "海驭",
                "slug": "haiyu",
                "now": sync_conn.execute(text("SELECT CURRENT_TIMESTAMP")).scalar(),
            },
        )
        default = sync_conn.execute(
            text("SELECT id FROM oh_terminal_app WHERE slug = 'haiyu'")
        ).first()
        logger.info("seeded default terminal app slug=haiyu")
    if default is None:
        return
    legacy_rows = sync_conn.execute(
        text(
            "SELECT id, platform, arch, version_code FROM oh_client_release "
            "WHERE app_id = ''"
        )
    ).all()
    adopted = 0
    dropped = 0
    for row_id, platform, arch, version_code in legacy_rows:
        conflict = sync_conn.execute(
            text(
                "SELECT id FROM oh_client_release "
                "WHERE app_id = :app_id AND platform = :platform "
                "AND arch = :arch AND version_code = :version_code"
            ),
            {
                "app_id": default[0],
                "platform": platform,
                "arch": arch,
                "version_code": version_code,
            },
        ).first()
        if conflict is not None:
            # The default app already has this version (e.g. an older publish
            # script uploaded without --app); drop the legacy duplicate so the
            # (app_id, platform, arch, version_code) unique key still holds.
            sync_conn.execute(
                text("DELETE FROM oh_client_release WHERE id = :id"),
                {"id": row_id},
            )
            dropped += 1
            continue
        sync_conn.execute(
            text("UPDATE oh_client_release SET app_id = :app_id WHERE id = :id"),
            {"app_id": default[0], "id": row_id},
        )
        adopted += 1
    if adopted:
        logger.info(
            "adopted {} legacy client release rows into default app", adopted
        )
    if dropped:
        logger.warning(
            "dropped {} duplicate legacy client release rows "
            "(version already exists under default app)",
            dropped,
        )


def _backfill_skill_display_names(sync_conn) -> None:
    """Fill display_name for pre-existing skill rows from SKILL.md frontmatter."""
    tables = set(inspect(sync_conn).get_table_names())
    if "oh_skill" not in tables:
        return
    rows = sync_conn.execute(
        text(
            "SELECT id, name, slug, content FROM oh_skill "
            "WHERE display_name IS NULL OR display_name = ''"
        )
    ).all()
    if not rows:
        return
    import re as _re

    used = {
        row[0]
        for row in sync_conn.execute(
            text("SELECT display_name FROM oh_skill WHERE display_name IS NOT NULL AND display_name <> ''")
        )
    }
    for row_id, name, slug, content in rows:
        candidate = ""
        text_value = content or ""
        match = _re.match(r"^---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)", text_value)
        if match:
            header = match.group(1)
            for key in ("displayName", "title", "display_name"):
                found = _re.search(
                    rf"^{key}\s*:\s*(.+)$", header, flags=_re.MULTILINE
                )
                if found:
                    value = found.group(1).strip().strip('"').strip("'")
                    if value:
                        candidate = value
                        break
        if not candidate:
            candidate = slug or name or row_id[:8]
        candidate = " ".join(candidate.split())[:128]
        base = candidate
        index = 2
        while candidate in used:
            suffix = f" {index}"
            candidate = f"{base[: 128 - len(suffix)]}{suffix}"
            index += 1
        used.add(candidate)
        sync_conn.execute(
            text("UPDATE oh_skill SET display_name = :display_name WHERE id = :id"),
            {"display_name": candidate, "id": row_id},
        )
        logger.info("backfilled oh_skill.display_name for {}", row_id)


def _backfill_end_user_agent(sync_conn) -> None:
    """Backfill user -> agent usage from existing sessions; idempotent."""
    tables = set(inspect(sync_conn).get_table_names())
    if "oh_end_user_agent" not in tables or "oh_session" not in tables:
        return
    insert = "INSERT OR IGNORE" if sync_conn.dialect.name == "sqlite" else "INSERT IGNORE"
    sync_conn.execute(
        text(
            f"{insert} INTO oh_end_user_agent "
            "(user_id, agent_id, first_seen_at, last_seen_at) "
            "SELECT s.user_id, s.agent_id, MIN(s.created_at), "
            "MAX(COALESCE(s.last_message_at, s.created_at)) "
            "FROM oh_session s "
            "JOIN oh_end_user u ON u.id = s.user_id "
            "JOIN oh_agent a ON a.id = s.agent_id "
            "WHERE s.user_id IS NOT NULL AND s.user_id <> '' "
            "GROUP BY s.user_id, s.agent_id"
        )
    )


def _ensure_index(sync_conn, table: str, name: str, cols: list[str]) -> None:
    inspector = inspect(sync_conn)
    if table not in set(inspector.get_table_names()):
        return
    existing = {item["name"] for item in inspector.get_indexes(table)}
    if name in existing:
        return
    try:
        sync_conn.execute(
            text(f"CREATE INDEX {name} ON {table} ({', '.join(cols)})")
        )
    except Exception as exc:  # noqa: BLE001 - index creation is best effort
        logger.warning("create index {}.{} failed: {}", table, name, str(exc)[:160])


def _migrate_device_auth_columns(sync_conn) -> None:
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())

    def add_column(table: str, column: str, ddl: str) -> None:
        if table not in tables:
            return
        existing = {item["name"] for item in inspector.get_columns(table)}
        if column not in existing:
            sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))

    add_column("oh_end_user_token", "token_type", "token_type VARCHAR(16) NOT NULL DEFAULT 'legacy'")
    add_column("oh_end_user_token", "device_id", "device_id VARCHAR(36) NOT NULL DEFAULT ''")
    add_column("oh_end_user_token", "revoked_reason", "revoked_reason VARCHAR(32) NOT NULL DEFAULT ''")
    add_column("oh_end_user_token", "replaced_by", "replaced_by VARCHAR(36) NULL")
    add_column("oh_api_key", "is_system_default", "is_system_default TINYINT(1) NOT NULL DEFAULT 0")
    add_column("oh_llm_usage_event", "device_id", "device_id VARCHAR(36) NOT NULL DEFAULT ''")
    _ensure_index(sync_conn, "oh_end_user_token", "ix_token_device", ["device_id"])
    _ensure_index(sync_conn, "oh_end_user_token", "ix_token_user_type", ["user_id", "token_type"])
    _ensure_index(sync_conn, "oh_llm_usage_event", "ix_usage_device_date", ["device_id", "stat_date"])


def _revoke_legacy_account_tokens(sync_conn) -> None:
    if not settings.account_legacy_clients_upgrade_required:
        return
    inspector = inspect(sync_conn)
    if "oh_end_user_token" not in set(inspector.get_table_names()):
        return
    cols = {item["name"] for item in inspector.get_columns("oh_end_user_token")}
    if "token_type" not in cols:
        return
    from app.models.base import utcnow

    sync_conn.execute(
        text(
            "UPDATE oh_end_user_token SET revoked_at = :now, revoked_reason = 'upgrade' "
            "WHERE token_type = 'legacy' AND revoked_at IS NULL"
        ),
        {"now": utcnow()},
    )
