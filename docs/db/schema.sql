-- ocean_harness 数据库表结构（MySQL 8.0 / utf8mb4）
-- 由 app/models 下的 SQLAlchemy 模型生成，与 app/scripts/init_db.py 的 create_all 保持一致

SET NAMES utf8mb4;

CREATE TABLE oh_admin_user (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	username VARCHAR(64) NOT NULL COMMENT '登录名（唯一）',
	password_hash VARCHAR(255) NOT NULL COMMENT '密码哈希',
	display_name VARCHAR(64) NOT NULL COMMENT '显示名称',
	`role` VARCHAR(20) NOT NULL COMMENT '角色',
	is_active BOOL NOT NULL COMMENT '是否启用',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	UNIQUE (username)
)COMMENT='后台管理员';

CREATE TABLE oh_agent (
	id VARCHAR(36) NOT NULL COMMENT '智能体 ID（UUID）',
	name VARCHAR(80) NOT NULL COMMENT '智能体名称（唯一）',
	description VARCHAR(500) NOT NULL COMMENT '智能体描述',
	system_prompt TEXT NOT NULL COMMENT '共享系统提示词',
	model VARCHAR(80) NOT NULL COMMENT '默认模型键',
	temperature FLOAT NOT NULL COMMENT '默认采样温度',
	is_active BOOL NOT NULL COMMENT '是否启用',
	extra JSON COMMENT '扩展配置（JSON）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	UNIQUE (name)
)COMMENT='智能体：默认模型配置与共享系统提示词';

CREATE TABLE oh_agent_request_usage (
	request_id VARCHAR(32) NOT NULL COMMENT '请求 ID',
	session_id VARCHAR(36) NOT NULL COMMENT '会话 ID',
	message_id INTEGER COMMENT '关联消息 ID',
	agent_id VARCHAR(36) NOT NULL COMMENT '智能体 ID',
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID',
	external_user_id VARCHAR(80) NOT NULL COMMENT '外部用户标识',
	end_user_id VARCHAR(36) NOT NULL COMMENT '终端用户 ID（稳定标识，跨密钥重置不变）',
	api_key_id VARCHAR(36) NOT NULL COMMENT 'API Key ID',
	pipeline VARCHAR(40) NOT NULL COMMENT '流水线名称',
	action VARCHAR(30) NOT NULL COMMENT '最终动作',
	status VARCHAR(16) NOT NULL COMMENT '请求状态',
	error VARCHAR(500) NOT NULL COMMENT '错误信息',
	llm_calls INTEGER NOT NULL COMMENT 'LLM 调用次数',
	fallback_calls INTEGER NOT NULL COMMENT '回退调用次数',
	missing_usage_calls INTEGER NOT NULL COMMENT '缺失用量的调用次数',
	input_tokens INTEGER NOT NULL COMMENT '输入 token 数',
	output_tokens INTEGER NOT NULL COMMENT '输出 token 数',
	cache_read_tokens INTEGER NOT NULL COMMENT '缓存读取 token 数',
	cache_creation_tokens INTEGER NOT NULL COMMENT '缓存写入 token 数',
	reasoning_tokens INTEGER NOT NULL COMMENT '推理 token 数',
	total_tokens INTEGER NOT NULL COMMENT '总 token 数',
	amount_micro BIGINT NOT NULL COMMENT '费用合计（微元）',
	currency VARCHAR(8) NOT NULL COMMENT '币种',
	duration_ms INTEGER NOT NULL COMMENT '请求耗时（毫秒）',
	started_at DATETIME NOT NULL COMMENT '开始时间',
	finished_at DATETIME NOT NULL COMMENT '结束时间',
	stat_date DATE NOT NULL COMMENT '统计日期',
	week_start DATE NOT NULL COMMENT '统计周起始日',
	stat_month VARCHAR(7) NOT NULL COMMENT '统计月份（YYYY-MM）',
	PRIMARY KEY (request_id)
)COMMENT='单次聊天请求的用量与费用汇总';

CREATE INDEX ix_request_usage_agent_date ON oh_agent_request_usage (agent_id, stat_date);

CREATE INDEX ix_request_usage_api_key_date ON oh_agent_request_usage (api_key_id, stat_date);

CREATE INDEX ix_request_usage_message ON oh_agent_request_usage (message_id);

CREATE INDEX ix_request_usage_scenario_date ON oh_agent_request_usage (scenario_id, stat_date);

CREATE INDEX ix_request_usage_session ON oh_agent_request_usage (session_id);

CREATE INDEX ix_request_usage_started_at ON oh_agent_request_usage (started_at);

CREATE INDEX ix_request_usage_user_date ON oh_agent_request_usage (external_user_id, stat_date);

CREATE INDEX ix_request_usage_end_user_date ON oh_agent_request_usage (end_user_id, stat_date);

CREATE TABLE oh_api_key (
	id VARCHAR(36) NOT NULL COMMENT 'API Key ID（UUID）',
	name VARCHAR(80) NOT NULL COMMENT '名称',
	key_prefix VARCHAR(24) NOT NULL COMMENT '明文前缀（仅展示）',
	key_hash VARCHAR(64) NOT NULL COMMENT 'SHA-256 哈希',
	is_active BOOL NOT NULL COMMENT '是否启用',
	revoked_at DATETIME COMMENT '吊销时间',
	allowed_operations JSON COMMENT '允许的 operationId 列表',
	allowed_agent_ids JSON COMMENT '允许的 Agent ID 列表',
	allowed_scenario_ids JSON COMMENT '允许的场景 ID 列表',
	allowed_provider_keys JSON COMMENT '允许转发的模型 provider_key 列表',
	allowed_mcp_tool_ids JSON COMMENT '允许工作台和对外 MCP 调用的工具 ID 列表',
	allowed_skill_ids JSON COMMENT '允许工作台下载的技能 ID 列表',
	allowed_knowledge_base_ids JSON COMMENT '允许工作台启用的知识库 ID 列表',
	agent_daily_token_limit INTEGER NOT NULL COMMENT 'Agent 对话每日 token 限额（0 表示不限）',
	relay_daily_token_limit INTEGER NOT NULL COMMENT '模型转发每日 token 限额（0 表示不限）',
	can_control_reasoning BOOL NOT NULL COMMENT '是否允许调用时覆盖 Agent 思考强度',
	workstation_enabled BOOL NOT NULL COMMENT '是否允许工作台登录',
	last_used_at DATETIME COMMENT '最近使用时间',
	created_by INTEGER COMMENT '创建人（管理员 ID）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id)
)COMMENT='对外 API Key';

CREATE TABLE oh_mcp_group (
	id VARCHAR(36) NOT NULL PRIMARY KEY,
	name VARCHAR(80) NOT NULL,
	enabled BOOL NOT NULL,
	tool_ids JSON NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL
);

CREATE INDEX ix_api_key_active ON oh_api_key (is_active, created_at);

CREATE UNIQUE INDEX ix_oh_api_key_key_hash ON oh_api_key (key_hash);

CREATE TABLE oh_chat_run_event (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	run_id INTEGER NOT NULL COMMENT '运行 ID（oh_pipeline_run.id）',
	seq INTEGER NOT NULL COMMENT '运行内事件序号',
	event VARCHAR(32) NOT NULL COMMENT '事件名',
	data JSON COMMENT '事件数据（JSON）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_run_event_seq UNIQUE (run_id, seq)
)COMMENT='对话运行事件';

CREATE INDEX ix_oh_chat_run_event_run_id ON oh_chat_run_event (run_id);

CREATE INDEX ix_run_event_run_seq ON oh_chat_run_event (run_id, seq);

CREATE TABLE oh_pipeline_checkpoint (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	run_id INTEGER NOT NULL COMMENT '运行 ID（oh_pipeline_run.id）',
	seq INTEGER NOT NULL COMMENT '运行内快照序号',
	kind VARCHAR(32) NOT NULL COMMENT '快照边界类型',
	state_json JSON NOT NULL COMMENT '执行状态快照（JSON）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_pipeline_checkpoint_seq UNIQUE (run_id, seq)
)COMMENT='流水线执行状态快照';

CREATE INDEX ix_oh_pipeline_checkpoint_run_id ON oh_pipeline_checkpoint (run_id);

CREATE INDEX ix_pipeline_checkpoint_run_seq ON oh_pipeline_checkpoint (run_id, seq);

CREATE TABLE oh_email_audit (
	id BIGINT NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	sender VARCHAR(255) NOT NULL COMMENT '发信邮箱',
	recipient VARCHAR(512) NOT NULL COMMENT '收件人(逗号分隔)',
	subject VARCHAR(255) NOT NULL COMMENT '主题',
	body TEXT NOT NULL COMMENT '邮件内容',
	template_id VARCHAR(64) COMMENT 'ticket_payment_reminder/ticket_login_expired/ticket_grab_failed/budget_alert/test',
	source VARCHAR(20) NOT NULL COMMENT 'system / manual',
	triggered_by VARCHAR(64) COMMENT 'manual 时=API Key id 或用户标识；system 为 NULL',
	status VARCHAR(20) NOT NULL COMMENT 'pending/success/failed/skipped',
	error TEXT COMMENT '失败原因',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	sent_at DATETIME COMMENT '发送成功时间',
	PRIMARY KEY (id)
)COMMENT='邮件发送审计';

CREATE INDEX idx_email_audit_created ON oh_email_audit (created_at);

CREATE TABLE oh_end_user (
	id VARCHAR(36) NOT NULL COMMENT '用户 ID：内部 u_ + 32hex / 外部 x_ + 32hex',
	external_ref VARCHAR(64) COMMENT '业务方 user_id 原文（内部用户为空）',
	api_key_id VARCHAR(36) COMMENT '映射作用域 API Key（内部用户为空）',
	basic_info JSON COMMENT '基本信息（JSON）',
	profile VARCHAR(2048) NOT NULL COMMENT '用户画像',
	deleted_at DATETIME NULL COMMENT '逻辑删除时间（账号注销后保留墓碑）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_end_user_external_ref UNIQUE (api_key_id, external_ref)
)COMMENT='会话用户（终端用户）';

CREATE INDEX ix_end_user_external_ref ON oh_end_user (external_ref);

CREATE TABLE oh_end_user_account (
	user_id VARCHAR(36) NOT NULL COMMENT '用户 ID（同 oh_end_user.id）',
	nickname VARCHAR(64) NOT NULL DEFAULT '' COMMENT '昵称',
	email VARCHAR(320) NULL COMMENT '邮箱（小写归一化）',
	email_verified_at DATETIME NULL COMMENT '邮箱验证时间',
	phone VARCHAR(20) NULL COMMENT '手机号（预留）',
	password_hash VARCHAR(255) NOT NULL DEFAULT '' COMMENT '密码哈希（bcrypt）',
	status VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT '账号状态 active/disabled/cancelled',
	cancelled_at DATETIME NULL COMMENT '账号注销时间（UTC）',
	failed_login_attempts INTEGER NOT NULL DEFAULT 0 COMMENT '连续登录失败次数',
	locked_until DATETIME NULL COMMENT '登录锁定截止时间',
	password_changed_at DATETIME NULL COMMENT '最近改密/重置时间',
	last_login_at DATETIME NULL COMMENT '最近登录时间',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (user_id),
	UNIQUE (email),
	UNIQUE (phone),
	FOREIGN KEY(user_id) REFERENCES oh_end_user (id) ON DELETE CASCADE
);
CREATE INDEX ix_end_user_account_phone ON oh_end_user_account (phone);

CREATE TABLE oh_end_user_cancellation (
	id VARCHAR(36) NOT NULL COMMENT '注销记录 ID',
	user_id VARCHAR(36) NOT NULL COMMENT '被注销用户 ID',
	original_email VARCHAR(320) NOT NULL COMMENT '注销前规范化的原邮箱',
	cancel_date VARCHAR(8) NOT NULL COMMENT '注销自然日（Asia/Shanghai YYYYMMDD）',
	cancelled_at DATETIME NOT NULL COMMENT '注销时间（UTC）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	UNIQUE (user_id),
	CONSTRAINT uq_cancel_email_day UNIQUE (original_email, cancel_date),
	FOREIGN KEY(user_id) REFERENCES oh_end_user (id) ON DELETE CASCADE
);
CREATE INDEX ix_cancel_email ON oh_end_user_cancellation (original_email);
CREATE INDEX ix_cancel_date ON oh_end_user_cancellation (cancel_date);

CREATE TABLE oh_end_user_token (
	id VARCHAR(36) NOT NULL COMMENT '主键 ID',
	user_id VARCHAR(36) NOT NULL COMMENT '用户 ID',
	client VARCHAR(16) NOT NULL DEFAULT '' COMMENT '登录端 app/workstation',
	token_hash VARCHAR(64) NOT NULL COMMENT 'token 的 SHA-256 哈希',
	family_id VARCHAR(36) NOT NULL COMMENT '刷新链 ID',
	family_started_at DATETIME NOT NULL COMMENT '刷新链起始时间',
	expires_at DATETIME NOT NULL COMMENT '过期时间',
	revoked_at DATETIME NULL COMMENT '吊销时间',
	last_refreshed_at DATETIME NULL COMMENT '最近刷新时间',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	PRIMARY KEY (id),
	UNIQUE (token_hash),
	FOREIGN KEY(user_id) REFERENCES oh_end_user (id) ON DELETE CASCADE
);
CREATE INDEX ix_end_user_token_user ON oh_end_user_token (user_id);
CREATE INDEX ix_end_user_token_family ON oh_end_user_token (family_id);

CREATE TABLE oh_email_verification_code (
	id VARCHAR(36) NOT NULL COMMENT '主键 ID',
	email VARCHAR(320) NOT NULL COMMENT '邮箱（小写归一化）',
	scene VARCHAR(32) NOT NULL COMMENT '场景 register/reset_password',
	code_hash VARCHAR(64) NOT NULL COMMENT '验证码 SHA-256 哈希',
	expires_at DATETIME NOT NULL COMMENT '过期时间',
	consumed_at DATETIME NULL COMMENT '消费时间',
	attempts INTEGER NOT NULL DEFAULT 0 COMMENT '校验尝试次数',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	PRIMARY KEY (id)
);
CREATE INDEX ix_email_code_email_scene ON oh_email_verification_code (email, scene, created_at);

CREATE TABLE oh_knowledge_base (
	id VARCHAR(36) NOT NULL COMMENT '知识库 ID',
	name VARCHAR(80) NOT NULL COMMENT '知识库名称（唯一）',
	description VARCHAR(500) NOT NULL COMMENT '描述',
	tool_id VARCHAR(40) NOT NULL COMMENT 'MCP 工具 ID',
	index_uid VARCHAR(80) NOT NULL COMMENT 'Meili 索引名',
	embedding_provider_key VARCHAR(64) NOT NULL COMMENT '主向量模型键（空=回退全局默认）',
	embedding_model_name VARCHAR(128) NOT NULL COMMENT '主向量厂商模型 ID',
	embedding_modality VARCHAR(16) NOT NULL COMMENT '主向量模态：空=text / text / image / multimodal',
	embedding_dim INTEGER NOT NULL COMMENT '主向量维度，0=未初始化',
	secondary_embedding_provider_key VARCHAR(64) NOT NULL COMMENT '副向量模型键（仅文字/图片互补）',
	secondary_embedding_model_name VARCHAR(128) NOT NULL COMMENT '副向量厂商模型 ID',
	secondary_embedding_modality VARCHAR(16) NOT NULL COMMENT '副向量模态：text / image',
	secondary_embedding_dim INTEGER NOT NULL COMMENT '副向量维度，0=未初始化',
	rerank_provider_key VARCHAR(64) NOT NULL COMMENT '重排序模型键，空=不启用',
	rerank_model_name VARCHAR(128) NOT NULL COMMENT '重排序模型 ID 快照',
	llm_provider_key VARCHAR(64) NOT NULL COMMENT '智能回答 LLM 模型键，空=不启用',
	llm_model_name VARCHAR(128) NOT NULL COMMENT '智能回答 LLM 模型 ID 快照',
	chunk_llm_provider_key VARCHAR(64) NOT NULL COMMENT '智能拆分 LLM 模型键，空=不启用',
	chunk_llm_model_name VARCHAR(128) NOT NULL COMMENT '智能拆分 LLM 模型 ID 快照',
	file_count INTEGER NOT NULL COMMENT '已入库文件数',
	chunk_count INTEGER NOT NULL COMMENT '已入库切片数',
	top_k INTEGER NOT NULL COMMENT '检索返回片段数默认值（1-10）',
	semantic_ratio FLOAT NOT NULL COMMENT '混合检索语义权重（0-1，越大越偏语义）',
	reindex_status VARCHAR(16) NOT NULL COMMENT '重建索引状态：空=空闲 / processing / failed',
	reindex_error VARCHAR(500) NOT NULL COMMENT '上次重建失败原因',
	is_active BOOL NOT NULL COMMENT '是否启用',
	mcp_exposed BOOL NOT NULL COMMENT '是否暴露为 MCP 工具',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	UNIQUE (name),
	UNIQUE (tool_id),
	UNIQUE (index_uid)
)COMMENT='知识库：一个知识库对应一个 Meilisearch 索引与一个 MCP 工具';

CREATE TABLE oh_llm_binding (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	call_point VARCHAR(80) NOT NULL COMMENT '调用点标识',
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID，空表示全局',
	provider_key VARCHAR(64) NOT NULL COMMENT '目标模型键',
	model_name VARCHAR(128) NOT NULL COMMENT '模型 ID',
	temperature FLOAT COMMENT '采样温度，空表示使用默认',
	extra_body JSON COMMENT '附加请求体（JSON）',
	reasoning_level VARCHAR(16) NOT NULL COMMENT '思考强度覆盖：空=继承模型默认 / off / low / medium / high',
	is_active BOOL NOT NULL COMMENT '是否启用',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_llm_binding_call_scenario UNIQUE (call_point, scenario_id)
)COMMENT='调用点到模型的路由绑定（可按场景/插件细化）';

CREATE INDEX ix_llm_binding_scenario ON oh_llm_binding (scenario_id);

CREATE INDEX ix_oh_llm_binding_provider_key ON oh_llm_binding (provider_key);

CREATE TABLE oh_llm_provider (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	provider_key VARCHAR(64) NOT NULL COMMENT '模型键（路由绑定引用，唯一）',
	display_name VARCHAR(80) NOT NULL COMMENT '展示名称',
	provider_type VARCHAR(32) NOT NULL COMMENT '接入协议类型：openai_compatible / anthropic_compatible',
	base_url VARCHAR(512) NOT NULL COMMENT '接口地址',
	model_name VARCHAR(128) NOT NULL COMMENT '厂商侧模型 ID',
	api_key_cipher TEXT NOT NULL COMMENT '加密后的 API Key',
	api_key_hint VARCHAR(64) NOT NULL COMMENT 'API Key 掩码提示',
	extra_body JSON COMMENT '附加请求体（JSON）',
	fixed_temperature FLOAT COMMENT '固定采样温度，空=跟随调用方',
	verified BOOL NOT NULL COMMENT '是否通过连通性校验',
	last_verified_at DATETIME COMMENT '最近校验时间',
	last_latency_ms INTEGER NOT NULL COMMENT '最近调用延迟（毫秒）',
	last_error VARCHAR(500) NOT NULL COMMENT '最近错误信息',
	is_active BOOL NOT NULL COMMENT '是否启用',
	relay_enabled BOOL NOT NULL COMMENT '是否允许通过 /v1 模型转发',
	remark VARCHAR(255) NOT NULL COMMENT '备注',
	model_type VARCHAR(16) NOT NULL COMMENT '模型类型：task=文字 / embedding=向量 / specialized=专用',
	model_task VARCHAR(32) NOT NULL COMMENT '专用任务：rerank/tool_select/decision/tts/stt/text_to_image/text_to_video',
	specialized_protocol VARCHAR(32) NOT NULL COMMENT '专用任务协议：rerank=generic/dashscope / text_to_image=openai/dashscope',
	embedding_modality VARCHAR(16) NOT NULL COMMENT '向量模态：空=text / text / image / multimodal',
	embedding_protocol VARCHAR(16) NOT NULL COMMENT '向量协议：空=openai / openai / dashscope',
	embedding_dim INTEGER NOT NULL COMMENT '向量维度（仅 embedding 类型）',
	context_window_tokens INTEGER NOT NULL COMMENT '上下文窗口（token），0=未知',
	max_output_tokens INTEGER NOT NULL COMMENT '单次最大输出（token），0=跟随厂商默认',
	reasoning_supported BOOL NOT NULL COMMENT '是否允许调节思考强度',
	reasoning_default VARCHAR(16) NOT NULL COMMENT '默认思考强度：空=不可调节 / off / low / medium / high',
	reasoning_param_style VARCHAR(24) NOT NULL COMMENT '思考参数形态覆盖，空=按厂商自动推断',
	input_price_micro BIGINT NOT NULL COMMENT '输入单价（微元/百万 token）',
	output_price_micro BIGINT NOT NULL COMMENT '输出单价（微元/百万 token）',
	vision_supported BOOL NOT NULL COMMENT '是否支持 OpenAI 兼容 image_url 多模态输入',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	UNIQUE (provider_key)
)COMMENT='已绑定模型：端点、模型标识与加密 API Key';

CREATE TABLE oh_llm_usage_event (
	id BIGINT NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	request_id VARCHAR(32) NOT NULL COMMENT '请求 ID',
	agent_id VARCHAR(36) NOT NULL COMMENT '智能体 ID',
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID',
	session_id VARCHAR(36) NOT NULL COMMENT '会话 ID',
	external_user_id VARCHAR(80) NOT NULL COMMENT '外部用户标识',
	end_user_id VARCHAR(36) NOT NULL COMMENT '终端用户 ID（稳定标识，跨密钥重置不变）',
	api_key_id VARCHAR(36) NOT NULL COMMENT 'API Key ID',
	call_point VARCHAR(40) NOT NULL COMMENT '调用点',
	plugin_id VARCHAR(80) NOT NULL COMMENT '插件 ID',
	provider_key VARCHAR(64) NOT NULL COMMENT '模型键',
	model_name VARCHAR(128) NOT NULL COMMENT '模型 ID',
	vendor VARCHAR(16) NOT NULL COMMENT '厂商标识',
	pricing_band VARCHAR(16) NOT NULL COMMENT '计价时段（peak/off_peak）',
	input_tokens INTEGER NOT NULL COMMENT '输入 token 数',
	output_tokens INTEGER NOT NULL COMMENT '输出 token 数',
	cache_read_tokens INTEGER NOT NULL COMMENT '缓存读取 token 数',
	cache_creation_tokens INTEGER NOT NULL COMMENT '缓存写入 token 数',
	reasoning_tokens INTEGER NOT NULL COMMENT '推理 token 数',
	total_tokens INTEGER NOT NULL COMMENT '总 token 数',
	input_price_micro BIGINT NOT NULL COMMENT '输入单价（微元/百万 token）',
	output_price_micro BIGINT NOT NULL COMMENT '输出单价（微元/百万 token）',
	cache_hit_price_micro BIGINT NOT NULL COMMENT '缓存命中输入单价（微元/百万 token）',
	amount_micro BIGINT NOT NULL COMMENT '费用（微元）',
	currency VARCHAR(8) NOT NULL COMMENT '币种',
	usage_missing BOOL NOT NULL COMMENT '是否缺失用量信息',
	via_fallback BOOL NOT NULL COMMENT '是否走了回退模型',
	stream BOOL NOT NULL COMMENT '是否流式调用',
	status VARCHAR(16) NOT NULL COMMENT '调用状态',
	error VARCHAR(500) NOT NULL COMMENT '错误信息',
	latency_ms INTEGER NOT NULL COMMENT '调用延迟（毫秒）',
	occurred_at DATETIME NOT NULL COMMENT '调用发生时间',
	stat_date DATE NOT NULL COMMENT '统计日期',
	week_start DATE NOT NULL COMMENT '统计周起始日',
	stat_month VARCHAR(7) NOT NULL COMMENT '统计月份（YYYY-MM）',
	created_at DATETIME NOT NULL COMMENT '记录创建时间',
	PRIMARY KEY (id)
)COMMENT='LLM 调用用量明细，一次真实调用一行';

CREATE INDEX ix_usage_event_agent_date ON oh_llm_usage_event (agent_id, stat_date);

CREATE INDEX ix_usage_event_api_key_date ON oh_llm_usage_event (api_key_id, stat_date);

CREATE INDEX ix_usage_event_call_point_date ON oh_llm_usage_event (call_point, stat_date);

CREATE INDEX ix_usage_event_request_id ON oh_llm_usage_event (request_id);

CREATE INDEX ix_usage_event_scenario_date ON oh_llm_usage_event (scenario_id, stat_date);

CREATE INDEX ix_usage_event_session_time ON oh_llm_usage_event (session_id, occurred_at);

CREATE INDEX ix_usage_event_stat_date ON oh_llm_usage_event (stat_date);

CREATE INDEX ix_usage_event_stat_month ON oh_llm_usage_event (stat_month);

CREATE INDEX ix_usage_event_user_date ON oh_llm_usage_event (external_user_id, stat_date);

CREATE INDEX ix_usage_event_end_user_date ON oh_llm_usage_event (end_user_id, stat_date);

CREATE INDEX ix_usage_event_week_start ON oh_llm_usage_event (week_start);

CREATE TABLE oh_mcp_server (
	id VARCHAR(36) NOT NULL COMMENT '服务 ID',
	name VARCHAR(80) NOT NULL COMMENT '服务名称（唯一）',
	display_name VARCHAR(80) NOT NULL COMMENT '备注名（仅展示，留空用服务名）',
	tool_slug VARCHAR(8) NOT NULL COMMENT '工具标识前缀片段（稳定，不随改名变化）',
	description VARCHAR(500) NOT NULL COMMENT '描述',
	base_url VARCHAR(512) NOT NULL COMMENT 'MCP 端点地址',
	transport VARCHAR(16) NOT NULL COMMENT '传输协议：streamable_http/sse',
	headers_cipher TEXT NOT NULL COMMENT '加密后的自定义请求头 JSON',
	headers_hint VARCHAR(200) NOT NULL COMMENT '请求头掩码提示（不含明文）',
	auth_type VARCHAR(16) NOT NULL COMMENT '认证方式：空=静态头/无，oauth=MCP OAuth',
	oauth_client_id VARCHAR(128) NOT NULL COMMENT 'OAuth 动态注册得到的 client_id',
	oauth_state_hash VARCHAR(64) NOT NULL COMMENT '进行中授权 state 的 sha256（单次消费）',
	oauth_pending_cipher TEXT NOT NULL COMMENT '加密后的进行中授权参数 JSON',
	oauth_token_cipher TEXT NOT NULL COMMENT '加密后的 OAuth token JSON',
	tool_count INTEGER NOT NULL COMMENT '最近一次探测到的工具数',
	last_sync_at DATETIME COMMENT '最近同步时间',
	last_error VARCHAR(500) NOT NULL COMMENT '最近同步/调用失败原因',
	is_active BOOL NOT NULL COMMENT '是否启用',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	UNIQUE (name),
	UNIQUE (tool_slug)
)COMMENT='外部 MCP 服务：远程 Streamable HTTP / SSE 端点';

CREATE TABLE oh_mcp_tool_config (
	tool_id VARCHAR(96) NOT NULL COMMENT '工具 ID',
	values_cipher TEXT NOT NULL COMMENT '加密后的配置 JSON',
	values_hint VARCHAR(500) NOT NULL COMMENT '配置掩码提示（不含明文）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (tool_id)
)COMMENT='MCP 工具运行配置（密钥等，加密存储）';

CREATE TABLE oh_mcp_tool_result_mode (
	tool_id VARCHAR(96) NOT NULL COMMENT '工具 ID',
	result_mode VARCHAR(16) NOT NULL COMMENT '结果模式：reference / passthrough',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (tool_id)
)COMMENT='MCP 工具结果模式的后台覆盖设置';


CREATE TABLE oh_mcp_tool_tag (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	tool_id VARCHAR(80) NOT NULL COMMENT '工具 ID',
	tag VARCHAR(40) NOT NULL COMMENT '标签',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_mcp_tool_tag UNIQUE (tool_id, tag)
)COMMENT='MCP 工具的人工标签';

CREATE INDEX ix_mcp_tool_tag_tag ON oh_mcp_tool_tag (tag);

CREATE TABLE oh_pipeline_run (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	public_id VARCHAR(32) NOT NULL COMMENT '对外 run ID',
	session_id VARCHAR(36) NOT NULL COMMENT '会话 ID',
	message_id INTEGER COMMENT '关联消息 ID',
	user_message_id INTEGER COMMENT '关联用户消息 ID',
	scenario_id VARCHAR(36) COMMENT '场景 ID',
	pipeline VARCHAR(60) NOT NULL COMMENT '流水线名称',
	action VARCHAR(30) NOT NULL COMMENT '最终动作',
	status VARCHAR(16) NOT NULL COMMENT '执行状态（running/done/error/aborted）' DEFAULT 'done',
	error VARCHAR(500) NOT NULL COMMENT '失败信息',
	request_id VARCHAR(64) NOT NULL COMMENT '请求 ID',
	duration_ms INTEGER NOT NULL COMMENT '耗时（毫秒）',
	trace_id VARCHAR(64) NOT NULL COMMENT 'Langfuse trace ID',
	route_trace JSON COMMENT '路由轨迹（JSON 数组）',
	started_at DATETIME COMMENT '开始时间',
	finished_at DATETIME COMMENT '结束时间',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	PRIMARY KEY (id),
	UNIQUE (public_id)
)COMMENT='流水线执行记录';

CREATE INDEX ix_pipeline_run_session ON oh_pipeline_run (session_id, id);

CREATE TABLE oh_scheduled_task (
	id VARCHAR(36) NOT NULL,
	end_user_id VARCHAR(36) NOT NULL,
	api_key_id VARCHAR(36) NOT NULL,
	creator_end_user_id VARCHAR(36) NOT NULL,
	agent_id VARCHAR(36) NOT NULL,
	scenario_id VARCHAR(36) NOT NULL,
	name VARCHAR(120) NOT NULL,
	task_type VARCHAR(16) NOT NULL,
	instruction TEXT NOT NULL,
	inspection_checks_json JSON,
	repeat_type VARCHAR(16) NOT NULL,
	repeat_params_json JSON NOT NULL,
	timezone VARCHAR(64) NOT NULL,
	valid_until DATETIME,
	email_enabled BOOL NOT NULL,
	email_to VARCHAR(320) NOT NULL,
	status VARCHAR(16) NOT NULL,
	next_run_at DATETIME,
	last_run_at DATETIME,
	version INTEGER NOT NULL,
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id)
)COMMENT='终端用户定时任务';

CREATE INDEX ix_scheduled_task_due ON oh_scheduled_task (end_user_id, status, next_run_at);

CREATE INDEX ix_scheduled_task_user_type ON oh_scheduled_task (end_user_id, task_type);

CREATE TABLE oh_scheduled_task_draft (
	id VARCHAR(36) NOT NULL,
	end_user_id VARCHAR(36) NOT NULL,
	api_key_id VARCHAR(36) NOT NULL,
	agent_id VARCHAR(36) NOT NULL,
	scenario_id VARCHAR(36) NOT NULL,
	source_session_id VARCHAR(36) NOT NULL,
	payload_json JSON NOT NULL,
	payload_hash VARCHAR(64) NOT NULL,
	created_message_id INTEGER,
	status VARCHAR(16) NOT NULL,
	expires_at DATETIME NOT NULL,
	consumed_task_id VARCHAR(36),
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id)
)COMMENT='定时任务确认草稿';

CREATE INDEX ix_scheduled_draft_owner ON oh_scheduled_task_draft (end_user_id, status, expires_at);

CREATE TABLE oh_scheduled_task_event (
	id BIGINT NOT NULL AUTO_INCREMENT,
	end_user_id VARCHAR(36) NOT NULL,
	task_id VARCHAR(36) NOT NULL,
	result_id VARCHAR(36) NOT NULL,
	event_type VARCHAR(32) NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
)COMMENT='定时任务结果 SSE 事件';

CREATE INDEX ix_scheduled_event_result ON oh_scheduled_task_event (result_id);

CREATE INDEX ix_scheduled_event_user_id ON oh_scheduled_task_event (end_user_id, id);

CREATE TABLE oh_scheduled_task_result (
	id VARCHAR(36) NOT NULL,
	task_id VARCHAR(36) NOT NULL,
	end_user_id VARCHAR(36) NOT NULL,
	scheduled_for DATETIME NOT NULL,
	task_name VARCHAR(120) NOT NULL,
	task_type VARCHAR(16) NOT NULL,
	instruction TEXT NOT NULL,
	inspection_checks_json JSON,
	agent_id VARCHAR(36) NOT NULL,
	agent_name VARCHAR(80) NOT NULL,
	scenario_id VARCHAR(36) NOT NULL,
	scenario_name VARCHAR(80) NOT NULL,
	status VARCHAR(16) NOT NULL,
	started_at DATETIME,
	finished_at DATETIME,
	model VARCHAR(128),
	trace_id VARCHAR(64) NOT NULL,
	route_trace_json JSON,
	result_text TEXT NOT NULL,
	structured_result_json JSON,
	error TEXT NOT NULL,
	email_status VARCHAR(16) NOT NULL,
	email_error TEXT NOT NULL,
	email_audit_id BIGINT,
	read_at DATETIME,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_scheduled_result_schedule UNIQUE (task_id, scheduled_for)
)COMMENT='定时任务执行结果';

CREATE INDEX ix_scheduled_result_user_read ON oh_scheduled_task_result (end_user_id, read_at);

CREATE INDEX ix_scheduled_result_user_task ON oh_scheduled_task_result (end_user_id, task_id, created_at);

CREATE TABLE oh_skill (
	id VARCHAR(36) NOT NULL COMMENT '技能 ID（UUID）',
	name VARCHAR(80) NOT NULL COMMENT '技能名称（唯一）',
	description VARCHAR(500) NOT NULL COMMENT '技能描述',
	content TEXT NOT NULL COMMENT '指令内容',
	input_schema JSON COMMENT '入参结构（JSON Schema）',
	is_active BOOL NOT NULL COMMENT '是否启用',
	slug VARCHAR(64) COMMENT '技能包标识（取自 SKILL.md name）',
	display_name VARCHAR(128) COMMENT '技能名（展示名，唯一）',
	version VARCHAR(32) NOT NULL COMMENT '技能包版本',
	oss_key VARCHAR(512) NOT NULL COMMENT '技能包 zip 在 OSS 的对象 key',
	sha256 VARCHAR(64) NOT NULL COMMENT '技能包 sha256',
	size_bytes INTEGER NOT NULL COMMENT '技能包字节数',
	file_name VARCHAR(255) NOT NULL COMMENT '上传时的原始文件名',
	status VARCHAR(16) NOT NULL COMMENT '校验状态：pending/ready/failed',
	status_error VARCHAR(500) NOT NULL COMMENT '校验失败原因',
	pending_update JSON COMMENT '待校验的更新包信息',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	UNIQUE (name),
	UNIQUE (slug),
	UNIQUE (display_name)
)COMMENT='技能：可复用指令块 / 可分发技能包';

CREATE TABLE oh_token_alert (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	budget_id INTEGER NOT NULL COMMENT '所属预算 ID',
	period_key VARCHAR(16) NOT NULL COMMENT '周期标识',
	metric VARCHAR(16) NOT NULL DEFAULT 'amount' COMMENT '计量单位（amount 金额 / tokens）',
	used_micro BIGINT NOT NULL COMMENT '已用金额（微元，metric=amount 时生效）',
	limit_micro BIGINT NOT NULL COMMENT '预算上限（微元，metric=amount 时生效）',
	used_tokens BIGINT NOT NULL DEFAULT 0 COMMENT '已用 token 数（metric=tokens 时生效）',
	limit_tokens BIGINT NOT NULL DEFAULT 0 COMMENT '预算上限（token 数，metric=tokens 时生效）',
	recipients VARCHAR(500) NOT NULL COMMENT '收件人（逗号分隔）',
	send_status VARCHAR(16) NOT NULL COMMENT '发送状态',
	send_error VARCHAR(500) NOT NULL COMMENT '发送错误信息',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	sent_at DATETIME COMMENT '发送时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_token_alert_period UNIQUE (budget_id, period_key)
)COMMENT='预算超限告警记录';

CREATE INDEX ix_token_alert_budget ON oh_token_alert (budget_id);

CREATE TABLE oh_token_budget (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	scope VARCHAR(16) NOT NULL COMMENT '预算范围（global/agent/scenario/relay）',
	agent_id VARCHAR(36) NOT NULL COMMENT '智能体 ID',
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID',
	period VARCHAR(8) NOT NULL COMMENT '预算周期（daily/weekly/monthly）',
	metric VARCHAR(16) NOT NULL DEFAULT 'amount' COMMENT '计量单位（amount 金额 / tokens）',
	limit_micro BIGINT NOT NULL COMMENT '预算上限（微元，metric=amount 时生效）',
	limit_tokens BIGINT NOT NULL DEFAULT 0 COMMENT '预算上限（token 数，metric=tokens 时生效）',
	notify_emails VARCHAR(500) NOT NULL COMMENT '告警收件邮箱（逗号分隔）',
	is_active BOOL NOT NULL COMMENT '是否启用',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_token_budget_scope UNIQUE (scope, agent_id, scenario_id, period)
)COMMENT='token 用量预算';

CREATE TABLE oh_trace_score (
	id BIGINT NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	trace_id VARCHAR(64) NOT NULL COMMENT 'Langfuse trace ID（未接入时为空）',
	request_id VARCHAR(32) NOT NULL COMMENT '请求 ID',
	session_id VARCHAR(36) NOT NULL COMMENT '会话 ID',
	message_id INTEGER COMMENT '首条回复消息 ID',
	agent_id VARCHAR(36) NOT NULL COMMENT '智能体 ID',
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID',
	pipeline VARCHAR(60) NOT NULL COMMENT '流水线名称',
	status VARCHAR(32) NOT NULL COMMENT 'ok/partial/stalled/failed/timeout/replan_exhausted/manual/cannot_complete',
	score INTEGER NOT NULL COMMENT '总分 0-100',
	outcome_score INTEGER NOT NULL COMMENT '执行结果分',
	retry_score INTEGER NOT NULL COMMENT '重试/重规划分',
	latency_score INTEGER NOT NULL COMMENT '时长分',
	review_score INTEGER NOT NULL COMMENT '审查结论分',
	replan_count INTEGER NOT NULL COMMENT '重规划次数',
	step_total INTEGER NOT NULL COMMENT '计划步骤总数',
	step_success INTEGER NOT NULL COMMENT '成功步骤数',
	step_failed INTEGER NOT NULL COMMENT '失败步骤数',
	duration_ms INTEGER NOT NULL COMMENT '整轮耗时（毫秒）',
	entry_summary VARCHAR(500) NOT NULL COMMENT '进入评分原因摘要',
	failed_step_ids JSON COMMENT '失败步骤 ID 列表',
	reviewer_verdict JSON COMMENT '审查结论摘要（issues[].code/step_id/detail）',
	replan_history JSON COMMENT '每轮重规划摘要（round/issue_codes/replan_hint）',
	created_at DATETIME NOT NULL COMMENT '记录时间',
	PRIMARY KEY (id)
)COMMENT='Agent 流程 trace 评分（仅高价值记录）';

CREATE INDEX ix_trace_score_agent_created ON oh_trace_score (agent_id, created_at);

CREATE INDEX ix_trace_score_created ON oh_trace_score (created_at);

CREATE INDEX ix_trace_score_scenario_created ON oh_trace_score (scenario_id, created_at);

CREATE INDEX ix_trace_score_status_created ON oh_trace_score (status, created_at);

CREATE INDEX ix_trace_score_trace ON oh_trace_score (trace_id);

CREATE TABLE oh_vault (
	id VARCHAR(26) NOT NULL COMMENT 'ULID',
	owner_id VARCHAR(36) COMMENT 'oh_end_user.id，空=系统级',
	api_key_id VARCHAR(36) COMMENT '创建作用域 API Key',
	sort VARCHAR(16) NOT NULL COMMENT 'IDCARD/PHONENUM',
	ciphertext TEXT NOT NULL COMMENT 'v1.<base64url(nonce||ciphertext||tag)>',
	fingerprint VARCHAR(64) NOT NULL COMMENT 'HMAC-SHA256 去重指纹',
	mask VARCHAR(64) NOT NULL COMMENT '展示掩码',
	status VARCHAR(16) NOT NULL DEFAULT 'active',
	source_kind VARCHAR(16) NOT NULL COMMENT 'user_input/tool_output/card/reply' DEFAULT '',
	reveal_count BIGINT NOT NULL DEFAULT '0',
	last_revealed_at DATETIME,
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_vault_owner_sort_fp UNIQUE (owner_id, sort, fingerprint)
)COMMENT='敏感信息保管库';

CREATE INDEX ix_vault_owner ON oh_vault (owner_id, sort);

CREATE TABLE oh_vendor_balance_snapshot (
	id BIGINT NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	vendor VARCHAR(16) NOT NULL COMMENT '厂商标识',
	account_key VARCHAR(64) NOT NULL COMMENT '账户哈希',
	provider_key VARCHAR(64) NOT NULL COMMENT '账户代表模型键',
	currency VARCHAR(8) NOT NULL COMMENT '币种',
	total_micro BIGINT NOT NULL COMMENT '总余额（微元）',
	granted_micro BIGINT NOT NULL COMMENT '赠金余额（微元）',
	topped_up_micro BIGINT NOT NULL COMMENT '充值余额（微元）',
	is_available BOOL NOT NULL COMMENT '账户是否可用',
	captured_at DATETIME NOT NULL COMMENT '采集时间（UTC，按分钟截断）',
	stat_date DATE NOT NULL COMMENT '统计日期',
	created_at DATETIME NOT NULL COMMENT '记录创建时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_vendor_balance_snapshot UNIQUE (account_key, currency, captured_at)
)COMMENT='厂商账户余额快照';

CREATE INDEX ix_vendor_balance_account_time ON oh_vendor_balance_snapshot (account_key, captured_at);

CREATE INDEX ix_vendor_balance_stat_date ON oh_vendor_balance_snapshot (stat_date);

CREATE TABLE oh_vendor_balance_state (
	provider_key VARCHAR(64) NOT NULL COMMENT '模型键',
	vendor VARCHAR(16) NOT NULL COMMENT '厂商标识',
	account_key VARCHAR(64) NOT NULL COMMENT '账户哈希',
	status VARCHAR(16) NOT NULL COMMENT '同步状态',
	is_available BOOL COMMENT '账户是否可用',
	last_attempt_at DATETIME COMMENT '最近尝试时间',
	last_success_at DATETIME COMMENT '最近成功时间',
	last_error VARCHAR(500) NOT NULL COMMENT '最近错误',
	consecutive_failures INTEGER NOT NULL COMMENT '连续失败次数',
	next_attempt_at DATETIME COMMENT '下次允许尝试时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (provider_key)
)COMMENT='厂商余额同步状态';

CREATE INDEX ix_vendor_balance_state_account ON oh_vendor_balance_state (account_key);

CREATE TABLE oh_admin_agent_scope (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	user_id INTEGER NOT NULL COMMENT '管理员 ID',
	agent_id VARCHAR(36) NOT NULL COMMENT 'Agent ID',
	PRIMARY KEY (id),
	CONSTRAINT uq_admin_agent_scope UNIQUE (user_id, agent_id),
	FOREIGN KEY(user_id) REFERENCES oh_admin_user (id) ON DELETE CASCADE,
	FOREIGN KEY(agent_id) REFERENCES oh_agent (id) ON DELETE CASCADE
)COMMENT='管理员可访问 Agent 范围';

CREATE INDEX ix_admin_agent_scope_agent ON oh_admin_agent_scope (agent_id);

CREATE TABLE oh_admin_user_permission (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	user_id INTEGER NOT NULL COMMENT '管理员 ID',
	permission_key VARCHAR(64) NOT NULL COMMENT '权限点 key',
	PRIMARY KEY (id),
	CONSTRAINT uq_admin_user_permission UNIQUE (user_id, permission_key),
	FOREIGN KEY(user_id) REFERENCES oh_admin_user (id) ON DELETE CASCADE
)COMMENT='管理员权限点';

CREATE TABLE oh_agent_scenario (
	id VARCHAR(36) NOT NULL COMMENT '场景 ID（UUID）',
	agent_id VARCHAR(36) NOT NULL COMMENT '所属智能体 ID',
	name VARCHAR(80) NOT NULL COMMENT '场景名称',
	description VARCHAR(500) NOT NULL COMMENT '场景描述',
	system_prompt TEXT NOT NULL COMMENT '场景系统提示词',
	welcome_message TEXT NOT NULL COMMENT '欢迎语',
	is_active BOOL NOT NULL COMMENT '是否启用',
	extra JSON COMMENT '扩展配置（JSON）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	FOREIGN KEY(agent_id) REFERENCES oh_agent (id) ON DELETE CASCADE
)COMMENT='智能体场景：工具、技能、流水线插件的绑定单元';

CREATE TABLE oh_enterprise (
	id VARCHAR(36) NOT NULL COMMENT '企业 ID：ent_ + 32hex',
	api_key_id VARCHAR(36) COMMENT '租户作用域 API Key（内部为空）',
	external_ref VARCHAR(64) COMMENT '业务方企业 ID 原文',
	name VARCHAR(120) NOT NULL COMMENT '企业名称',
	industry VARCHAR(120) NOT NULL DEFAULT '' COMMENT '行业',
	scale VARCHAR(64) NOT NULL DEFAULT '' COMMENT '规模',
	location VARCHAR(200) NOT NULL DEFAULT '' COMMENT '所在地',
	website VARCHAR(300) NOT NULL DEFAULT '' COMMENT '官网',
	description VARCHAR(2000) NOT NULL DEFAULT '' COMMENT '简介',
	extra JSON COMMENT '扩展信息（JSON）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_enterprise_external_ref UNIQUE (api_key_id, external_ref)
)COMMENT='企业客户（组织）';

CREATE INDEX ix_enterprise_api_key_name ON oh_enterprise (api_key_id, name);

CREATE TABLE oh_end_user_enterprise (
	id VARCHAR(36) NOT NULL COMMENT '绑定 ID',
	user_id VARCHAR(36) NOT NULL COMMENT '联系人（终端用户）ID',
	enterprise_id VARCHAR(36) NOT NULL COMMENT '企业 ID',
	role VARCHAR(64) NOT NULL DEFAULT '' COMMENT '该企业内的角色/职位（自由文本）',
	department VARCHAR(64) NOT NULL DEFAULT '' COMMENT '该企业内的部门',
	contact_info JSON COMMENT '该企业下的工作联系方式等（JSON）',
	is_primary BOOL NOT NULL DEFAULT FALSE COMMENT '多绑定时是否默认企业',
	source VARCHAR(32) NOT NULL DEFAULT '' COMMENT '绑定来源：scenario_default/init_api/admin',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_end_user_enterprise UNIQUE (user_id, enterprise_id),
	FOREIGN KEY(user_id) REFERENCES oh_end_user (id) ON DELETE CASCADE,
	FOREIGN KEY(enterprise_id) REFERENCES oh_enterprise (id) ON DELETE CASCADE
)COMMENT='联系人与企业客户的绑定关系（含该企业内的角色）';

CREATE INDEX ix_end_user_enterprise_enterprise ON oh_end_user_enterprise (enterprise_id);

CREATE INDEX ix_end_user_enterprise_user ON oh_end_user_enterprise (user_id);

CREATE TABLE oh_end_user_agent (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	user_id VARCHAR(36) NOT NULL COMMENT '用户 ID',
	agent_id VARCHAR(36) NOT NULL COMMENT 'Agent ID',
	first_seen_at DATETIME NOT NULL COMMENT '首次使用时间',
	last_seen_at DATETIME NOT NULL COMMENT '最近使用时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_end_user_agent UNIQUE (user_id, agent_id),
	FOREIGN KEY(user_id) REFERENCES oh_end_user (id) ON DELETE CASCADE,
	FOREIGN KEY(agent_id) REFERENCES oh_agent (id) ON DELETE CASCADE
)COMMENT='终端用户使用过的 Agent';

CREATE INDEX ix_end_user_agent_agent ON oh_end_user_agent (agent_id);

CREATE TABLE oh_end_user_memory (
	id VARCHAR(36) NOT NULL,
	user_id VARCHAR(36) NOT NULL,
	content VARCHAR(500) NOT NULL,
	category VARCHAR(32) NOT NULL,
	status VARCHAR(16) NOT NULL,
	merged_into_id VARCHAR(36),
	source_agent_id VARCHAR(36),
	source_scenario_id VARCHAR(36),
	source_session_id VARCHAR(36),
	source_message_id INTEGER,
	sort_order INTEGER NOT NULL,
	seen_count INTEGER NOT NULL,
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES oh_end_user (id) ON DELETE CASCADE
)COMMENT='终端用户画像约束条目';

CREATE INDEX ix_user_memory_user_status ON oh_end_user_memory (user_id, status, sort_order);

CREATE TABLE oh_end_user_memory_extraction (
	id INTEGER NOT NULL AUTO_INCREMENT,
	user_id VARCHAR(36) NOT NULL,
	session_id VARCHAR(36) NOT NULL,
	user_message_id INTEGER,
	status VARCHAR(16) NOT NULL,
	ops_count INTEGER NOT NULL,
	detail JSON,
	error VARCHAR(500) NOT NULL,
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_extraction_turn UNIQUE (user_id, session_id, user_message_id),
	FOREIGN KEY(user_id) REFERENCES oh_end_user (id) ON DELETE CASCADE
)COMMENT='用户记忆抽取台账';

CREATE INDEX ix_memory_extraction_status ON oh_end_user_memory_extraction (status);

CREATE INDEX ix_memory_extraction_user_session ON oh_end_user_memory_extraction (user_id, session_id);

CREATE TABLE oh_kb_file (
	id VARCHAR(36) NOT NULL COMMENT '文件 ID',
	kb_id VARCHAR(36) NOT NULL COMMENT '知识库 ID',
	file_name VARCHAR(255) NOT NULL COMMENT '原始文件名',
	ext VARCHAR(16) NOT NULL COMMENT '扩展名',
	size_bytes BIGINT NOT NULL COMMENT '字节数',
	sha256 VARCHAR(64) NOT NULL COMMENT '内容哈希',
	chunk_count INTEGER NOT NULL COMMENT '切片数',
	status VARCHAR(32) NOT NULL COMMENT '处理状态：pending/processing/awaiting_confirmation/ready/failed',
	stage VARCHAR(16) NOT NULL COMMENT '当前阶段：queued/parsing/planning/confirming/embedding/indexing',
	total_chunks INTEGER NOT NULL COMMENT '待向量化切片数',
	done_chunks INTEGER NOT NULL COMMENT '已向量化切片数',
	error_message VARCHAR(500) NOT NULL COMMENT '失败原因',
	storage_path VARCHAR(512) NOT NULL COMMENT '相对存储根目录的路径',
	smart_chunk BOOL NOT NULL COMMENT '上传时是否启用智能拆分器',
	chunk_plan JSON COMMENT '实际执行的切片方案（含来源与模型）',
	plan_error VARCHAR(500) NOT NULL COMMENT '智能切片规划失败原因',
	parse_stats JSON COMMENT '解析盘点：文字/图片数量、跳过原因与待确认项',
	modality_decision JSON COMMENT '待确认时用户选择丢弃的模态',
	ingest_manifest_path VARCHAR(255) NOT NULL COMMENT '解析清单相对路径（恢复时免重复解析）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_kb_file_name UNIQUE (kb_id, file_name),
	FOREIGN KEY(kb_id) REFERENCES oh_knowledge_base (id) ON DELETE CASCADE
)COMMENT='知识库文件：保留原文件与切片统计，正文在 Meilisearch';

CREATE INDEX ix_oh_kb_file_kb_id ON oh_kb_file (kb_id);

CREATE TABLE oh_mcp_server_tool (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	server_id VARCHAR(36) NOT NULL COMMENT '所属外部服务 ID',
	remote_name VARCHAR(128) NOT NULL COMMENT '远端原始工具名',
	tool_id VARCHAR(96) NOT NULL COMMENT '平台内工具 ID',
	title VARCHAR(128) NOT NULL COMMENT '展示名称',
	description TEXT NOT NULL COMMENT '远端工具说明',
	input_schema JSON COMMENT '入参 JSON Schema',
	annotations JSON COMMENT '远端工具注解（readOnlyHint 等）',
	enabled BOOL NOT NULL COMMENT '是否放入场景候选池',
	parallel_safe BOOL NOT NULL COMMENT '是否允许执行器并行调用',
	stale BOOL NOT NULL COMMENT '远端已不再提供该工具',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_mcp_server_tool UNIQUE (server_id, remote_name),
	FOREIGN KEY(server_id) REFERENCES oh_mcp_server (id) ON DELETE CASCADE,
	UNIQUE (tool_id)
)COMMENT='外部 MCP 服务工具：探测结果与启用开关';

CREATE INDEX ix_oh_mcp_server_tool_server_id ON oh_mcp_server_tool (server_id);

CREATE TABLE oh_scenario_skill (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID',
	skill_id VARCHAR(36) NOT NULL COMMENT '技能 ID',
	stage VARCHAR(20) NOT NULL COMMENT '生效阶段',
	sort INTEGER NOT NULL COMMENT '排序值',
	is_enabled BOOL NOT NULL COMMENT '是否启用',
	PRIMARY KEY (id),
	CONSTRAINT uq_scenario_skill UNIQUE (scenario_id, skill_id),
	FOREIGN KEY(scenario_id) REFERENCES oh_agent_scenario (id) ON DELETE CASCADE,
	FOREIGN KEY(skill_id) REFERENCES oh_skill (id) ON DELETE CASCADE
)COMMENT='场景与技能的绑定关系';

CREATE INDEX ix_oh_scenario_skill_scenario_id ON oh_scenario_skill (scenario_id);

CREATE INDEX ix_oh_scenario_skill_skill_id ON oh_scenario_skill (skill_id);

CREATE TABLE oh_app (
	id VARCHAR(36) NOT NULL COMMENT '应用 ID（UUID）',
	name VARCHAR(80) NOT NULL COMMENT '应用名称（唯一）',
	description VARCHAR(500) NOT NULL COMMENT '应用描述',
	planner_rules TEXT NOT NULL COMMENT '注入计划器的编排规则（≤4KB）',
	tool_ids JSON NOT NULL COMMENT '声明的工具 ID 列表',
	is_active BOOL NOT NULL COMMENT '是否启用',
	sort INTEGER NOT NULL COMMENT '排序值',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	UNIQUE (name)
)COMMENT='应用：面向 App 场景的编排规则与工具集合';

CREATE TABLE oh_scenario_app (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID',
	app_id VARCHAR(36) NOT NULL COMMENT '应用 ID',
	is_enabled BOOL NOT NULL COMMENT '是否启用',
	sort INTEGER NOT NULL COMMENT '排序值',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_scenario_app UNIQUE (scenario_id, app_id),
	FOREIGN KEY(scenario_id) REFERENCES oh_agent_scenario (id) ON DELETE CASCADE,
	FOREIGN KEY(app_id) REFERENCES oh_app (id) ON DELETE CASCADE
)COMMENT='场景安装的应用';

CREATE INDEX ix_oh_scenario_app_scenario_id ON oh_scenario_app (scenario_id);

CREATE INDEX ix_oh_scenario_app_app_id ON oh_scenario_app (app_id);

CREATE TABLE oh_scenario_tool (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID',
	tool_id VARCHAR(80) NOT NULL COMMENT '工具 ID',
	stage VARCHAR(20) NOT NULL COMMENT '执行阶段',
	slot VARCHAR(30) NOT NULL COMMENT '插件槽位，普通工具为空',
	sort INTEGER NOT NULL COMMENT '排序值',
	is_enabled BOOL NOT NULL COMMENT '是否启用',
	app_id VARCHAR(36) NOT NULL COMMENT '归属应用 ID，空表示手动绑定',
	claimed_from_manual BOOL NOT NULL COMMENT '安装应用时是否接管了原本手动绑定的行',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_scenario_tool UNIQUE (scenario_id, tool_id),
	FOREIGN KEY(scenario_id) REFERENCES oh_agent_scenario (id) ON DELETE CASCADE
)COMMENT='场景与注册工具的绑定关系';

CREATE INDEX ix_oh_scenario_tool_scenario_id ON oh_scenario_tool (scenario_id);

CREATE INDEX ix_scenario_tool_slot ON oh_scenario_tool (scenario_id, slot);

CREATE TABLE oh_session (
	id VARCHAR(36) NOT NULL COMMENT '会话 ID（UUID）',
	agent_id VARCHAR(36) NOT NULL COMMENT '所属智能体 ID',
	scenario_id VARCHAR(36) COMMENT '所属场景 ID',
	user_id VARCHAR(36) COMMENT '所属用户 ID',
	enterprise_id VARCHAR(36) COMMENT '当前对话对面企业 ID（个人会话为空）',
	api_key_id VARCHAR(36) COMMENT '所属 API Key ID（对外调用）',
	external_user_id VARCHAR(80) NOT NULL COMMENT '外部用户标识',
	title VARCHAR(200) NOT NULL COMMENT '会话标题',
	status VARCHAR(20) NOT NULL COMMENT '会话状态（active 等）',
	extra JSON COMMENT '扩展信息（JSON）',
	state_json JSON COMMENT '结构化任务状态（会话级，v1）',
	last_message_at DATETIME COMMENT '最近消息时间',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	FOREIGN KEY(agent_id) REFERENCES oh_agent (id) ON DELETE CASCADE,
	FOREIGN KEY(scenario_id) REFERENCES oh_agent_scenario (id) ON DELETE SET NULL
)COMMENT='聊天会话';

CREATE INDEX ix_oh_session_agent_id ON oh_session (agent_id);

CREATE INDEX ix_oh_session_scenario_id ON oh_session (scenario_id);

CREATE INDEX ix_session_api_key ON oh_session (api_key_id, last_message_at);

CREATE INDEX ix_session_scope ON oh_session (agent_id, scenario_id, last_message_at);

CREATE INDEX ix_session_user ON oh_session (user_id, last_message_at);

CREATE TABLE oh_message (
	id INTEGER NOT NULL COMMENT '主键 ID' AUTO_INCREMENT,
	session_id VARCHAR(36) NOT NULL COMMENT '所属会话 ID',
	`role` VARCHAR(20) NOT NULL COMMENT '消息角色（user/assistant/tool）',
	content TEXT NOT NULL COMMENT '消息内容',
	content_type VARCHAR(20) NOT NULL COMMENT '内容类型（text/json 等）',
	tool_name VARCHAR(80) NOT NULL COMMENT '工具名（工具类消息）',
	trace JSON COMMENT '链路追踪信息（JSON）',
	attachments JSON COMMENT '附件元数据 [{key,name,size,content_type,kind}]，不含 URL',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	PRIMARY KEY (id),
	FOREIGN KEY(session_id) REFERENCES oh_session (id) ON DELETE CASCADE
)COMMENT='会话消息';

CREATE INDEX ix_message_session ON oh_message (session_id, id);

CREATE TABLE oh_message_outbox (
	id INTEGER NOT NULL COMMENT '自增 ID（消费游标）' AUTO_INCREMENT,
	session_id VARCHAR(36) NOT NULL COMMENT '所属会话 ID',
	scenario_id VARCHAR(36) NOT NULL COMMENT '场景 ID',
	agent_id VARCHAR(36) NOT NULL COMMENT '智能体 ID',
	user_id VARCHAR(36) NOT NULL COMMENT '终端用户 ID',
	api_key_id VARCHAR(36) NOT NULL COMMENT 'API Key ID',
	handoff_case_id VARCHAR(36) COMMENT '关联人工处理单内部 ID',
	handoff_case_public_id VARCHAR(32) NOT NULL COMMENT '关联人工处理单对外单号',
	message_id INTEGER COMMENT '关联的会话消息 ID',
	content TEXT NOT NULL COMMENT '消息内容',
	content_type VARCHAR(20) NOT NULL COMMENT '内容类型（text）',
	status VARCHAR(16) NOT NULL COMMENT '消费状态：pending / completed / cancelled',
	operator_id VARCHAR(80) NOT NULL COMMENT '发送操作人 ID',
	operator_name VARCHAR(80) NOT NULL COMMENT '发送操作人名称',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	consumed_at DATETIME COMMENT '完成消费时间',
	cancelled_at DATETIME COMMENT '取消关闭时间',
	PRIMARY KEY (id),
	FOREIGN KEY(session_id) REFERENCES oh_session (id) ON DELETE CASCADE
)COMMENT='消息消费表：后台主动发给终端用户的消息，待终端消费';

CREATE INDEX ix_message_outbox_session_status_id ON oh_message_outbox (session_id, status, id);
CREATE INDEX ix_message_outbox_case ON oh_message_outbox (handoff_case_id);

CREATE TABLE oh_terminal_app (
	id VARCHAR(36) NOT NULL COMMENT '应用 ID（UUID）',
	name VARCHAR(128) NOT NULL COMMENT '应用名（唯一）',
	slug VARCHAR(64) NOT NULL COMMENT '应用唯一标识，用于下载 URL，创建后固定',
	description VARCHAR(500) NOT NULL COMMENT '简介',
	long_description TEXT NOT NULL COMMENT '长描述 / 应用介绍',
	icon_url VARCHAR(512) NOT NULL COMMENT '外链图标 URL',
	icon_oss_key VARCHAR(512) NOT NULL COMMENT '上传图标 OSS 对象 key',
	package_name VARCHAR(255) NOT NULL COMMENT '包名 / bundle id',
	version_source_notes VARCHAR(500) NOT NULL COMMENT '版本号来源说明',
	supported_platforms JSON NULL COMMENT '支持的操作系统列表：android / mac / win',
	is_active BOOL NOT NULL COMMENT '是否启用（false 为已下架）',
	created_by INTEGER COMMENT '创建人（管理员 ID）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_terminal_app_name UNIQUE (name),
	CONSTRAINT uq_terminal_app_slug UNIQUE (slug)
)COMMENT='终端应用：可分发安装包的应用';

CREATE TABLE oh_client_release (
	id VARCHAR(36) NOT NULL COMMENT '版本记录 ID（UUID）',
	app_id VARCHAR(36) NOT NULL COMMENT '所属终端应用 ID',
	platform VARCHAR(16) NOT NULL COMMENT '平台：android / mac / win',
	arch VARCHAR(16) NOT NULL COMMENT '架构：arm64 / x64；空串表示通用包',
	version_code INTEGER NOT NULL COMMENT '整数版本号，唯一比较依据',
	version_name VARCHAR(64) NOT NULL COMMENT '展示用版本号，如 1.3.2',
	release_notes TEXT NOT NULL COMMENT '更新内容',
	file_name VARCHAR(255) NOT NULL COMMENT '安装包原始文件名',
	file_ext VARCHAR(16) NOT NULL COMMENT '安装包扩展名：apk / dmg / exe',
	size_bytes BIGINT NOT NULL COMMENT '安装包字节数',
	sha256 VARCHAR(64) NOT NULL COMMENT '安装包 SHA-256',
	oss_key VARCHAR(512) NOT NULL COMMENT 'OSS 对象 key',
	content_type VARCHAR(128) NOT NULL COMMENT '安装包 MIME',
	is_published BOOL NOT NULL COMMENT '是否已上架（下架后不计入最新版本）',
	uploaded_by INTEGER COMMENT '发布人（管理员 ID）',
	created_at DATETIME NOT NULL COMMENT '创建时间',
	updated_at DATETIME NOT NULL COMMENT '更新时间',
	PRIMARY KEY (id),
	CONSTRAINT uq_client_release_ver UNIQUE (app_id, platform, arch, version_code)
)COMMENT='客户端（App / 工作站）版本发布记录';

CREATE INDEX ix_client_release_lookup ON oh_client_release (app_id, platform, arch, version_code);

-- ============================================================
-- 设备鉴权 / 请求审计日志 / 系统设置（2026-12）
-- ============================================================
ALTER TABLE oh_end_user_token ADD COLUMN token_type VARCHAR(16) NOT NULL DEFAULT 'legacy' COMMENT 'access/refresh/legacy';
ALTER TABLE oh_end_user_token ADD COLUMN device_id VARCHAR(36) NOT NULL DEFAULT '' COMMENT '绑定设备 ID';
ALTER TABLE oh_end_user_token ADD COLUMN revoked_reason VARCHAR(32) NOT NULL DEFAULT '' COMMENT '吊销原因';
ALTER TABLE oh_end_user_token ADD COLUMN replaced_by VARCHAR(36) NULL COMMENT '轮转后的新 token ID';
CREATE INDEX ix_token_device ON oh_end_user_token (device_id);
CREATE INDEX ix_token_user_type ON oh_end_user_token (user_id, token_type);

ALTER TABLE oh_api_key ADD COLUMN is_system_default TINYINT(1) NOT NULL DEFAULT 0 COMMENT '系统专用默认 Key';
CREATE INDEX ix_api_key_system_default ON oh_api_key (is_system_default);

ALTER TABLE oh_llm_usage_event ADD COLUMN device_id VARCHAR(36) NOT NULL DEFAULT '' COMMENT '设备 ID';
CREATE INDEX ix_usage_device_date ON oh_llm_usage_event (device_id, stat_date);

CREATE TABLE IF NOT EXISTS oh_device (
    id VARCHAR(36) NOT NULL COMMENT '设备 ID',
    user_id VARCHAR(36) NOT NULL COMMENT '账号用户 ID',
    api_key_id VARCHAR(36) NOT NULL DEFAULT '' COMMENT '默认 Key ID',
    client VARCHAR(16) NOT NULL DEFAULT '',
    platform VARCHAR(16) NOT NULL DEFAULT '',
    device_name VARCHAR(128) NOT NULL DEFAULT '',
    model VARCHAR(128) NOT NULL DEFAULT '',
    os_version VARCHAR(64) NOT NULL DEFAULT '',
    app_version VARCHAR(64) NOT NULL DEFAULT '',
    app_version_code INTEGER NOT NULL DEFAULT 0,
    package_name VARCHAR(128) NOT NULL DEFAULT '',
    cert_sha256 VARCHAR(64) NOT NULL DEFAULT '',
    install_sha256 VARCHAR(64) NOT NULL DEFAULT '',
    install_hash_match TINYINT(1) NOT NULL DEFAULT 0,
    pubkey_fp VARCHAR(64) NOT NULL,
    pubkey_b64 VARCHAR(1024) NOT NULL,
    key_alg VARCHAR(16) NOT NULL DEFAULT 'ES256',
    attestation_level VARCHAR(16) NOT NULL DEFAULT 'none',
    attestation_status VARCHAR(16) NOT NULL DEFAULT 'unverified',
    attestation_detail JSON NULL,
    attestation_verified_at DATETIME NULL,
    risk_level VARCHAR(16) NOT NULL DEFAULT 'normal',
    risk_flags JSON NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'active',
    revoked_at DATETIME NULL,
    revoked_reason VARCHAR(64) NOT NULL DEFAULT '',
    last_seen_at DATETIME NULL,
    last_ip VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_device_pubkey_fp UNIQUE (pubkey_fp)
) COMMENT='终端设备（App / 工作台设备密钥与登录记录）';

CREATE TABLE IF NOT EXISTS oh_device_enroll_session (
    id VARCHAR(36) NOT NULL,
    session_hash VARCHAR(64) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    client VARCHAR(16) NOT NULL DEFAULT '',
    verified TINYINT(1) NOT NULL DEFAULT 0,
    expires_at DATETIME NOT NULL,
    consumed_at DATETIME NULL,
    ip VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_enroll_session_hash (session_hash)
) COMMENT='设备入网待验证会话';

CREATE TABLE IF NOT EXISTS oh_device_challenge (
    id VARCHAR(36) NOT NULL,
    purpose VARCHAR(24) NOT NULL DEFAULT 'enroll',
    user_id VARCHAR(36) NOT NULL DEFAULT '',
    client VARCHAR(16) NOT NULL DEFAULT '',
    device_id VARCHAR(36) NOT NULL DEFAULT '',
    nonce VARCHAR(128) NOT NULL DEFAULT '',
    ticket_hash VARCHAR(64) NOT NULL DEFAULT '',
    expires_at DATETIME NOT NULL,
    consumed_at DATETIME NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
) COMMENT='设备入网/登录 challenge 与 WS 一次性 ticket';

CREATE TABLE IF NOT EXISTS oh_device_nonce (
    id BIGINT NOT NULL AUTO_INCREMENT,
    device_id VARCHAR(36) NOT NULL,
    nonce VARCHAR(64) NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_device_nonce (device_id, nonce)
) COMMENT='签名请求 nonce 防重放';

CREATE TABLE IF NOT EXISTS oh_device_event (
    id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    device_id VARCHAR(36) NOT NULL DEFAULT '',
    kind VARCHAR(32) NOT NULL DEFAULT '',
    title VARCHAR(128) NOT NULL DEFAULT '',
    body VARCHAR(500) NOT NULL DEFAULT '',
    payload JSON NULL,
    read_at DATETIME NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
) COMMENT='设备安全事件 / 通知';

CREATE TABLE IF NOT EXISTS oh_api_request_log (
    id BIGINT NOT NULL AUTO_INCREMENT,
    request_id VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL,
    finished_at DATETIME NULL,
    ip VARCHAR(64) NOT NULL DEFAULT '',
    user_agent VARCHAR(256) NOT NULL DEFAULT '',
    device_id VARCHAR(36) NOT NULL DEFAULT '',
    account_user_id VARCHAR(36) NOT NULL DEFAULT '',
    api_key_id VARCHAR(36) NOT NULL DEFAULT '',
    api_key_prefix VARCHAR(24) NOT NULL DEFAULT '',
    auth_method VARCHAR(16) NOT NULL DEFAULT '',
    is_api_key TINYINT(1) NOT NULL DEFAULT 0,
    terminal VARCHAR(16) NOT NULL DEFAULT '',
    method VARCHAR(10) NOT NULL DEFAULT '',
    route VARCHAR(200) NOT NULL DEFAULT '',
    path VARCHAR(300) NOT NULL DEFAULT '',
    status_code INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    stream TINYINT(1) NOT NULL DEFAULT 0,
    signed TINYINT(1) NOT NULL DEFAULT 0,
    auth_error VARCHAR(64) NOT NULL DEFAULT '',
    model_name VARCHAR(128) NOT NULL DEFAULT '',
    provider_key VARCHAR(64) NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    usage_filled TINYINT(1) NOT NULL DEFAULT 0,
    PRIMARY KEY (id)
) COMMENT='对外接口请求审计日志';

CREATE INDEX ix_api_reqlog_created ON oh_api_request_log (created_at);
CREATE INDEX ix_api_reqlog_terminal ON oh_api_request_log (terminal, created_at);
CREATE INDEX ix_api_reqlog_auth ON oh_api_request_log (auth_method, created_at);
CREATE INDEX ix_api_reqlog_key ON oh_api_request_log (api_key_id, created_at);
CREATE INDEX ix_api_reqlog_device ON oh_api_request_log (device_id, created_at);
CREATE INDEX ix_api_reqlog_account ON oh_api_request_log (account_user_id, created_at);
CREATE INDEX ix_api_reqlog_model ON oh_api_request_log (model_name, created_at);
CREATE INDEX ix_api_reqlog_status ON oh_api_request_log (status_code, created_at);
CREATE INDEX ix_api_reqlog_request_id ON oh_api_request_log (request_id);

CREATE TABLE IF NOT EXISTS oh_system_setting (
    `key` VARCHAR(64) NOT NULL,
    value JSON NULL,
    updated_by INTEGER NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (`key`)
) COMMENT='系统设置键值表';

CREATE TABLE IF NOT EXISTS oh_workstation_config (
    id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    api_key_id VARCHAR(36) NOT NULL DEFAULT '',
    schema_version INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0,
    config JSON NOT NULL,
    device_id VARCHAR(64) NOT NULL DEFAULT '',
    device_name VARCHAR(128) NOT NULL DEFAULT '',
    client_version VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL COMMENT '创建时间',
    updated_at DATETIME NOT NULL COMMENT '更新时间',
    PRIMARY KEY (id),
    UNIQUE KEY uq_workstation_config_user (user_id)
) COMMENT='工作台用户配置快照（单用户单行 JSON 分区）';
