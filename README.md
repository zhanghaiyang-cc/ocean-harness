# Ocean Harness（海驭）

一个基于六段 ReAct 的**可装配 Agent 框架**。把工业级 Agent 的「流程可控、工具可插拔、过程可观测」做成开箱即用的开源底座。

[![CI](https://github.com/zhanghaiyang-cc/ocean-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/zhanghaiyang-cc/ocean-harness/actions/workflows/ci.yml)
[![Demo](https://img.shields.io/badge/Demo-www.zhanghy.cc-0e7490)](https://www.zhanghy.cc/)
[![Admin](https://img.shields.io/badge/Admin-ocean--harness--admin-2f6f8f)](https://github.com/zhanghaiyang-cc/ocean-harness-admin)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

简体中文 | [English](README.en.md) · [在线体验](#在线体验) · [核心特性](#核心特性) · [架构总览](#架构总览) · [快速开始](#快速开始)

## 在线体验

官网与在线试用入口：**[https://www.zhanghy.cc/](https://www.zhanghy.cc/)**

可查看系统架构、下载客户端，或登录网页版直接体验对话，无需本地部署即可快速感受完整链路。

配套管理后台源码：[zhanghaiyang-cc/ocean-harness-admin](https://github.com/zhanghaiyang-cc/ocean-harness-admin)。

**相关项目**：
- [ocean-harness-admin](https://github.com/zhanghaiyang-cc/ocean-harness-admin) — Web 管理后台
- [ocean-harness-app](https://github.com/zhanghaiyang-cc/ocean-harness-app) — Android 客户端（Kotlin + Jetpack Compose）
- [ocean-harness-workstation](https://github.com/zhanghaiyang-cc/ocean-harness-workstation) — 桌面工作站（Electron + React + ACP）

## 核心特性

- **六段 ReAct 管道**：① 守门员 → ② 工具与技能筛选 → ③ 计划器 → ④ 执行器 → ⑤ 审查器 → ⑥ 回复收口，全链路可观测、可追踪
- **显式并行 + 多阶段规划**：标注 `parallelSafe` 的只读步骤可并行执行；计划器声明 `needs_continuation` 时，先做阶段总结再规划下一阶段
- **固定阶段 + 双槽位**：②③④⑤ 是管道内置阶段，只有 ① 守门员与 ⑥ 回复收口器可装配插件（⑥ 支持异步任务 / SSE 两种实现）
- **装配式建模**：Agent → Scenario → 绑定工具 / 技能 / ①⑥ 槽位插件，全部在后台完成，不需要为新场景改框架代码
- **MCP 工具生态**：工具是代码内自包含的 `McpToolDefinition`，绑定表只存工具 id；`mcp_hub/` 独立进程托管外部 API 工具；zipkit 工具包支持独立 venv 与热更新
- **场景强制装配**：创建场景后自动绑定 ①⑥ 默认插件；缺任一可装配槽位时对话直接报错，不再退化
- **知识库 + 多模态 RAG**：Meilisearch 关键词 + 向量混合检索，支持文档/图片入库、智能拆分与重排序
- **自带管理 API + 管理后台**：`ocean_harness_admin` 提供登录、Agent/场景、槽位插件装载、工具/技能、SSE 调试、会话与 trace 查看
- **Langfuse 链路追踪**：每次问答上报根 span、管道阶段、工具调用与 LLM 生成，会话详情可按轮次回看执行链路

内置通用工具与知识库派生的 `kb_<id>`；RPA 与群消息运行时、外部 gRPC 依赖均不在本框架内。知识库检索使用自建 Meilisearch（关键词 + 向量混合）。Langfuse 为可选依赖，未配置时不影响对话。

## 架构总览

```mermaid
flowchart LR
    USER[用户 / App / 工作站 / 管理后台] --> API[FastAPI 服务<br/>/api · /open/v1 · /account]
    subgraph PIPE[六段 ReAct 管道]
        direction LR
        G[① 守门员<br/>可装配] --> S[② 工具与技能筛选] --> PL[③ 计划器] --> EX[④ 执行器] --> RV[⑤ 审查器] --> F[⑥ 回复收口<br/>可装配]
    end
    API --> G
    EX --> TOOLS[MCP 工具注册表]
    TOOLS --> HUB[MCP Hub 独立进程<br/>搜索 · 地图 · 出行 · 购物 · 主机监控]
    TOOLS --> KB[知识库<br/>Meilisearch 混合检索]
    TOOLS --> EXT[外部 MCP 服务 / zipkit 工具包]
    API --> DB[(MySQL 8)]
    API -.可选.-> LF[Langfuse 链路追踪]
```

## 技术栈

| 层 | 选型 |
|---|---|
| HTTP | FastAPI + Uvicorn（SSE 原生支持） |
| 存储 | SQLAlchemy 2.0 async + MySQL 8（默认），测试可用 SQLite |
| 检索 | Meilisearch 1.13（`userProvided` 向量 + 关键词混合检索） |
| 模型 | Pydantic v2 + pydantic-settings |
| LLM | LangChain + 任意 OpenAI 兼容端点（`langchain-openai`） |
| 鉴权 | 账号密码（bcrypt）+ JWT |
| 后台 | React 18 + TypeScript + Vite + Ant Design 5 |

## 快速开始

```bash
# 1. 起 MySQL 与 Meilisearch（MySQL 映射到宿主机 3307 避开本机 3306；Meili 映射 7701），并等待健康检查通过
docker compose up -d --wait mysql meilisearch

# 2. 配置环境
cp .env.example .env
# 然后编辑 .env，至少填写 OH_LLM_API_KEY / OH_LLM_BASE_URL / OH_LLM_MODEL

# 3. 安装依赖（cryptography 是 MySQL 8 caching_sha2_password 认证所需）
uv venv --python 3.11
uv pip install -e ".[dev]"

# 4. 建表 + 演示数据（admin / admin123）
uv run python -m app.scripts.init_db --seed

# 5. 启动
uv run ocean-harness
# 或 uv run uvicorn app.main:app --reload --port 8000
```

启动后打开管理后台「模型配置」：没有配置 `OH_LLM_API_KEY` 时，先新增厂商并设置默认模型；如果启动前已填 `OH_LLM_API_KEY`，首次启动会自动导入为 `env-default` 默认路由，之后仍可在后台切换。

**配置默认向量模型**：知识库上传前必须先在「模型配置 → 模型管理」新增一个类型为「向量模型」的模型（OpenAI 兼容 `POST {base_url}/embeddings`），再到「模型配置 → 默认向量模型」设为默认。未配置时上传接口会返回 400，知识库页也会给出提示。

**模型类型**：新增模型时分为文本模型（通用对话与管道任务）、向量模型（文字/图片/视频向量化）和专用模型。选择专用模型后需指定专用任务；目前「重排序」与「文字生图片」可用，选择工具、决策链路、文字转语音、语音转文字、文字生视频暂未开放，界面会置灰提示「敬请期待」。重排序支持两种协议：通用 `/rerank`（Jina / Cohere / SiliconFlow / TEI 等），以及 DashScope rerank（自动使用 `/reranks` 兼容接口或原生 `text-rerank` 接口）；文字生图片支持 OpenAI 风格 `POST {base_url}/images/generations` 与 DashScope 多模态生图（`/services/aigc/multimodal-generation/generation`）两种协议。

**重排序、智能回答与智能拆分模型**：每个知识库可选配置「重排序模型」「智能回答 LLM」和「智能拆分 LLM」，两者相互独立。重排序模型使用通用 `POST {base_url}/rerank` 协议（Jina / Cohere / SiliconFlow / TEI 等），配置后检索先取 `Top K × 5` 候选（上限 100），重排后只返回前 `Top K`；调用失败会自动回退原始混合检索结果并在管理后台标注。智能回答 LLM 用于检索后仅依据召回片段整理回答（片段不足时固定输出「当前知识库缺少这部分的信息」，回答不带引用标记）；智能拆分 LLM 用于上传时的智能拆分器与智能重切。对应项未配置时保持原有的 chunk 直出或固定窗口切片。LLM 调用会计入现有用量与费用统计。

**智能拆分器**：上传 PDF / DOCX / XLSX / MD / TXT 时可在上传区勾选「使用智能拆分器」。系统先做结构感知解析：

- DOCX：识别 Heading/标题样式、正文段落、表格和等宽字体代码段。
- PDF：按页提取，处理 PDF 常见的兼容汉字，识别 `第一章`、`1.1` 等标题层级，并保留页码。
- Markdown：识别 `#` 标题、列表、围栏代码块和 Markdown 表格；代码块不会被截断。
- TXT：按空行分段，识别 `第X章`、`1.1`、`一、` 等章节标题。
- XLSX：跳过标题/说明行识别真实表头，多 Sheet 分别分析。

解析后由知识库配置的智能拆分 LLM 产出切片方案，最后按章节/页码/段落/表格确定性切片。切片会带上 `[章节: 一级 > 二级]`、`[第N页]`、`[sheet: ...]` 等上下文；表格中含「问题/答案」或主键基本唯一时强制按记录逐条切片，小型参考表在语义允许时保持整表一个 chunk，代码块优先保持完整。默认关闭；未配置 LLM 时不可选。方案随文件持久化，重试与重建索引复用，不重复调用 LLM。对已入库的旧文件，可在文件行点「智能重切」清空旧方案并重新规划、重新向量化。PDF 目前基于文本层提取，不做 OCR；复杂 PDF 表格按文本行处理，不重建表格结构。

**知识库入库与调参**：上传接口只做校验和排队，解析 → 切片 → 向量化 → 写 Meilisearch 由进程内后台任务完成；`oh_kb_file` 的 `status / stage / done_chunks / total_chunks` 就是进度来源，管理后台每 1.5 秒轮询一次。失败的文件行保留失败原因并可「重试」，服务重启时残留的在途任务会被标为失败。「重建索引」同样是异步任务，会复用每个文件已有的切片方案；需要重新规划切片请用文件行的「智能重切」。每个知识库可单独设置 `top_k`（默认召回片段数，同时作为自动生成的 MCP 工具默认值）和 `semantic_ratio`（混合检索语义权重），在后台「知识库 → 管理 → 检索设置与召回测试」里试跑、看切片效果后保存为默认；固定窗口切片的长度与重叠仍是全局 `OH_KB_CHUNK_SIZE` / `OH_KB_CHUNK_OVERLAP`，改动后需重建索引才对已入库文件生效。

**多模态知识库（图片向量化）**：向量模型按 `embedding_modality` 分文字 / 图片 / 多模态三类，请求协议支持 OpenAI 风格 `/embeddings` 与百炼原生多模态接口。图片/多模态模型在保存时会同时做文本与图片探针，两种向量维度必须一致（图片模型按 CLIP 类双向模型使用，文字查询也能召回图片）。

- 知识库可显式选择主向量模型；主模型为文字或图片时可再配另一种，形成文字+图片双模型；主模型为多模态时图文共用同一向量空间，不需要副模型。未显式配置的存量知识库继续跟随全局默认文本模型，不要求重建。
- 入库支持 PNG/JPG/WEBP 直传，也会抽取 PDF 页内图片与 DOCX/XLSX 的 `media` 资源；图片按 sha256 去重，受 `OH_KB_MAX_IMAGES_PER_FILE` / `OH_KB_IMAGE_MAX_BYTES` / `OH_KB_IMAGE_MIN_EDGE` 限制，跳过原因写入 `parse_stats`。
- 解析完成、向量化之前会盘点文字与图片；缺少对应模态模型时文件进入 `awaiting_confirmation`，后台弹窗展示“继续将丢弃文字/图片”，确认后继续（不重复上传/解析），也可以先去「模型配置」补模型再重试。
- Meilisearch 用 `default`（主槽）与 `secondary`（副槽）两个 userProvided embedder；双模型各查一路后按 RRF 融合，图片不参与文本 rerank。切换向量模型会重建索引。
- 检索命中的图片返回带 HMAC 签名的短时 URL（`OH_KB_ASSET_PUBLIC_BASE_URL` 决定绝对地址），KB 工具把它放进 `structuredContent.image_urls`；回复模型支持视觉时会经现有视觉通道直接读图，否则只返回文本与链接。

**模型价格自动填充**：`app/data/model_prices.json` 里的 `models` 就是可自动取价的模型白名单。后台填完模型 ID 会自动带出输入/输出单价（百炼用官方目录的人民币原价，其余厂商用 models.dev / LiteLLM 的美元价按当日汇率换算），命中不了就提示手动填写；Token Plan / Coding Plan 这类订阅端点按 0 计，不填按量单价。价格由后台每 `OH_MODEL_PRICE_REFRESH_HOURS` 小时自动刷新一次，也可以手动跑一次：

```bash
uv run python -m app.scripts.refresh_model_prices
```

> 生产建议单独设置 `OH_SECRET_KEY`（32 字节 base64）：
> `python -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"`

管理后台见 [ocean-harness-admin](https://github.com/zhanghaiyang-cc/ocean-harness-admin)（本地同级目录 `../ocean_harness_admin`）：`npm install && npm run dev`（默认代理到 `http://localhost:8000`）。

## 目录

```text
app/
├── main.py                 # FastAPI 入口、CORS、异常映射、启动建表
├── core/                   # config / database / security / llm / errors
├── models/                 # 仅数据表定义（oh_* 表，见下）
├── schemas.py              # API 契约
├── services/
│   ├── agents.py           # Agent CRUD
│   ├── scenarios.py        # Scenario CRUD + 默认场景选择
│   ├── skills.py           # 技能 CRUD + 场景绑定 + prompt 拼装
│   ├── tool_bindings.py    # 工具/插件绑定 + 槽位冲突 + 默认插件自动装载
│   ├── sessions.py    # 会话/消息/pipeline run 仓储
│   ├── executor.py         # MCP 工具执行器（LLM 抽参 + 结果归一化）
│   └── chat.py             # 装配点：场景 ①⑥ 可装配槽位齐全才进管道，否则报错
├── pipeline/               # 六段 ReAct 骨架（零业务字面量）
│   ├── stages.py           # 六段元数据单一事实源（内置/可装配）
│   ├── context.py          # 槽位契约、上下文、结果结构与 pending 单写点
│   ├── tool_catalog.py     # ② 候选加载 + 槽位解析 + 并行安全判定
│   ├── tool_runner.py      # ④ 工具执行、重试、前序结果注入
│   ├── default_planner.py  # ③ 内置计划器（含阶段续规划）
│   ├── step_selector.py    # ② 内置工具与技能解析
│   ├── step_scheduler.py   # ④ 依赖波次调度
│   ├── prior_context.py    # ④ 前序结果摘要注入
│   ├── phase_checkpoint.py # ③ 阶段检查点
│   ├── react_executor.py   # ④ 内置执行器（并行/串行）
│   ├── react_reviewer.py   # ⑤ 内置审查器
│   ├── default_finalizer.py# ⑥ 默认回复收口（插件执行体）
│   └── orchestrator.py     # 编排 / 准入 / 短路 / 异常收口
├── mcp/
│   ├── models.py           # McpToolDefinition / McpToolCollection
│   ├── registry.py         # ALL_MCP_TOOLS 唯一汇总入口
│   └── tools/              # 基础工具 + 默认插件 + 示例插件
├── api/routes/             # auth / agents / scenarios / skills / tools / chat / sessions / dashboard
└── scripts/                # init_db / seed
```

## 数据模型（重新设计，按职责拆表）

| 表 | 作用 |
|---|---|
| `oh_admin_user` | 后台账号（`role=superuser` 为超级管理员） |
| `oh_admin_user_permission` | 普通管理员的权限点（查看/操作分离） |
| `oh_admin_agent_scope` | 普通管理员可访问的 Agent 范围；场景、会话、用量、调试按此隔离 |
| `oh_end_user_agent` | 终端用户使用过的 Agent；用户管理可见性按此关联过滤 |
| `oh_agent` | 助手容器：共享 system prompt、模型与温度 |
| `oh_agent_scenario` | 场景：提示词与欢迎语；工具/技能/插件都绑在这里 |
| `oh_skill` / `oh_scenario_skill` | 可复用技能块与其场景绑定 |
| `oh_scenario_tool` | 场景 ↔ MCP 工具绑定；`slot` 非空表示 ①⑥ 管道插件槽位 |
| `oh_session` / `oh_message` | 会话与消息（含 trace） |
| `oh_pipeline_run` | 每次六段管道运行的 route_trace 与耗时 |
| `oh_knowledge_base` / `oh_kb_file` + Meilisearch 索引 | 知识库元信息、原文件与切片；正文与向量在 Meilisearch |
| `oh_mcp_server` / `oh_mcp_server_tool` | 外部 MCP 服务（远程 Streamable HTTP / SSE）与探测到的工具及其启用开关 |
| `oh_llm_usage_event` | 每次真实 LLM 调用的 token、单价快照、金额、耗时与分桶列 |
| `oh_agent_request_usage` | 每次 `/api/chat` 请求的用量汇总（挂首条 assistant 消息） |
| `oh_token_budget` | 预算：全局 / Agent / 场景 / 模型转发 × 日 / 月（金额或 Token 计量） |
| `oh_token_alert` | 预算超限告警与邮件发送状态 |

对比原实现的改进：去掉 `role_id`/`agent` 混用，统一为 `agent -> scenario`；工具绑定从"万能绑定表 + 大量业务字段"收敛为单表 + `slot`；trace 独立成 `oh_pipeline_run`；JSON 字段统一命名 `extra` / `config` / `trace`，避免 SQLAlchemy `metadata` 冲突。

## 装配规则

1. 新建 Agent → 新建 Scenario（弹窗只填场景信息）。
2. 创建后自动进入「插件装配」页：三个槽位竖排逐行确认；创建时已自动绑定 `pipeline_default_*`，可逐行替换（API 也可在创建时传 `pipeline_slots` 指定）。
3. Scenario 详情「工具与管道」：
   - 每个槽位只能绑一个实现；绑场景插件会自动顶掉默认插件
   - `安装默认插件` 仅用于补齐被清空的槽位
   - 业务工具（`web_fetch`，以及每个知识库自动派生的 `kb_<id>`）按需绑定
4. Scenario 详情「技能」：绑定可复用提示词块。
5. 对话：三个槽位必须齐全，缺任一槽位直接返回 409 并提示补齐；无场景的 Agent 才走普通 tool-calling。

## 模型动态配置

默认模型不再只靠环境变量，后台「模型配置」可切换；环境变量只作为首次 bootstrap 与故障兜底。

### 数据模型

| 表 | 作用 |
|---|---|
| `oh_llm_provider` | 一个**已绑定模型**：展示名、厂商端点、模型 ID、加密 API Key、连通验证状态、启停 |
| `oh_llm_binding` | `(call_point, scenario_id)` → 模型 + temperature |

- `scenario_id` 为空 = 全局；非空 = 场景覆盖。
- 先在「模型配置 → 模型管理」绑定模型（厂商端点 + 模型 ID + API Key，可先做连通验证）；系统默认、阶段、场景、插件都只从已绑定模型中选择。
- 插件级路由使用 `call_point = plugin:<tool_id>`。
- API Key 使用 AES-256-GCM 加密落库，接口只回显尾号；主密钥来自 `OH_SECRET_KEY`，未设置时由 `OH_JWT_SECRET` 派生。

### 解析优先级

```text
插件 + 场景 → 插件 → 场景专属阶段 → 整个场景 → 全局阶段 → 系统默认 → 环境变量兜底
```

后台「模型配置 → 阶段配置」可切换全局或指定场景。配置整个场景后，只有该场景单独指定的阶段和独立绑定的插件能覆盖它。停用或删除场景专属阶段后，该阶段恢复继承。查询 `GET /api/llm/routing?scenario_id=...` 可查看该场景的阶段和插件路由，省略参数时查看全局路由。

调用点：

| call_point | 含义 |
|---|---|
| `default` | 系统默认，所有调用点的最终兜底 |
| `plain_agent` | 无场景的普通 Agent |
| `gatekeeper` | ① 守门员（通常不需要 LLM） |
| `intent_router` | ② 意图判定（默认插件和自定义插件都命中这里） |
| `argument_builder` | ④ 工具抽参 |
| `reply_finalizer` | ⑤ 回复收口 |
| `plugin:<id>` | 某个具体管道插件的专属覆盖 |

### 运行时

- 进程内快照，默认 30s 刷新；后台写操作后当前实例立即刷新。
- 动态模型调用失败时，当次回落环境变量模型并重试一次；连续失败触发进程内熔断。
- 若数据库没有 `default` 路由且环境变量已配置，首次启动会自动导入 `env-default` 厂商与 `default` 路由；之后可在后台直接修改默认模型。
- 后台「模型配置」页：模型管理（绑定 + 连通测试）、默认模型切换、阶段级覆盖、场景覆盖；插件级模型在「工具目录」的插件行「模型设置」中维护。

### 向量模型转发

1. 在「模型配置」的「模型管理」中选择「向量模型」和「文字向量」。填写上游实际支持的嵌入模型 ID、服务地址与上游密钥，设置 Ocean 标识（例如 `ocean-embed`），验证连通后开启「允许模型转发」。
2. 在「API Key」的「可转发的模型」中勾选该标识。同一把 Harness Key 可以同时授权文本模型和向量模型。设置了账号级模型权限时按账号授权执行。
3. 在 OpenAI 兼容客户端中将 Base URL 设为 Harness 服务地址加 `/v1`，模型名称填向量模型的 Ocean 标识，密钥填 Harness Key。客户端会自动拼接 `/embeddings`。直接调用 HTTP 接口可使用以下命令。

```bash
curl "$HARNESS_BASE_URL/v1/embeddings" \
  -H "Authorization: Bearer $HARNESS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"ocean-embed","input":["海洋","记忆"],"encoding_format":"float"}'
```

- `HARNESS_BASE_URL` 为服务根地址。用同一 Key 请求 `GET /v1/models` 可查看已验证且已授权的模型，向量模型的 `model_type` 为 `embedding`。Anthropic 和已登录的工作站模型选择器只显示文本模型。
- `input` 接受单条文本或文本数组。OpenAI 兼容上游还可接收 Token ID 序列或序列数组，每次最多 128 条输入。DashScope 原生多模态协议按条转发文本，每次最多 16 条。此接口不接收图片。
- 默认返回浮点向量，支持 `encoding_format=base64` 和上游支持的 `dimensions`。结果按输入顺序排列，`data[i].index` 从 0 开始。
- 分批调用按上游返回的用量合并，计入转发统计和 API Key 的转发每日 Token 限额。上游未提供用量时记录用量缺失。若批次间额度耗尽，停止后续调用并返回 429，已调用的批次仍计费。
- 未授权返回 403，标识错误、模型类型不匹配或未开启转发返回 404。上游响应异常返回 502，超时返回 504。

### 新增一个 MCP 工具

```python
# app/mcp/tools/my_tool.py
from app.mcp.envelope import tool_ok
from app.mcp.models import McpToolDefinition

async def handle_my_tool(arguments):
    return tool_ok("result", {"value": 1}, usable=True)

MY_TOOL = McpToolDefinition(
    id="my_tool",
    title="我的工具",
    description="给模型看的用途说明",
    remark="给运营看的实现备注（必填）",
    input_schema={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
    output_schema={"type": "object"},
    handler=handle_my_tool,
    result_mode="reference",   # reference=需大模型整理；passthrough=可直接返回
)
```

然后在 `app/mcp/registry.py` 的 `ALL_MCP_TOOLS` 里加一行即可，后台立即可绑定。

### 内置网页抓取工具（`web_fetch`）

`app/mcp/tools/webfetch.py` + `app/mcp/webfetch_engine.py` 提供「抓页面 → 抽正文 → 输出 Markdown」的只读工具，移植自独立 webfetch MCP 服务的核心库：

- 只取内容、不调模型，不产生 token 费用；模型拿到 Markdown 后自行阅读与归纳，结果模式固定为 `reference`；
- 正文抽取按段落密度定位主内容块，去导航/广告/脚本；支持首屏空壳的 `<meta refresh>` / JS 跳转、非 UTF-8 字符集、XML/JSON 原样返回；
- 页面正文极少且脚本里有同源 `.json` 数据源时，会自动取数据源转成「标题 | 日期 | 链接」清单；
- 带 SQLite TTL 页面缓存（默认 900 秒），工具参数传 `refresh=true` 可跳过缓存；
- 初始 URL 和每一跳重定向都做 SSRF 校验：回环 / 私网 / 链路本地 / 保留地址一律拒绝，域名先解析再校验；内网场景需要放行时显式设置 `OH_WEBFETCH_ALLOW_PRIVATE_HOSTS=true`；
- 同步抓取通过线程池执行，不阻塞事件循环；`readOnlyHint` + `parallelSafe` 让管道可以把多个抓取步骤并行跑。

配置项见 `.env.example` 的「built-in web fetch tool」段（超时、正文上限、缓存、代理 / UA / Cookie）。

### 搜索 / 地图 / 出行 / 购物工具（MCP Hub 提供）

搜索 2 个、地图 9 个、出行 4 个、购物 4 个（拼多多 `pdd_*`，含 2026-11-13 新增 `pdd_generate_promotion_url`）共 19 个纯外部 API 工具已迁至独立的 MCP Hub 进程（`mcp_hub/`）。2026-11-26 起 Hub 按服务拆为 5 个端点（`/mcp/maps`、`/mcp/pdd`、`/mcp/travel`、`/mcp/host`、`/mcp/search`），后台「内置 MCP 服务」一项一个服务，可独立同步/启停/并行；旧聚合 `/mcp` 已下线。淘宝选品（`taobao_*` 3 个工具）与网盘资源搜索（`netdisk_*` 4 个工具）均已改为 MCP 工具包（zipkit）分发，不再内置，可在后台「MCP 工具 → 工具包」上传导入。harness 不再内置这些实现。场景通过后台「内置 MCP 服务」登记的 `ext_<服务片段>_<工具名>` 工具绑定使用；凭证仍在后台「MCP 工具 → 配置」页编辑（写入 `iqs_search` / `amap_maps` / `pdd_selection` 等共享配置键，加密存储，env 兜底）。Hub 与 harness 同机部署时站点缓存文件必须分开（`OH_RAILWAY_STATION_CACHE_PATH`）。迁移设计与发布/回滚编排见仓库内 `deploy/` 脚本与说明。

### 内置主机监控工具（`主机监控` 标签）

`app/mcp/tools/host_monitor.py` + `app/services/host_metrics.py` 提供 5 个只读巡检工具，由运维在后台「MCP 工具」页按场景绑定：

| 工具 | 作用 |
|---|---|
| `host_overview` | 主机名、系统版本、CPU 核数、1/5/15 分钟负载、运行时长、内存/交换、根分区、进程数 |
| `host_memory` | 内存总量/已用/可用/缓存/缓冲/交换，默认附带 RSS Top 10 进程 |
| `host_disk` | 按挂载点看容量与使用率，按使用率倒序，标记 85% 以上分区 |
| `host_top_processes` | 按内存（RSS）或 CPU 排序的进程排行 |
| `host_service_status` | Docker 容器（自动发现）+ 配置的 systemd 单元运行状态 |

安全与边界：

- 模型只能选排序方式和条数，不能传命令或 shell 片段；每条命令都来自 `FIXED_COMMANDS` 白名单，以参数数组 + `create_subprocess_exec` 执行，不经过 shell。systemd 单元名来自 `OH_HOST_SYSTEMD_UNITS`，执行前再做正则校验。
- Linux 内存读 `/proc/meminfo`，macOS 回退 `vm_stat` / `sysctl`；磁盘用 `df -P -k`；进程用 `ps`；容器用 `docker ps`。缺少对应命令时该工具返回明确的不可用原因，不影响其他工具。
- 结果反映的是**进程可见范围**：如果服务跑在容器里，只能看到容器自身的内存、磁盘和进程；需要宿主机全貌时请部署独立的监控侧车或在宿主机上运行监控端。
- 工具默认不绑定任何场景；绑定后模型才能主动调用，绑定前只出现在后台工具目录。

配置项见 `.env.example` 的「built-in host monitoring tools」段。

### 接入外部 MCP 服务

支持远程 Streamable HTTP 和老式 HTTP+SSE 端点（不在本机拉起 stdio 子进程）。入口是后台「MCP 工具 → 外部 MCP 服务」，粘贴 `mcpServers` JSON 或单个服务对象，填可选备注名；`type` 支持 `streamable_http`、`http` 和 `sse`，SSE 服务的 token 可放在 URL query 中：

- 备注名只用于后台列表与工具来源展示，留空则显示服务名称；服务名称仍保持唯一，工具 id 也不受影响；
- 平台自带的 OH Hub 在「内置 MCP 服务」入口管理（端点与 `OH_HUB_MCP_URL` 一致的服务自动归入），其工具来源标记为「内置 MCP」，其余服务为「外部 MCP」；
- 保存前必须探活：`initialize` → `tools/list` 通了才落库，连不上直接报错、不留半成品；
- 探测到的工具默认**全部不启用**，逐个勾选后才进入场景候选池，远端自己加工具不会污染模型可选面；
- 工具 id 形如 `ext_<6 位服务片段>_<远端工具名>`，服务改名不影响 id；重新同步只更新说明与入参，远端下线的工具标为「远端已下线」并自动停用；
- 认证请求头用 `OH_SECRET_KEY` 加密入库，界面只回显掩码；
- 外部工具的结果模式固定为 `reference`（需大模型整理），远端文本不直接当最终回复；
- 工具快照按 `OH_MCP_EXT_REFRESH_SECONDS` 周期重建，后台增删改会立即重建。

代码入口：`app/mcp/ext_client.py`（JSON-RPC 客户端）、`app/mcp/ext_tools.py`（注册表动态工具）、`app/services/mcp_servers.py`（CRUD 与同步）。

### 新增一个场景插件（①/②/⑤）

1. 实现 handler：从 `arguments` 取契约字段与 `plugin_config`，返回 `plugin_payload(...)`；
2. 定义 `McpToolDefinition`，设置 `capability_type="handler"`、`hidden_from_search=True`、`plugin_type` 三选一；
3. 注册到 `ALL_MCP_TOOLS`。

**红线**：管道骨架 `app/pipeline/` 只认识槽位键与契约字段，不认识任何业务工具、词表或话术；业务语义必须落在插件里。

### MCP 协议入口

`POST /api/mcp` 实现 JSON-RPC 2.0 的 `initialize` / `ping` / `tools/list` / `tools/call`，
与后台、管道共用同一份 `MCP_TOOLS` 注册表。鉴权二选一：

- `Authorization: Bearer <admin JWT>`；
- `X-MCP-Key: <OH_MCP_API_KEY>`（适合无法走后台登录的 MCP 客户端）。

### Token 统计运维 MCP（`/api/usage-mcp`）

给运维 Agent 暴露的一套用量 / 预警工具，协议与鉴权同上。同一批工具也注册在主工具目录中，可在后台「MCP 工具」页查看并绑定到场景；独立端点则适合不建场景、直接用机器凭证调用。注意这些工具是全局视角，绑定到面向终端用户的场景前请先确认数据边界。工具参数统一使用 `YYYY-MM-DD` 日期：

| 工具 | 作用 |
|---|---|
| `usage_summary` | 指定区间的 Token 总量、输入/输出/缓存/推理、请求数、调用数、金额、环比与预算超限提示 |
| `usage_breakdown` | 按 `agent / scenario / model / call_point / user` 拆解 Token 消耗排行与占比 |
| `usage_budget_list` | 查询预警配置、计量单位、收件邮箱、当前周期已用量、是否超限/已告警 |
| `usage_budget_upsert` | 创建或按自然键更新预算预警（全局 / Agent / 场景 / 模型转发 × 日 / 月），支持按金额或 Token 设上限，设置 `notify_emails` |
| `usage_alert_list` | 查询预警邮件记录（预算 ID、发送状态、触发日期过滤） |
| `usage_alert_test_email` | 向指定邮箱发送预警通道测试邮件，可选 `budget_id` 带真实用量快照 |

MCP 客户端配置示例：

```json
{
  "mcpServers": {
    "ocean-usage": {
      "type": "streamable_http",
      "url": "http://127.0.0.1:8000/api/usage-mcp",
      "headers": {"X-MCP-Key": "<OH_MCP_API_KEY>"}
    }
  }
}
```

### 后台运营 MCP（`OH运营` 标签）

把 admin 后台中适合 Agent 直接操作的能力封装成 `ops_*` 工具，与 `usage_*` 一起在后台「MCP 工具」页打上 `OH运营` 标签，由运营显式绑定到场景；不绑定就不会进入任何场景候选池。写操作只覆盖创建/更新、场景绑定、知识库重试/重建、模型路由、API Key 启停和外部 MCP 同步，删除类、管理员与凭证类操作不开放。数量类问题统一走 `ops_entity_count`（按实体 + 时间窗口统计新增/累计/环比/按天序列）；活跃度排行走 `ops_activity_rank`；运行排障走 `ops_run_list` / `ops_session_turns`；用量趋势与请求明细走 `ops_usage_timeseries` / `ops_usage_requests`。明细列表文本最多 20 条并带 `total`/`has_more`，绑定了 `ops_*`/`usage_*` 的场景会在运行时系统提示词里自动追加「先聚合、少量明细、禁止翻页穷举」的数据纪律。运营工具带 `crossScenario` 注解，管道不会把运营场景自身的 `scenario_id`/`session_id` 注入成筛选条件；需要限定范围时必须由模型显式传入。

工具清单、逐模块适配性判定与安全边界见 `app/mcp/admin_ops*.py` 源码。

后续新增能力已按同一规范补齐为 `ops_*` 工具（同样打 `OH运营` 标签、默认不绑定）：

- 应用编排：`ops_app_list` / `ops_app_upsert`、`ops_scenario_app_toggle`、`ops_scenario_install_defaults`
- 场景暴露为 MCP：`ops_scenario_expose`
- 终端应用与版本发布：`ops_terminal_app_list` / `ops_terminal_app_upsert` / `ops_terminal_app_set_active`、`ops_release_list` / `ops_release_set_published`
- MCP 服务 / 发布组 / 工具包 / 租户插件：`ops_mcp_group_list` / `ops_mcp_group_upsert`、`ops_mcp_server_upsert` / `ops_mcp_server_set_active`、`ops_zipkit_package_list` / `ops_zipkit_package_control` / `ops_zipkit_package_logs`、`ops_tenant_plugin_list` / `ops_tenant_plugin_control` / `ops_tenant_plugin_logs`
- 模型与转发：`ops_model_routing`、`ops_model_provider_set_active`、`ops_model_provider_test`、`ops_model_binding_delete`、`ops_model_prices_refresh`、`ops_relay_usage_summary` / `ops_relay_usage_breakdown` / `ops_relay_usage_requests`、`ops_deepseek_balance_overview`、`ops_api_key_update`
- 终端用户与会话：`ops_enduser_memory` / `ops_enduser_memory_delete`、`ops_account_list` / `ops_account_set_status`、`ops_session_bind_user`、`ops_session_turn_trace`、`ops_trace_score_list` / `ops_trace_score_detail`、`ops_email_audit_list`、`ops_skill_set_active`
- 知识库与定时任务：`ops_knowledge_embeddings_update`、`ops_knowledge_file_confirm`、`ops_scheduled_task_list` / `ops_scheduled_task_result_list`

## 客户端版本发布（App / 工作站）

App APK 与工作站安装包存 OSS，后台「业务 → 终端管理」可视化发布，客户端设置页「检查更新」自助升级。
包体不经应用服务器（server 出网仅 2 Mbps），走浏览器/脚本直传 OSS。

```text
GET  /open/v1/app/latest                           # 最新 APK 版本（免鉴权）
GET  /open/v1/workstation/latest?arch=arm64        # 最新工作站版本（免鉴权）
GET  /open/v1/download/{platform}/{arch}/latest    # 固定下载地址，302 跳 OSS 签名链接
POST /api/client-releases/upload-policy            # 换直传凭证（发布令牌或管理员）
POST /api/client-releases/releases                 # 落库（发布令牌或管理员）
```

AI agent / 构建脚本用专用发布令牌一条命令发布（只解锁上传与落库，读版本记录与下架仍需管理员）：

```bash
export OH_RELEASE_PUBLISH_TOKEN=...
python -m app.scripts.publish_release --platform mac --arch arm64 \
  --version-name 0.2.0 --notes "..." --file "release/xxx.dmg"
```

完整流程、版本号规则、dry-run 建议与排障见 [发布客户端版本](docs/发布客户端版本.md)。

## Token 统计

计量层旁路记录，不参与管道决策：模型构造入口统一包一层 `MeteredChatModel`，从 LangChain `usage_metadata` 读 token；`ChatService.run()` 建立请求作用域，请求结束时一次性写入 `oh_llm_usage_event` 与 `oh_agent_request_usage`。后台连通性探测与 `/api/mcp` 直调不计入。

**统计口径**

- 时区 `OH_USAGE_TIMEZONE`（默认 `Asia/Shanghai`）；日/周（周一起）/月分桶在写入时预计算，查询不依赖数据库方言函数。
- token 与金额汇总**所有事件**（含部分失败但已产生 token 的调用）；`requests` 只计成功请求；`llm_calls` 计所有事件；`fallback_calls` / `missing_usage_calls` 按事件标记统计。
- 上游不返回 usage 时标记 `usage_missing`，不按字符估算。
- 金额 = `input_tokens × 输入单价 + output_tokens × 输出单价`，单价在后台「模型管理」按「元 / 百万 token」录入；落库用整数微元（1e-6 CNY）并按调用时快照，改价不影响历史金额；币种固定 CNY。

**预算告警**：`oh_token_budget` 支持全局 / Agent / 场景 / 模型转发 × 日 / 月，每条预算可选计量单位：金额（`limit_micro`，元）或 Token（`limit_tokens`，最小 1k）；请求结束后评估，达到上限（`used_micro >= limit_micro` 或 `used_tokens >= limit_tokens`）时写一条 `(budget_id, period_key)` 唯一告警，站内标红；配置 SMTP 后异步发邮件（失败只记录 `send_status`，不影响对话）。

**SMTP 配置**：`OH_SMTP_HOST` 为空 = 只站内标红（`send_status=skipped`）；`OH_SMTP_PORT` / `OH_SMTP_USERNAME` / `OH_SMTP_PASSWORD` / `OH_SMTP_FROM` / `OH_SMTP_USE_SSL` / `OH_SMTP_TIMEOUT_SECONDS` 见 `.env.example`，密码只从环境变量注入。

**页面**：管理端「Token 统计」页（`/usage`）含总量指标卡、趋势图（内联 SVG）、Agent / 场景 / 调用点 / 模型 / 用户排行、请求明细与预算管理；概览页显示今日 / 本月 token 与预算告警；会话详情中 assistant 消息显示单轮 token 与金额。

## Langfuse 链路追踪

每次 `/api/chat` 生成一个 32 位 `trace_id`，请求结束后按 `route_trace` 的 `elapsed_ms` / `duration_ms` 回填精确起止时间，上报到 Langfuse；`trace_id` 写入 `oh_pipeline_run.trace_id` 与首条 assistant 消息的 `trace` JSON，供后台按轮次反查。

- **写入双协议**：`OH_LANGFUSE_API_FLAVOR=auto` 时探测服务端版本，v4 走 `POST /api/public/otel/v1/traces`（OTLP/JSON），v3 走 `POST /api/public/ingestion`；也可显式固定 `v3` / `v4`。
- **读取双协议**：v4 用 `GET /api/public/v2/observations?traceId=`，v3 用 `GET /api/public/traces/{id}`，后端统一归一化成同一份 observation DTO。
- **上报内容**：根 span（用户输入 / 回复 / agent / scenario / action）、每个 `route_trace` 阶段 span、`tool:<name>` 工具 span、每次 LLM 调用的 generation（模型、token、耗时、提示词与回复原文，按 `OH_LANGFUSE_MAX_CHARS` 截断）。
- **失败策略**：上报失败只打 warning，不影响对话与落库；后台 Trace 视图强依赖 Langfuse，未配置或不可用时直接在页面报错，不做本地回退。
- **后台页面**：`/sessions/:id` 为会话整页详情（按轮次分组的历史消息）；`/sessions/:id/trace?turn=N` 为 Trace 视图（指标卡、执行链路、右侧该轮会话内容）。

相关环境变量：`OH_LANGFUSE_ENABLED` / `OH_LANGFUSE_HOST` / `OH_LANGFUSE_PUBLIC_KEY` / `OH_LANGFUSE_SECRET_KEY` / `OH_LANGFUSE_API_FLAVOR` / `OH_LANGFUSE_TIMEOUT_SECONDS` / `OH_LANGFUSE_MAX_CHARS`，见 `.env.example`。

## 测试

```bash
uv run pytest -q
```

覆盖：六段管道主干（① 守门员 / ② 候选加载 / ③ 计划器 / ④ 执行器 / ⑤ 审查器 / ⑥ SSE 收口）、工具注册表与槽位绑定、工具重试、JWT 登录与装配 API、LLM 路由与后台 CRUD、知识库工具、用户记忆与会话状态、Open API 鉴权/对话/Key、用量统计、MCP Hub 与外部 MCP、模型转发、企业/保险箱/协作/定时任务/客户端发布等。约 195 个用例，作为每次 push 的核心回归集。

## API 摘要

```text
POST /api/auth/login | GET /api/auth/me | POST /api/auth/change-password
GET|POST /api/admin-users, PUT|DELETE /api/admin-users/{id}
POST /api/admin-users/{id}/reset-password | GET /api/admin-users/permissions
GET|POST /api/agents, GET|PUT|DELETE /api/agents/{id}
GET|POST /api/scenarios, GET|PUT|DELETE /api/scenarios/{id}
GET|POST /api/skills, PUT|DELETE /api/skills/{id}
GET|POST /api/knowledge/bases, PUT|DELETE /api/knowledge/bases/{kb_id}
GET /api/knowledge/bases/{kb_id}/files           # 含每个文件的处理状态与 x/y 切片进度
POST /api/knowledge/bases/{kb_id}/files          # multipart：校验后排队即返回，解析/切片/向量化在后台任务里跑
POST /api/knowledge/bases/{kb_id}/files/{file_id}/retry
DELETE /api/knowledge/bases/{kb_id}/files/{file_id}
GET /api/knowledge/bases/{kb_id}/files/{file_id}/chunks   # 切片预览（从 Meilisearch 读）
POST /api/knowledge/bases/{kb_id}/search         # 召回测试：top_k / semantic_ratio 可临时覆盖
POST /api/knowledge/bases/{kb_id}/reindex        # 异步重建，进度看文件列表
GET /api/tools
GET /api/llm/providers | POST /api/llm/providers | PUT|DELETE /api/llm/providers/{id}
POST /api/llm/providers/{id}/test | POST /api/llm/providers/import-env
GET|POST /api/llm/bindings | PUT|DELETE /api/llm/bindings/{id}
GET /api/llm/routing | POST /api/llm/refresh
GET|POST /api/scenarios/{id}/tools
DELETE /api/scenarios/{id}/tools/{binding_id}
POST /api/scenarios/{id}/tools/defaults
GET|POST /api/scenarios/{id}/skills, DELETE /api/scenarios/{id}/skills/{binding_id}
POST /api/chat, POST /api/chat/stream   # SSE: run/status/step/delta/message/done/error
POST /api/chat/runs                     # 创建运行并立即返回 run_id/session_id，后台执行
GET /api/chat/runs/{run_id}             # 运行快照（running/done/error/aborted）
GET /api/chat/runs/{run_id}/events      # SSE 订阅，支持 last_event_id 重放
POST /api/chat/runs/{run_id}/cancel     # 取消本轮（aborted，用量仍入账）
GET /api/sessions, GET|DELETE /api/sessions/{id}
GET /api/sessions/{id}/turns                     # 按轮次分组的历史消息（?limit=&before=&with_messages= 分页懒加载）
GET /api/sessions/{id}/turns/{index}/trace       # 从 Langfuse 读取该轮 trace
GET /api/dashboard/summary
GET /api/usage/summary | GET /api/usage/timeseries | GET /api/usage/breakdown
GET /api/usage/requests | GET /api/usage/requests/{request_id}
GET /api/usage/sessions/{session_id}
GET|POST /api/usage/budgets, PUT|DELETE /api/usage/budgets/{id}
GET /api/usage/budgets/status | POST /api/usage/budgets/{id}/test-email
POST /api/mcp                       # MCP JSON-RPC: initialize / tools/list / tools/call
POST /api/usage-mcp                 # 运维 MCP：Token 用量查询 / 预算预警 / 测试邮件
GET|POST /api/mcp-servers, PUT|DELETE /api/mcp-servers/{id}
POST /api/mcp-servers/{id}/sync     # 重新探测远端工具
POST /api/mcp-servers/{id}/authorize    # OAuth 服务：生成授权链接
PATCH /api/mcp-servers/{id}/tools/{tool_row_id}   # {enabled: bool} 勾选放开
GET /api/mcp-oauth/callback         # OAuth 回调（公开，state 单次消费）
GET|POST /api/api-keys, PUT /api/api-keys/{id}
POST /api/api-keys/{id}/revoke|activate
GET /api/api-docs                   # 实时扫描 /open/v1 生成对外接口文档
```

### 权限与数据范围

- `role=superuser` 的账号拥有全部权限、全部 Agent 范围；`/api/admin-users`、`/api/api-keys`、`/api/api-docs` 仅超级管理员可访问。
- 普通管理员按 `查看/操作` 权限点授权；勾选 Agent / Token 统计 / 会话 / 调试相关权限时，必须同时选择可访问的 Agent。场景权限完全跟随所属 Agent。
- Agent 范围同时作用于 Agent 列表、场景、会话记录、Agent 调试、Token 统计、预算与用户管理；越权接口返回 403。
- 用户管理权限（`enduser:view/manage`）必须配合 Agent 范围；普通管理员只能看到使用过其范围内 Agent 的用户。用户使用 Agent 时写入 `oh_end_user_agent`，启动时从历史 `oh_session` 自动回填。
- 会话在创建时固定 Agent 与场景；中途切换 Agent 或场景会被拒绝，需要新建会话。
- `POST /api/mcp` 仍支持 `X-MCP-Key` 机器凭证；Bearer 分支仅超级管理员可用。

## 对外 API（`/open/v1`）

后台接口继续使用管理员 Bearer JWT；对外接口使用 API Key，两者路径和字段风格完全隔离。`GET /health` 与 `GET /open/v1/health` 不校验任何凭证，用于容器探针或业务方连通性检测。

```text
GET  /open/v1/health                        # 健康检查（无需 API Key，不访问数据库）
POST /open/v1/agent/chat                    # 非流式对话
POST /open/v1/agent/chat/stream             # SSE 流式对话（断连不中止，可凭 runId 续看）
POST /open/v1/agent/attachments             # 上传图片/文件，返回 key 供对话消息携带
POST /open/v1/agent/runs                    # 创建运行，立即返回 runId/sessionId
GET  /open/v1/agent/runs/{runId}            # 运行快照
GET  /open/v1/agent/runs/{runId}/events     # SSE 订阅（支持 lastEventId 重放）
POST /open/v1/agent/runs/{runId}/cancel     # 取消运行
POST /open/v1/agent/users/resolve           # 解析业务 userId -> 当前 Key 下的 endUserId（幂等 ensure）
GET  /open/v1/agents                        # 当前 Key 可用的 Agent 列表
GET  /open/v1/agents/{agentId}/roles        # 指定 Agent 下当前 Key 可用的场景（roleId）列表
GET  /open/v1/users/{userId}/sessions       # 按用户分页查历史会话
GET  /open/v1/sessions/{sessionId}/messages # 按会话分页查历史消息
DELETE /open/v1/sessions/{sessionId}        # 逻辑删除会话（用户侧不再可见，数据保留）
WS   /open/v1/agent/chat/ws                 # WebSocket 多轮对话
```

- 鉴权：`X-API-Key: oh_xxx`；WebSocket 优先 Header，浏览器等客户端可用 `?apiKey=` 兜底。`/open/v1/health` 是唯一免鉴权的对外接口。
- 对话请求统一用 `agentId` + `roleId`（`roleId` 即内部场景 ID），另带 `userId`、`message`、可选 `sessionId`；`message` 上限 4000 字符（`OH_CHAT_MESSAGE_MAX_CHARS`），超限直接返回 422；对外 JSON 字段统一 camelCase。
- 思考强度：对话请求可带可选 `reasoningLevel`（`off` / `low` / `medium` / `high`），按**轮**覆盖模型配置，作用于本轮所有 LLM 调用；省略或传 `null` 时沿用模型配置。模型已设置显式思考强度时以模型配置为准、此字段不生效；仅模型思考控制为「默认」时生效。该字段需要 API Key 勾选「允许控制思考强度」，否则传具体值返回 `403 {"detail":"思考模式不可变"}`。无法识别思考参数格式的自定义模型会静默跳过。
- 多模态：先 `POST /open/v1/agent/attachments`（multipart：`file` + `userId`）上传图片或文件，把返回的 `key` 放进对话请求的 `attachments` 数组；`message` 与 `attachments` 至少给一个。单条消息最多 6 个附件、最多 3 张图片，类型与大小受 `OH_CHAT_ATTACHMENT_*` 控制，上传依赖 OSS 配置。
- `GET /open/v1/agents` 与 `GET /open/v1/agents/{agentId}/roles` 只返回当前 Key 已授权的 Agent 与场景（停用的会带 `isActive=false` 返回），可直接用于端上选择器。
- 分页统一 `offset` + `limit`（最大 100），响应带 `total` + `hasMore`。
- `userId` 按 API Key 隔离：同一 Key 下同一 `userId` 稳定映射到同一个端用户，不同 Key 互不影响。
- API Key 在后台「API Key」菜单创建，可动态勾选可调用接口、可对话 Agent 和场景、是否允许控制思考强度；明文只在创建时展示一次，库里只存 SHA-256 哈希；吊销后立即失效。
- 「API 文档」菜单由后端实时扫描 `/open/v1` 路由生成（`GET /api/api-docs`），新增/删除/修改对外路由后刷新即可看到变化。

相关环境变量：

```text
OH_OPEN_API_PREFIX=/open/v1
OH_OPEN_API_BASE_URL=          # 文档中展示的完整地址；空则用前缀
OH_API_KEY_TOUCH_SECONDS=60    # last_used_at 写入节流
```

### 终端用户身份（`u_` / `x_`）

- 内部用户（后台新建 / 后台对话留空自动创建）：`id = u_ + 32 位 hex`，`external_ref`、`api_key_id` 为空。
- 外部用户：`id = x_ + HMAC-SHA256(secret, api_key_id + ":" + 业务 userId)[:32]`，同时落 `external_ref`（业务 id 原文）与 `api_key_id`（映射作用域）。
- 同一业务 `userId` 在不同 API Key 下会得到不同 `end_user`；业务 id 只做 NFKC 归一化与首尾裁剪，不转小写。
- 开放接口 `POST /open/v1/agent/users/resolve`（operationId `openResolveUser`）按当前 Key 幂等 ensure 用户；返回 `created` 表示是否本次新建。
- 后台对话调试用户默认固定为当前管理员：以业务 id `admin:{管理员ID}` 在作用域 `admin_debug`（内置「后台调试（内部）」，默认选中）或某个真实 API Key 下解析为平台用户，界面无需填写用户 ID；接口仍支持直接传内部 id 或业务 id。`GET /api/chat/scopes` 返回内置作用域与全部启用中的 Key（仅 id/name）。
- `admin_debug` 不是真实 Key，也不参与开放接口鉴权：后台调试创建的用户与会话与任何对外 Key 相互隔离；需要复现某个线上用户时，在作用域里选对应真实 Key。
- 用户管理支持按 `user_ref` 精确搜索：`u_/x_` 内部 id 精确命中，其他值按 `external_ref` 跨作用域匹配并展示 Key 名称（`admin_debug` 显示为「后台调试（内部）」）。
- 映射密钥：`OH_USER_ID_HASH_SECRET`（生产必填，32 字节以上随机串）。为空时新建外部映射返回 503；已有映射的只读查询不受影响。轮换密钥前先评估：已有映射靠 `external_ref` 仍可查，但同业务 id 新用户会得到新 `x_` id。

### 终端用户账号（App / 工作台登录）

- 账号接口挂在 `/account/v1/auth/*`（`OH_ACCOUNT_API_PREFIX`）：`code`（邮箱验证码）、`register`（邮箱注册）、`login`（邮箱或手机号 + 密码）、`refresh`（刷新临时 token）、`logout`、`me`、`password/reset`（邮箱验证码重置）、`password`（登录态改密）、`phone/bind`（占位，返回 501 敬请期待）。
- 账号用户 = 一条 `oh_end_user`（`u_` 形态，`external_ref`/`api_key_id` 为空）+ 一条 `oh_end_user_account`（昵称、邮箱、手机号、密码哈希）。旧 `x_`/`ohapp_` 用户不受影响，旧 Key 直连继续可用。
- 登录成功签发 `ohu_` 前缀的不透明临时 token（默认 30 天，刷新链绝对上限 90 天，`OH_ACCOUNT_TOKEN_TTL_DAYS` / `OH_ACCOUNT_TOKEN_MAX_FAMILY_DAYS`）；库中仅存 SHA-256。前端在剩余不足 10 天时调用 `POST /account/v1/auth/refresh`，旧 token 立即吊销。
- 客户端访问私有数据只需 `Authorization: Bearer ohu_...`：后端校验 token 后读取环境变量 `OH_ACCOUNT_DEFAULT_API_KEY` 对应的 API Key（App 与工作台共用一把，能否用于工作台由该 Key 的 `workstation_enabled` 开关决定），沿用其权限、Agent 白名单与限额，用户对 Key 无感知。默认 Key 未配置或失效时账号请求返回 503，不影响第三方 Key 直连。
- 账号用户在 `/open/v1` 仍传 `userId`（须等于 `oh_end_user.id`，不匹配 403）；`/v1/me` 返回账号昵称与邮箱。登录/刷新请求里的 `client` 区分 `app` 与 `workstation`，跨端 token 返回 401。

### 对话附件与私有桶

- 管理端「对话调试」支持粘贴、拖拽或点选上传图片/文件（png/jpg/jpeg/webp/gif/pdf/docx/xlsx/csv/txt/md/json，单文件默认 10MB、单条消息最多 6 个）。
- 上传走后端代理 `POST /api/chat/attachments`，必须指定真实用户（内部 id 或业务 id + 作用域），不创建匿名目录；key 规则 `{end_user_id}/uploads/{ts}-{rand}-{name}`。
- 消息只持久化 OSS key 与元数据，**不保存 signed URL**；会话详情、历史回放与每轮上下文都按需重新签名，避免私有桶临时 URL 过期。
- 生产使用私有桶：`OH_OSS_PUBLIC_READ=false`；附件 URL 有效期取 `min(OH_CHAT_ATTACHMENT_URL_EXPIRES_SECONDS, OH_OSS_SIGNED_URL_EXPIRES_SECONDS)`。
- 图片直读依赖 ⑥ 回复收口绑定模型开启「支持图片输入（OpenAI image_url）」（`oh_llm_provider.vision_supported`）。未开启或视觉调用失败时自动降级为 URL 文本，并在 trace 标记 `vision_skipped` / `vision_input_failed`。

相关环境变量：

```text
OH_USER_ID_HASH_SECRET=              # 必填；外部 user_id 的 HMAC 密钥
OH_CHAT_ATTACHMENT_MAX_BYTES=10485760
OH_CHAT_ATTACHMENT_MAX_PER_MESSAGE=6
OH_CHAT_ATTACHMENT_MAX_IMAGES=3
OH_CHAT_ATTACHMENT_ALLOWED_EXTENSIONS=png,jpg,jpeg,webp,gif,pdf,docx,xlsx,csv,txt,md,json
OH_CHAT_ATTACHMENT_URL_EXPIRES_SECONDS=600
```

### 升级步骤（含老数据清理）

1. 在目标环境配置 `OH_USER_ID_HASH_SECRET` 与私有桶相关 `OH_OSS_*`。
2. 停写后端并备份目标表（表结构见 `docs/db/schema.sql`）。
3. 先 dry-run，再执行清理脚本（不可逆；脚本强制要求备份文件、停写 cutoff 与 `--yes`）：
   ```bash
   uv run python -m app.scripts.cleanup_legacy_end_users --dry-run --cutoff 2026-11-05T00:00:00Z
   uv run python -m app.scripts.cleanup_legacy_end_users --yes --cutoff 2026-11-05T00:00:00Z --backup-file /path/to/dump.sql
   ```
4. 重启服务，确认 9 张目标表计数为 0，新建会话/用户正常。
5. 在「API Key 管理」给需要映射能力的存量 Key 手工勾选 `openResolveUser`（不会自动扩权）。
6. 给 ⑥ 回复收口绑定的模型开启「支持图片输入」，并确认该模型实际支持视觉。

## SSE 事件

| event | 载荷 |
|---|---|
| `run` | `{run_id, session_id, user_id, user_created, status}`（run 订阅首帧） |
| `status` | `{stage, message}` |
| `step` | 管道 route_trace 单条（含 `stage` / `duration_ms` / `elapsed_ms`） |
| `delta` | `{text, segment_id, intent_type, index}` |
| `message` | `{content, segment_id, intent_type, action, suggested_reply}` |
| `done` | `{session_id, message_ids, action, status, duration_ms, trace, request_id, usage}`；`status=done/aborted` |
| `error` | `{message, status}` |

> 以上是后台 `/api/chat/stream` 的事件（首帧为 `run`，携带 `runId`；各帧带 `id: <seq>`）。对外 `/open/v1/agent/chat/stream` 使用 camelCase 载荷，事件为 `run` / `status` / `delta` / `message` / `done` / `error`；场景开启「展示执行过程」时还会推送脱敏后的 `step` / `thinking`。长静默阶段服务端会发送 SSE 注释帧 `: keep-alive` 保活（`OH_SSE_HEARTBEAT_SECONDS`，默认 10 秒，0 关闭）。

### 运行（run）语义

- 一轮对话在返回 `runId` 之前就写入会话、用户消息与 run 记录，因此刷新/切走不会丢会话。
- SSE 帧带 `id: <seq>`；断开只是取消订阅，后台继续执行。重连时把最后收到的序号作为 `last_event_id`（对外 `lastEventId`）传给 events 接口即可从断点续看。
- `done`/`error` 之后 run 进入终态；`POST .../cancel` 会中止执行并标记 `aborted`，已产生的 token 用量仍会入账。
- 服务重启时，仍处于 `running` 的 run 会在启动阶段收口为 `aborted`，并补一条终止事件供重连读取。

## 许可协议

本项目基于 [Apache License 2.0](LICENSE) 开源。
