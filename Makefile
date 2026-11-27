# One-word commands for running ConcallIQ with plain Python (needs uv and Node 20+).
# With Docker instead: docker compose up --build

.DEFAULT_GOAL := help
.PHONY: help setup run dev dev-backend dev-frontend test coverage lint build samples

FRONTEND_DIST := frontend/dist/index.html

help: ## list the targets
	@grep -E "^[a-z-]+:.*## " $(MAKEFILE_LIST) | awk -F ":.*## " '{printf "  make %-14s %s\n", $$1, $$2}'

setup: ## install the Python (.venv) and frontend (node_modules) dependencies
	uv sync
	cd frontend && npm install

run: $(FRONTEND_DIST) ## everything in one process on :8000: pipeline, API, WebSocket, UI
	uv run python -m concalliq run

$(FRONTEND_DIST): # the UI is built only if it is not built yet (e.g. a fresh clone)
	cd frontend && (test -d node_modules || npm ci) && npm run build

build: ## (re)build the UI into frontend/dist
	cd frontend && (test -d node_modules || npm ci) && npm run build

dev: ## backend + Vite dev server (hot reload, :5173); no Gemini key: spends no quota
	$(MAKE) -j2 dev-backend dev-frontend

dev-backend:
	GEMINI_API_KEY= uv run python -m concalliq run

dev-frontend:
	cd frontend && (test -d node_modules || npm ci) && npm run dev

test: ## Python tests (pytest) and UI tests (vitest)
	uv run pytest
	cd frontend && (test -d node_modules || npm ci) && npm test

coverage: ## both test suites with coverage reports
	uv run pytest --cov --cov-report=term-missing
	cd frontend && (test -d node_modules || npm ci) && npm run test:coverage

lint: ## ruff and eslint
	uv run ruff check .
	cd frontend && npm run lint

samples: ## copy the latest summaries (full Flash models only) into samples/; no LLM call
	uv run python scripts/make_samples.py
