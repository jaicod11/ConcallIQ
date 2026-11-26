# ConcallIQ: instructions for every Claude session

Take-home project (Full Stack Intern, Finosauras Tech). Real-time pipeline: watch NSE/BSE
announcements for concall transcripts of a watchlist → download PDF → extract text → faithful
Gemini summary (JSON + Markdown, map-reduce for 15–40+ pages) → REST API + WebSocket + React UI.
Runs unattended from one command. Judged on: end-to-end, real-time detection, robustness
(failures, weird PDFs, rate limits, missing data), summary faithfulness, clean code, README.

The work is done in phases. **Finish the current phase, report, and wait for the user before
starting the next one.**

## Ground rules (non-negotiable)

1. **Never touch git history or the index.** No `git commit`, `git push`, `git add`, `git reset`,
   `git stash`, `git checkout -- <file>`, `git rebase`, etc. The user reviews and commits everything.
   Read-only git (`git status`, `git diff`, `git log`) is fine. (`git init` was already done once.)
2. **Every module gets pytest unit tests.** Unit tests never hit the real network or the real
   Gemini API: mock HTTP with `respx`, use a fake LLM client. Tests that need the live internet
   are marked `@pytest.mark.live` and are skipped by default. `pytest-socket` blocks real sockets
   in unit tests, so an accidental network call fails loudly.
3. **Run the full test suite (and `ruff check .`) at the end of every phase** and fix failures
   before reporting.
4. **No secrets in the repo.** All keys and settings come from env vars / `.env` via
   pydantic-settings (`concalliq/config.py`). Only `.env.example` is committed. API keys are `SecretStr`.
5. **Strict stage separation:** `ingest` / `extract` / `summarize` / `serve` talk to each other
   only through the pydantic models in `concalliq/models.py` and the storage layer
   (`concalliq.storage.Repository`). No stage imports another stage. Only `concalliq/storage`
   imports SQLAlchemy.
6. **Simple, readable code over clever code.** The user must be able to explain every line in an
   interview. Add short docstrings or comments that explain *why* for any non-obvious logic.
7. **Ask before building** when something is ambiguous or there are materially different
   approaches. Don't assume.
8. **End-of-phase report:** files created/changed, commands to run the tests, and what the user
   should verify manually.

## Commands

```bash
uv sync                               # install / update deps (.venv)
uv run pytest                         # unit tests
uv run pytest --cov --cov-report=term-missing
uv run pytest -m live                 # live-network tests (opt-in)
uv run ruff check .                   # lint
uv run python -m concalliq --help     # CLI
```

## Design decisions already agreed with the user (don't re-litigate)

- **Filing status = last stage that succeeded.** A failed attempt leaves status unchanged,
  increments `attempts`, sets `last_error`; the next poll retries the same stage. At
  `MAX_ATTEMPTS` consecutive failures → `FAILED` (terminal until a manual reset to `DISCOVERED`).
  `attempts` resets to 0 on every successful transition. Allowed edges live in
  `ALLOWED_TRANSITIONS` in `concalliq/models.py`; the Repository enforces them.
- **NSE/BSE duplicates:** one `filings` row per exchange announcement, unique on
  `(exchange, exchange_announcement_id)`. The later twin is detected by PDF `sha256` (unique in
  `documents`) and marked `SKIPPED` with `duplicate_of_id` → the first filing.
- **Logging:** structlog over stdlib logging (`concalliq/logging.py`), console or JSON lines
  (`LOG_FORMAT`). Log events as `log.info("event_name", key=value)`.
- **CLI:** Typer, in `concalliq/__main__.py`.
- **DB:** SQLite file in `DATA_DIR`, async SQLAlchemy + aiosqlite, `create_all` at startup (no
  Alembic). On schema changes during development, delete `data/concalliq.db`.
- **Time:** every timestamp is tz-aware UTC. Pydantic models use `UtcTimestamp` (rejects naive,
  converts e.g. IST → UTC on construction); the DB column type `UTCDateTime` stores/returns UTC.
  Convert to IST only for display.
- **Watchlist:** `config/watchlist.yaml`, loaded by `concalliq/watchlist.py`. ISINs are
  check-digit validated. Codes were filled in from memory and must be verified against live
  exchange APIs in Phase 1.

## Conventions

- Python 3.11+ (venv pinned to 3.12 via `.python-version`), managed with `uv`; deps in `pyproject.toml`.
- Async throughout (httpx, SQLAlchemy async). Retries with tenacity; per-exchange rate limits from settings.
- The Repository returns pydantic models, never ORM rows; each method is its own transaction.
- Test helpers live in `tests/factories.py` (don't import from `conftest.py`). Tests build
  `Settings(_env_file=None, ...)` so a developer's real `.env` never leaks in.
- Runtime files go under `DATA_DIR` (gitignored). Sample outputs for the README go in `samples/` (committed).
