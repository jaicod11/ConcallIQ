# ConcallIQ

A real-time pipeline that watches NSE and BSE corporate announcements for earnings
conference-call ("concall") transcripts from a watchlist of companies, extracts the transcript
text, and produces a faithful, structured AI summary (JSON + Markdown) with Google Gemini.
Results are served over a REST API, a WebSocket feed and a React UI.

> **Status: Phase 0 (scaffolding).** Config, logging, shared models, the storage layer and
> the watchlist are in place. Ingest / extract / summarize / serve come in later phases.

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/) (`brew install uv`).

```bash
uv sync                      # creates .venv and installs everything (incl. dev tools)
cp .env.example .env         # then fill in GEMINI_API_KEY
uv run python -m concalliq --help
uv run python -m concalliq version
```

Without uv: `python -m venv .venv && source .venv/bin/activate && pip install -e . pytest pytest-asyncio pytest-cov pytest-socket respx ruff`.

## Tests

```bash
uv run pytest                          # unit tests (no network: real sockets are blocked)
uv run pytest --cov --cov-report=term-missing
uv run pytest -m live                  # opt-in tests that hit the real internet
uv run ruff check .
```

## Layout

```
concalliq/
  config.py        Settings from env / .env (pydantic-settings)
  logging.py       structlog setup (console or JSON lines)
  models.py        shared pydantic models + filing status state machine
  watchlist.py     loads config/watchlist.yaml
  storage/         SQLite (async SQLAlchemy) tables + Repository
  ingest/ extract/ summarize/ serve/ pipeline/   (later phases)
config/watchlist.yaml   companies to watch
data/                   runtime state: PDFs, cache, SQLite db (gitignored)
samples/                sample outputs (committed)
tests/
```

## Filing lifecycle

```
DISCOVERED ──▶ DOWNLOADED ──▶ EXTRACTED ──▶ SUMMARIZED
     └────────────┴──────────────┴──▶ SKIPPED | AUDIO_ONLY | FAILED
FAILED ──▶ DISCOVERED   (manual reset)
```

The status is always the last stage that succeeded. A failure leaves it unchanged, increments
`attempts` and stores `last_error`, so the next poll retries just that stage. After
`MAX_ATTEMPTS` consecutive failures the filing becomes `FAILED`.

The same transcript is often filed on both NSE and BSE. Each announcement gets its own row
(unique per exchange + announcement id). The second copy is detected by its PDF hash and marked
`SKIPPED` with `duplicate_of_id` pointing at the first.
