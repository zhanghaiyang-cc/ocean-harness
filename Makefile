.PHONY: db install init dev dev-hub test lint

db:
	docker compose up -d --wait mysql meilisearch

install:
	uv venv --python 3.11
	uv pip install -e ".[dev]"

init: db
	uv run python -m app.scripts.init_db --seed

dev:
	uv run honcho start -f Procfile

dev-hub:
	uv run python -m mcp_hub

test:
	uv run pytest -q

lint:
	uv run ruff check app tests
