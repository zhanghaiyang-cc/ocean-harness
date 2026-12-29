import re
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OH_", env_file=".env", extra="ignore")

    app_name: str = "Ocean Harness"
    env: str = "local"
    debug: bool = True
    host: str = "0.0.0.0"
    port: int = 8000
    # Blue-green: on SIGTERM keep serving in-flight work for this many seconds
    # before uvicorn hard-stops; requests are still refused/closed at the edge.
    graceful_drain_seconds: float = 600.0
    # MySQL advisory lock name for leader election (recovery + background loops).
    leader_lock_name: str = "ocean_harness_leader"
    leader_poll_seconds: float = 1.0
    api_prefix: str = "/api"
    cors_origins: str = "http://localhost:5173"

    database_url: str = "mysql+aiomysql://root:root@127.0.0.1:3307/ocean_harness?charset=utf8mb4"
    database_echo: bool = False

    jwt_secret: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 720
    admin_username: str = "admin"
    admin_password: str = "admin123"

    # Optional shared key for MCP clients that cannot perform an admin login.
    mcp_api_key: str = ""

    # Platform-owned MCP hub base URL. Each builtin service is registered as
    # ``<hub_mcp_url>/<service>`` (e.g. /mcp/maps); any URL under this prefix is
    # classified as builtin instead of a third-party external MCP service.
    hub_mcp_url: str = "http://127.0.0.1:8090/mcp"

    # ---- external open api ----
    open_api_prefix: str = "/open/v1"
    # Absolute base shown in the generated docs; empty falls back to the prefix.
    open_api_base_url: str = ""
    # Minimum interval between last_used_at writes for the same API key.
    api_key_touch_seconds: int = 60

    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_temperature: float = 0.2
    llm_timeout_seconds: float = 60.0
    # /v1 model relay streams can idle for a long time; keep it separate from agent calls.
    llm_relay_timeout_seconds: float = 600.0
    # False keeps calls direct even when the host has a system HTTP proxy.
    # Set True when the LLM endpoint itself is reachable only through a proxy.
    llm_trust_env: bool = False

    # Stable key for encrypting provider API keys at rest. If empty, a key is
    # derived from JWT_SECRET (works locally, but set an explicit value in prod).
    secret_key: str = ""

    llm_dynamic_enabled: bool = True
    llm_registry_ttl_seconds: int = 30
    llm_breaker_threshold: int = 3
    llm_breaker_seconds: int = 60
    llm_bootstrap_from_env: bool = True

    # ---- model price catalog (auto-fills provider prices on save) ----
    model_price_file: str = ""
    model_price_refresh_hours: int = 24

    pipeline_max_intents: int = 3
    history_limit: int = 12

    # ---- six-stage ReAct pipeline ----
    react_max_replans: int = 2
    react_tool_mismatch_limit: int = 2
    react_max_steps: int = 6
    react_timeout_seconds: float = 120.0
    react_write_step_retry_cap: int = 1
    react_tool_execution_retry: int = 3
    react_tool_retry_backoff_seconds: float = 1.0
    react_tool_retry_backoff_max_seconds: float = 8.0
    react_review_max_chars: int = 20000
    react_review_tool_output_chars: int = 10000
    react_item_index_skip_labels: str = "热搜指数"
    react_review_timeout_seconds: float = 30.0
    # Comment-only SSE frames while a run is silent; 0 disables keep-alive.
    sse_heartbeat_seconds: float = 10.0
    react_planner_tool_output_chars: int = 1500
    react_task_prior_output_chars: int = 6000
    react_task_prior_total_chars: int = 24000
    # Task steps stream internally so the pipeline can publish progress while a
    # long summary runs (the step text itself is never shown to the user).
    # The report interval caps progress events; 0 reports every chunk.
    react_task_stream: bool = True
    react_task_stream_report_seconds: float = 5.0
    # Completion cap for task steps. Providers that count reasoning toward the
    # completion budget need headroom above the visible answer, so the default
    # stays generous; 0 inherits the provider setting.
    react_task_max_tokens: int = 8192
    react_max_candidate_rounds: int = 2
    react_candidate_exhaustive_tool_threshold: int = 50
    react_candidate_exhaustive_skill_threshold: int = 10
    # ---- parallel steps ----
    react_parallel_enabled: bool = True
    react_parallel_max_concurrency: int = 3
    react_parallel_min_remaining_seconds: float = 5.0
    # ---- multi-phase checkpoints ----
    react_max_phases: int = 3
    react_max_steps_total: int = 12
    react_phase_min_remaining_seconds: float = 10.0
    react_phase_summary_max_chars: int = 1200
    # ---- prior result injection into tool argument generation ----
    react_prior_context_enabled: bool = True
    react_prior_context_max_items: int = 4
    react_prior_context_item_chars: int = 600
    react_prior_context_total_chars: int = 2000

    # ---- terminal-user memory extraction ----
    memory_extraction_enabled: bool = True
    memory_extract_timeout_seconds: float = 60.0
    memory_extract_history_limit: int = 6
    workstation_memory_context_max_chars: int = 6000
    execution_user_context_max_chars: int = 2400
    # Semantic near-duplicate gate: embeddings recall suspect pairs, an LLM
    # relation judge decides duplicate/merge/distinct. Degrades to lexical recall
    # when no embedding model is configured.
    memory_embedding_gate_enabled: bool = True
    memory_dedup_recall_threshold: float = 0.7
    memory_dedup_audit_threshold: float = 0.75
    memory_dedup_audit_enabled: bool = True
    memory_dedup_max_pairs: int = 5

    # ---- session task state ----
    state_enabled: bool = True
    state_extract_timeout_seconds: float = 45.0
    state_extract_max_tool_steps: int = 8
    state_extract_arg_chars: int = 200
    state_extract_result_chars: int = 400
    state_extract_old_state_chars: int = 1200
    state_inject_max_chars: int = 2400
    state_json_max_chars: int = 8192
    state_goal_stale_turns: int = 3
    state_candidate_promote_seen: int = 1

    # ---- trace scoring ----
    trace_score_w_outcome: float = 0.5
    trace_score_w_retry: float = 0.2
    trace_score_w_latency: float = 0.2
    trace_score_w_review: float = 0.1
    trace_score_latency_target_ms: int = 20000
    trace_score_persist_threshold: int = 60
    trace_output_max_chars: int = 20000

    # ---- token usage statistics ----
    usage_stats_enabled: bool = True
    usage_timezone: str = "Asia/Shanghai"
    usage_currency: str = "CNY"
    llm_stream_usage: bool = True

    # ---- admin audit log ----
    audit_enabled: bool = True
    audit_login_retention_days: int = 365
    audit_request_retention_days: int = 30
    audit_change_retention_days: int = 180
    audit_request_prefixes: str = "/api"
    audit_purge_hour: int = 3

    # ---- DeepSeek official balance / pricing ----
    deepseek_balance_enabled: bool = True
    deepseek_balance_poll_minutes: int = 5
    deepseek_balance_timeout_seconds: float = 10.0
    deepseek_balance_retention_days: int = 90
    deepseek_balance_reconcile_tolerance: float = 0.1
    deepseek_balance_min_abs_micro: int = 100_000
    deepseek_pricing_file: str = ""
    deepseek_cache_hit_ratio: float = 0.1

    # ---- SMTP for budget alerts ----
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_ssl: bool = True
    smtp_timeout_seconds: float = 10.0
    # Gap enforced between budget test emails; identical back-to-back sends
    # trip provider spam filters before they leave the outbox.
    smtp_test_cooldown_seconds: float = 60.0

    # ---- scheduled tasks ----
    scheduled_task_poll_seconds: float = 5.0
    scheduled_task_max_concurrency: int = 4
    scheduled_task_timeout_seconds: float = 180.0
    scheduled_task_draft_ttl_minutes: int = 15

    # ---- ticket grabbing ----
    field_key_path: str = "data/oh_field_key.txt"

    # ---- Meilisearch ----
    meili_url: str = "http://127.0.0.1:7701"
    meili_api_key: str = "ocean-harness-dev-key"
    meili_index_prefix: str = "ocean_harness_"
    meili_timeout_seconds: float = 30.0
    meili_task_timeout_seconds: float = 60.0

    # ---- knowledge base ingestion ----
    kb_storage_dir: str = "./data/kb_files"
    kb_max_file_mb: int = 30
    kb_max_images_per_file: int = 100
    kb_image_max_bytes: int = 8 * 1024 * 1024
    kb_image_min_edge: int = 64
    kb_asset_url_expires_seconds: int = 3600
    # Absolute base for image URLs handed to vision models (e.g.
    # https://example.com:8088). Empty falls back to open_api_base_url.
    kb_asset_public_base_url: str = ""
    kb_chunk_size: int = 600
    kb_chunk_overlap: int = 100
    kb_embed_batch_size: int = 16
    kb_hybrid_semantic_ratio: float = 0.7
    kb_tool_refresh_seconds: int = 30
    # Scenario-exposed MCP tools: sync wait cap and dynamic provider poll interval.
    agent_tool_sync_timeout_seconds: float = 90.0
    a2a_sync_timeout_seconds: float = 60.0
    agent_scenario_tool_refresh_seconds: int = 30
    kb_rerank_candidate_factor: int = 5
    kb_rerank_max_candidates: int = 100
    kb_rerank_timeout_seconds: float = 8.0
    kb_rerank_doc_chars: int = 1500
    kb_answer_max_chunks: int = 10
    kb_answer_max_chars: int = 12000
    kb_plan_max_input_chars: int = 6000

    # ---- OSS file storage (per-user namespace) ----
    oss_enabled: bool = False
    # Must include the scheme, e.g. https://oss-cn-beijing.aliyuncs.com
    oss_endpoint: str = ""
    oss_bucket: str = ""
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    # Optional STS token; empty means a long-lived AK.
    oss_security_token: str = ""
    oss_public_read: bool = True
    # Optional CDN / custom domain; empty falls back to the bucket domain.
    oss_public_base_url: str = ""
    oss_signed_url_expires_seconds: int = 600
    oss_text_max_bytes: int = 2097152
    oss_binary_max_bytes: int = 10485760
    oss_download_timeout_seconds: float = 20.0
    oss_key_max_chars: int = 512

    # ---- IP guard: nginx log rate detection, tiered bans and edge sync ----
    ip_guard_enabled: bool = True
    # Sliding window (seconds) and max requests per IP before an auto ban.
    ip_guard_window_seconds: int = 60
    ip_guard_max_requests: int = 2500
    # Per-IP error responses (status >= 400, e.g. scans or nginx 429s) per window.
    ip_guard_max_errors: int = 60
    # Auto-ban ladder (seconds) for levels 1..N, repeated at the last level.
    ip_guard_ban_seconds: str = "60,120,300,43200,604800"
    # Re-offend within this many seconds after the previous ban ends escalates one level.
    ip_guard_escalate_window_seconds: int = 86400
    # CIDR whitelist, comma separated; loopback/link-local/private are listed by default.
    ip_guard_whitelist: str = (
        "127.0.0.1/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,169.254.0.0/16,fc00::/7,fe80::/10"
    )
    # Nginx combined access log tailed by the guard loop; empty disables detection.
    ip_guard_access_log: str = "/usr/local/nginx/logs/access.log"
    # Exact request paths skipped by rate detection (health probes, etc.).
    ip_guard_ignore_paths: str = "/health,/open/v1/health"
    ip_guard_poll_seconds: float = 1.0
    ip_guard_sync_interval_seconds: float = 2.0
    # Nginx geo include file; empty disables the dynamic blocklist sync.
    ip_guard_nginx_blocklist_file: str = "/usr/local/nginx/conf/oh-security/ip_blocklist.conf"
    ip_guard_nginx_bin: str = "/usr/local/nginx/sbin/nginx"
    # OSS Bucket Policy IP deny statement sync (preserves other statements).
    ip_guard_oss_sync_enabled: bool = True
    ip_guard_oss_policy_max_ips: int = 100
    ip_guard_middleware_cache_seconds: float = 2.0

    # ---- terminal-user id mapping & chat attachments ----
    user_id_hash_secret: str = ""
    chat_message_max_chars: int = 4000

    # ---- terminal-user account (App / workstation login) ----
    account_api_prefix: str = "/account/v1"
    # Plaintext API key used as the permission scope for logged-in terminal
    # users (App and workstation share it; the key's own "allow workstation"
    # switch decides whether it may drive the desktop app). Kept only in env so
    # clients never see an application key.
    account_default_api_key: str = ""
    # ---- device auth: per-device keypair, signed requests, short-lived tokens ----
    device_auth_enabled: bool = True
    device_signature_required: bool = True
    device_signature_window_seconds: int = 300
    device_attestation_enabled: bool = True
    device_attestation_package_name: str = "com.oceanharness.app"
    # Comma separated SHA-256 fingerprints (lowercase hex) of allowed App signing certs.
    device_attestation_cert_sha256s: str = ""
    device_attestation_root_certs_file: str = ""
    device_max_per_account: int = 10
    device_new_device_hours: int = 24
    device_new_device_daily_tokens: int = 0
    device_unverified_daily_tokens: int = 0
    device_ws_ticket_ttl_seconds: int = 30
    device_login_session_ttl_seconds: int = 600
    device_challenge_ttl_seconds: int = 120
    account_access_token_ttl_seconds: int = 1800
    account_refresh_token_ttl_days: int = 30
    account_web_client_enabled: bool = True
    # Legacy app/workstation clients must upgrade to the device flow.
    account_legacy_clients_upgrade_required: bool = True
    # ---- API request audit log (/v1, /open, /account) ----
    api_request_log_enabled: bool = True
    api_request_log_prefixes: str = "/v1,/open/v1,/account/v1"
    api_request_log_retention_days: int = 30
    api_request_log_queue_max: int = 2000
    account_token_ttl_days: int = 30
    account_token_max_family_days: int = 90
    account_email_code_ttl_minutes: int = 10
    account_email_code_cooldown_seconds: int = 60
    account_email_code_daily_limit: int = 10
    account_login_max_failures: int = 5
    account_login_lock_minutes: int = 15
    chat_attachment_max_bytes: int = 10485760
    chat_attachment_max_per_message: int = 6
    chat_attachment_max_images: int = 3
    chat_attachment_allowed_extensions: str = (
        "png,jpg,jpeg,webp,gif,pdf,docx,xlsx,csv,txt,md,json"
    )
    chat_attachment_url_expires_seconds: int = 600

    # ---- workstation collaboration (App remote control) ----
    collab_artifact_max_bytes: int = 52428800
    collab_online_window_seconds: int = 90
    collab_command_wait_seconds: float = 15.0
    collab_command_ttl_seconds: int = 300

    # ---- external MCP servers (Streamable HTTP / legacy SSE) ----
    mcp_ext_timeout_seconds: float = 20.0
    mcp_ext_sse_read_timeout_seconds: float = 300.0
    mcp_ext_sse_request_timeout_seconds: float = 120.0
    mcp_ext_refresh_seconds: int = 60
    # Absolute base browsers can reach, e.g. https://example.com:8088. The
    # OAuth callback must be registered verbatim with the auth server, so set
    # this in production; empty falls back to the request base URL.
    mcp_oauth_callback_base_url: str = ""
    mcp_oauth_state_ttl_seconds: int = 600
    mcp_oauth_refresh_skew_seconds: int = 60
    mcp_oauth_client_name: str = "Ocean Harness"

    # ---- MCP tool packages (zipkit: isolated per-package runner processes) ----
    zipkit_admin_url: str = "http://127.0.0.1:8091"
    zipkit_token: str = ""
    zipkit_install_timeout_seconds: float = 600.0

    # ---- built-in host monitoring tools (host_*, read-only fixed commands) ----
    # Docker containers are discovered automatically; only the systemd units
    # listed here (comma separated) are checked.
    host_systemd_units: str = ""
    host_command_timeout_seconds: float = 5.0

    # ---- built-in web search tool (Aliyun IQS UnifiedSearch) ----
    iqs_search_url: str = "https://cloud-iqs.aliyuncs.com/search/unified"
    iqs_search_engine_type: str = "CNLiteBasic"
    iqs_search_timeout_seconds: float = 15.0
    iqs_search_max_results: int = 10
    iqs_search_main_text_chars: int = 2000
    iqs_search_max_output_chars: int = 16000
    iqs_multimodal_url: str = "https://cloud-iqs.aliyuncs.com/search/multimodal"
    iqs_multimodal_engine_type: str = "MultimodalSpeed"
    iqs_multimodal_max_results: int = 10

    # ---- built-in web fetch tool (web_fetch) ----
    webfetch_timeout_seconds: float = 20.0
    webfetch_max_chars: int = 12000
    webfetch_max_bytes: int = 8 * 1024 * 1024
    webfetch_cache_ttl_seconds: int = 900
    webfetch_cache_path: str = "./data/webfetch_cache.db"
    # Empty = follow HTTP(S)_PROXY from the environment; "none" forces direct.
    webfetch_proxy: str = ""
    webfetch_trust_env: bool = True
    # desktop | mobile | a custom User-Agent string.
    webfetch_ua: str = "desktop"
    webfetch_cookie: str = ""
    # Keep false in production: blocks loopback / private-network targets (SSRF).
    webfetch_allow_private_hosts: bool = False

    # ---- built-in railway (12306) tools ----
    railway_timeout_seconds: float = 15.0
    # False keeps calls direct even when the host exports HTTP(S)_PROXY.
    railway_trust_env: bool = False
    railway_station_cache_seconds: int = 86400
    # Runtime snapshot of the station list; /data/ is gitignored.
    railway_station_cache_path: str = "./data/railway_stations.json"

    # ---- built-in AMap tools ----
    amap_base_url: str = "https://restapi.amap.com"
    # Optional fallback; the admin tool config (encrypted) takes precedence.
    amap_maps_api_key: str = ""
    amap_timeout_seconds: float = 10.0
    amap_trust_env: bool = False

    # ---- built-in shopping selection tools ----
    # PDD calls the official 多多进宝 (ddk) gateway with the operator's own account;
    # credentials can also be set per tool in the admin UI (encrypted).
    pdd_ddk_gateway_url: str = "https://gw-api.pinduoduo.com/api/router"
    pdd_ddk_client_id: str = ""
    pdd_ddk_client_secret: str = ""
    pdd_ddk_pid: str = ""
    pdd_selection_timeout_seconds: float = 20.0

    # ---- tenant plugin packages (zip uploads for gatekeeper/reply_finalizer) ----
    tenant_plugin_dir: str = "./data/tenant_plugins"
    tenant_plugin_default_timeout_ms: int = 3000
    tenant_plugin_breaker_threshold: int = 5
    tenant_plugin_breaker_cooldown_s: int = 60
    tenant_plugin_http_concurrency: int = 4
    tenant_plugin_zip_max_bytes: int = 2097152
    tenant_plugin_file_max_bytes: int = 262144
    tenant_plugin_file_count_max: int = 20
    tenant_plugin_alert_recipients: str = ""

    # ---- client releases (App APK / workstation installers on OSS) ----
    client_release_max_bytes: int = 1073741824
    client_release_upload_policy_seconds: int = 1800
    client_release_download_url_seconds: int = 900
    # Shared token for build agents: unlocks only the two publishing endpoints.
    release_publish_token: str = ""

    # ---- Langfuse tracing ----
    langfuse_enabled: bool = False
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    # auto probes the server; pin v3 (legacy ingestion) or v4 (OTLP) when needed.
    langfuse_api_flavor: str = "auto"
    langfuse_timeout_seconds: float = 5.0
    # Upper bound for prompt/reply text captured into trace payloads.
    langfuse_max_chars: int = 4000

    @field_validator("meili_index_prefix")
    @classmethod
    def _validate_meili_index_prefix(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]*", value):
            raise ValueError("meili_index_prefix may contain only letters, digits, '_' or '-'")
        return value

    @field_validator("oss_signed_url_expires_seconds")
    @classmethod
    def _validate_oss_signed_expires(cls, value: int) -> int:
        return max(60, min(int(value), 604800))

    @field_validator("oss_text_max_bytes", "oss_binary_max_bytes")
    @classmethod
    def _validate_oss_bytes(cls, value: int) -> int:
        if int(value) <= 0:
            raise ValueError("OSS size limits must be positive")
        return int(value)

    @field_validator("oss_endpoint")
    @classmethod
    def _validate_oss_endpoint(cls, value: str) -> str:
        value = (value or "").strip()
        if value and not re.match(r"^https?://", value):
            raise ValueError("oss_endpoint must start with http:// or https://")
        return value

    @field_validator("chat_message_max_chars")
    @classmethod
    def _validate_chat_message_max_chars(cls, value: int) -> int:
        value = int(value)
        if value <= 0:
            raise ValueError("chat_message_max_chars must be positive")
        return value

    @field_validator(
        "chat_attachment_max_bytes",
        "chat_attachment_max_per_message",
        "chat_attachment_max_images",
    )
    @classmethod
    def _validate_chat_attachment_limits(cls, value: int) -> int:
        value = int(value)
        if value <= 0:
            raise ValueError("chat attachment limits must be positive")
        return value

    @field_validator("chat_attachment_url_expires_seconds")
    @classmethod
    def _validate_chat_attachment_expires(cls, value: int) -> int:
        return max(60, min(int(value), 604800))

    @field_validator("iqs_search_url", "iqs_multimodal_url")
    @classmethod
    def _validate_iqs_search_url(cls, value: str) -> str:
        value = (value or "").strip()
        if not re.match(r"^https?://", value):
            raise ValueError("IQS search URLs must start with http:// or https://")
        return value

    @field_validator("iqs_search_timeout_seconds")
    @classmethod
    def _validate_iqs_search_timeout(cls, value: float) -> float:
        value = float(value)
        if value <= 0:
            raise ValueError("iqs_search_timeout_seconds must be positive")
        return value

    @field_validator(
        "iqs_search_max_results",
        "iqs_search_main_text_chars",
        "iqs_search_max_output_chars",
        "iqs_multimodal_max_results",
    )
    @classmethod
    def _validate_iqs_search_limits(cls, value: int) -> int:
        value = int(value)
        if value <= 0:
            raise ValueError("IQS search limits must be positive")
        return value

    @field_validator("railway_timeout_seconds", "amap_timeout_seconds")
    @classmethod
    def _validate_travel_timeouts(cls, value: float) -> float:
        value = float(value)
        if value <= 0:
            raise ValueError("travel tool timeouts must be positive")
        return value

    @field_validator("agent_tool_sync_timeout_seconds", "a2a_sync_timeout_seconds")
    @classmethod
    def _validate_agent_tool_sync_timeout(cls, value: float) -> float:
        value = float(value)
        if value <= 0:
            raise ValueError("sync timeout must be positive")
        return value

    @field_validator("amap_base_url")
    @classmethod
    def _validate_amap_base_url(cls, value: str) -> str:
        value = (value or "").strip().rstrip("/")
        if not re.match(r"^https?://", value):
            raise ValueError("amap_base_url must start with http:// or https://")
        return value

    @field_validator("pdd_ddk_gateway_url")
    @classmethod
    def _validate_selection_urls(cls, value: str) -> str:
        value = (value or "").strip()
        if not re.match(r"^https?://", value):
            raise ValueError("selection gateway/proxy URLs must start with http:// or https://")
        return value

    @field_validator("pdd_selection_timeout_seconds")
    @classmethod
    def _validate_selection_timeout(cls, value: float) -> float:
        value = float(value)
        if value <= 0:
            raise ValueError("selection proxy timeouts must be positive")
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
