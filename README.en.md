# Ocean Harness

An assembly-based **Agent framework built on a six-stage ReAct pipeline**: explicit, observable, and pluggable.

[![CI](https://github.com/zhanghaiyang-cc/ocean-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/zhanghaiyang-cc/ocean-harness/actions/workflows/ci.yml)
[![Demo](https://img.shields.io/badge/Demo-www.zhanghy.cc-0e7490)](https://www.zhanghy.cc/)
[![Admin](https://img.shields.io/badge/Admin-ocean--harness--admin-2f6f8f)](https://github.com/zhanghaiyang-cc/ocean-harness-admin)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

English | [简体中文](README.md) · [Live Demo](#live-demo) · [Highlights](#highlights) · [Architecture](#architecture) · [Quick Start](#quick-start)

## Live Demo

Try it online at **[https://www.zhanghy.cc/](https://www.zhanghy.cc/)** — browse the system architecture, download the desktop/mobile clients, or sign in to the web chat to experience the full pipeline without deploying anything locally.

Companion admin console: [zhanghaiyang-cc/ocean-harness-admin](https://github.com/zhanghaiyang-cc/ocean-harness-admin).

## Highlights

- **Six-stage ReAct pipeline**: ① Gatekeeper → ② Tool & skill selection → ③ Planner → ④ Executor → ⑤ Reviewer → ⑥ Reply finalizer. Every step is observable and traceable.
- **Fixed stages + two pluggable slots**: stages ②–⑤ are built in; only ① Gatekeeper and ⑥ Reply finalizer are pluggable (⑥ ships both async-task and SSE implementations).
- **Assembly-based modeling**: Agent → Scenario → bind tools / skills / ①⑥ slot plugins — all from the admin console, with no framework code changes per scenario.
- **MCP-first tool ecosystem**: tools are self-contained `McpToolDefinition` objects; `mcp_hub/` runs external-API tools in a separate process; zipkit packages run in isolated venvs and support hot upgrades.
- **Knowledge base + multimodal RAG**: Meilisearch keyword + vector hybrid retrieval, document/image ingestion, smart chunking and optional reranking.
- **Explicit parallelism + multi-phase planning**: `parallelSafe` read-only steps run in parallel; the planner can request continuation phases.
- **Admin console + observability**: manage agents, scenarios, tools, models and knowledge bases; debug SSE streams; replay sessions and pipeline traces; optional Langfuse tracing.
- **Any OpenAI-compatible LLM**: works with OpenAI-style endpoints and DashScope, with per-model pricing and usage accounting.

> Scope note: RPA/messaging runtimes and external gRPC dependencies are intentionally outside this repository. Langfuse is optional.

## Architecture

```mermaid
flowchart LR
    USER[Users / App / Workstation / Admin] --> API[FastAPI service<br/>/api · /open/v1 · /account]
    subgraph PIPE[Six-stage ReAct pipeline]
        direction LR
        G[① Gatekeeper<br/>pluggable] --> S[② Tool & skill selection] --> PL[③ Planner] --> EX[④ Executor] --> RV[⑤ Reviewer] --> F[⑥ Reply finalizer<br/>pluggable]
    end
    API --> G
    EX --> TOOLS[MCP tool registry]
    TOOLS --> HUB[MCP Hub process<br/>search · maps · travel · shopping · host]
    TOOLS --> KB[Knowledge base<br/>Meilisearch hybrid retrieval]
    TOOLS --> EXT[External MCP servers / zipkit packages]
    API --> DB[(MySQL 8)]
    API -.optional.-> LF[Langfuse tracing]
```

## Tech Stack

| Layer | Choice |
|---|---|
| HTTP | FastAPI + Uvicorn (native SSE) |
| Storage | SQLAlchemy 2.0 async + MySQL 8 (SQLite for tests) |
| Retrieval | Meilisearch 1.13 (hybrid keyword + vector search) |
| Config / validation | Pydantic v2 + pydantic-settings |
| LLM | LangChain + any OpenAI-compatible endpoint |
| Auth | bcrypt + JWT |
| Admin UI | React 18 + TypeScript + Vite + Ant Design 5 |

## Quick Start

Prerequisites: Docker, Python 3.11+, and [uv](https://docs.astral.sh/uv/).

```bash
# 1. Start MySQL (host port 3307) and Meilisearch (host port 7701)
docker compose up -d --wait mysql meilisearch

# 2. Configure environment
cp .env.example .env
# Edit .env and set at least OH_LLM_API_KEY / OH_LLM_BASE_URL / OH_LLM_MODEL

# 3. Install dependencies
uv venv --python 3.11
uv pip install -e ".[dev]"

# 4. Create tables and seed demo data (admin / admin123)
uv run python -m app.scripts.init_db --seed

# 5. Start the API server
uv run ocean-harness
# or: uv run uvicorn app.main:app --reload --port 8000
```

Then start the admin console from the [ocean-harness-admin](https://github.com/zhanghaiyang-cc/ocean-harness-admin) repo (`npm install && npm run dev`, proxying `/api` to `http://localhost:8000`).

If `OH_LLM_API_KEY` is empty, add a provider and set the default model in the admin console under **Models**. Knowledge base features additionally need a default embedding model configured there.

## Repository Layout

```text
app/          FastAPI app, six-stage pipeline, MCP tools, services, routes
mcp_hub/      Standalone MCP hub process exposing external API tools
zipkit/       MCP tool-package runtime (isolated venv, hot reload)
docs/         Database schema, protocol docs, release notes
evals/        Evaluation cases, checks and baselines
tests/        Pytest regression suite
deploy/       Nginx / systemd / blue-green deployment templates
```

Detailed Chinese documentation (all configuration keys, API reference, SSE events, knowledge base internals, etc.) lives in the [Chinese README](README.md).

## Related Projects

- [ocean-harness-admin](https://github.com/zhanghaiyang-cc/ocean-harness-admin) — React admin console for agents, scenarios, tools, models, knowledge bases and traces.
- [ocean-harness-app](https://github.com/zhanghaiyang-cc/ocean-harness-app) — Android client built with Kotlin and Jetpack Compose.
- [ocean-harness-workstation](https://github.com/zhanghaiyang-cc/ocean-harness-workstation) — Desktop workstation built with Electron, React and ACP.
- [https://www.zhanghy.cc/](https://www.zhanghy.cc/) — Official website and live demo.

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
