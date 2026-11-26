# ConcallIQ

A real-time pipeline that watches NSE and BSE corporate announcements for earnings
conference-call ("concall") transcripts from a watchlist of companies, extracts the transcript
text, and produces a faithful, structured AI summary (JSON + Markdown) with Google Gemini.
Results are served over a REST API, a WebSocket feed and a React UI.

> **Status: Phase 1 (watch & ingest).** NSE/BSE announcements are fetched, classified,
> de-duplicated across exchanges, and transcript PDFs are downloaded once. Extract / summarize /
> serve come in later phases.

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/) (`brew install uv`).

```bash
uv sync                      # creates .venv and installs everything (incl. dev tools)
cp .env.example .env         # then fill in GEMINI_API_KEY
uv run python -m concalliq --help

# Temporary (Phase 1): run the ingest stage once and print what it found
uv run python -m concalliq ingest --days 60
uv run python -m concalliq ingest --days 60 --company INFY --all   # one company, incl. irrelevant ones
```

Without uv: `python -m venv .venv && source .venv/bin/activate && pip install -e . pytest pytest-asyncio pytest-cov pytest-socket respx ruff`.

## Tests

```bash
uv run pytest                          # unit tests (no network: real sockets are blocked)
uv run pytest --cov --cov-report=term-missing
uv run pytest -m live                  # opt-in smoke tests against the real NSE/BSE APIs
uv run ruff check .
```

Parser tests run against real NSE/BSE responses saved in `tests/fixtures/`.

## Layout

```
concalliq/
  config.py        Settings from env / .env (pydantic-settings)
  logging.py       structlog setup (console or JSON lines)
  models.py        shared pydantic models + filing status state machine
  timeutils.py     IST calendar helpers (dates, fiscal quarter/year) for business logic
  watchlist.py     loads config/watchlist.yaml
  storage/         SQLite (async SQLAlchemy) tables + Repository
  ingest/
    http.py        polite HTTP: per-host rate limit, retries + backoff/Retry-After, circuit breaker
    nse.py bse.py  exchange clients + parsers (normalise both into RawAnnouncement)
    classifier.py  rule-based TRANSCRIPT / AUDIO_ONLY / NOT_RELEVANT, with a stored reason
    downloader.py  cached, validated (real PDF?), hashed downloads to data/raw/
    dedup.py       "is this the same transcript?" rules
    service.py     orchestrates one ingest run
  extract/ summarize/ serve/ pipeline/   (later phases)
config/watchlist.yaml   companies to watch (codes verified against live APIs)
data/                   runtime state: raw PDFs, cache, SQLite db (gitignored)
samples/                sample outputs (committed)
tests/
```

## How ingest works

1. For each company, fetch announcements from NSE and BSE for the date range.
2. Classify each one (rules, explained in `ingest/classifier.py`) and store it. Re-polling is
   idempotent: each `(exchange, announcement id)` is stored once.
3. For each new transcript, oldest first:
   - **same call already stored?** Same company, both transcripts, announced within 2 days on
     the IST calendar → `DUPLICATE` (not even downloaded);
   - otherwise download the PDF (rejecting HTML error pages), then
   - **same bytes already stored?** Same SHA-256 → `DUPLICATE`;
   - otherwise store it as `DOWNLOADED`.

The canonical filing keeps the other exchange's copy as an alternate source
(`Repository.get_sources`), so summaries can cite both.

## Filing lifecycle

```
DISCOVERED ──▶ DOWNLOADED ──▶ EXTRACTED ──▶ SUMMARIZED
     └────────────┴──────────────┴──▶ SKIPPED | AUDIO_ONLY | DUPLICATE | FAILED
FAILED ──▶ DISCOVERED   (manual reset)
```

- `SKIPPED`: not a transcript / irrelevant. `AUDIO_ONLY`: only a recording link so far.
  `DUPLICATE`: same document as `duplicate_of_id`.
- The status is always the last stage that succeeded. A failure leaves it unchanged, increments
  `attempts` and stores `last_error`, so the next poll retries just that stage. After
  `MAX_ATTEMPTS` consecutive failures the filing becomes `FAILED`.
- Timestamps are stored in UTC; anything date-based (call date, quarter, dedup window) is
  computed in Asia/Kolkata time.
