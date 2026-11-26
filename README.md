# ConcallIQ

A real-time pipeline that watches NSE and BSE corporate announcements for earnings
conference-call ("concall") transcripts from a watchlist of companies, extracts the transcript
text, and produces a faithful, structured AI summary (JSON + Markdown) with Google Gemini.
Results are served over a REST API, a WebSocket feed and a React UI.

> **Status: Phase 2 (extract).** NSE/BSE announcements are fetched, classified and
> de-duplicated; transcript PDFs are downloaded once and turned into clean, speaker-segmented
> text with call date and fiscal quarter. Summarize / serve come in later phases.

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/) (`brew install uv`). Scanned PDFs
need Tesseract for OCR (`brew install tesseract`); text PDFs don't.

```bash
uv sync                      # creates .venv and installs everything (incl. dev tools)
cp .env.example .env         # then fill in GEMINI_API_KEY
uv run python -m concalliq --help

# Temporary CLI (until the pipeline runs continuously)
uv run python -m concalliq ingest --days 60                        # find + download transcripts
uv run python -m concalliq ingest --days 60 --company INFY --all   # one company, incl. irrelevant ones
uv run python -m concalliq extract --pending                       # extract every downloaded PDF
uv run python -m concalliq extract 14                              # one filing (updates the DB)
uv run python -m concalliq extract some/transcript.pdf             # any PDF, read-only
```

Clean transcripts are written to `data/text/<company>/FYxx-Qn.txt`.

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
    service.py     orchestrates one ingest run
  extract/
    pdf_text.py    PyMuPDF text with line positions, two-column aware reading order
    cleaning.py    headers/footers/page numbers, line joins, hyphenation, unicode (never rewords)
    speakers.py    speaker turns + roles (participants list, moderator introductions)
    metadata.py    call date, fiscal quarter/year (text first, then date-based), with sources
    ocr.py         Tesseract fallback for scanned PDFs
    sanity.py      "is this actually a transcript?" (cover letters, presentations)
    service.py     orchestrates extraction + same-quarter dedup
  dedup.py         "is this the same transcript?" rules, shared by ingest and extract
  summarize/ serve/ pipeline/   (later phases)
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
   - **other exchange's copy already stored?** Same company, both transcripts, different
     exchange, announced within 2 days on the IST calendar → `DUPLICATE` (not even downloaded);
   - otherwise download the PDF (rejecting HTML error pages), then
   - **same bytes already stored?** Same SHA-256 → `DUPLICATE`;
   - otherwise store it as `DOWNLOADED`.

## How extract works

1. Read the PDF text with positions (OCR if there's almost no text layer), clean layout noise,
   split into speaker turns, read call date + fiscal quarter from the first pages.
2. Not actually a transcript (e.g. a one-page cover letter pointing to the company website)?
   → `SKIPPED` with the reason.
3. Same company and quarter as a transcript we already have?
   - other exchange → `DUPLICATE`;
   - same exchange, different bytes (a corrected re-upload) → the newer one wins and the older
     becomes `SUPERSEDED`;
   - different quarter → both kept.
4. Otherwise `EXTRACTED`, with the text saved to `data/text/`.

The canonical filing keeps every other copy (duplicates, superseded uploads) as an alternate
source (`Repository.get_sources`), so summaries can cite them all.

## Filing lifecycle

```
DISCOVERED ──▶ DOWNLOADED ──▶ EXTRACTED ──▶ SUMMARIZED
     └────────────┴──────────────┴──▶ SKIPPED | AUDIO_ONLY | DUPLICATE | FAILED
                  └──────────────┴───────────┴──▶ SUPERSEDED
FAILED ──▶ DISCOVERED   (manual reset)
```

- `SKIPPED`: not a transcript / irrelevant. `AUDIO_ONLY`: only a recording link so far.
  `DUPLICATE`: same document as `canonical_id`. `SUPERSEDED`: replaced by a newer upload
  (`canonical_id`) on the same exchange.
- The status is always the last stage that succeeded. A failure leaves it unchanged, increments
  `attempts` and stores `last_error`, so the next poll retries just that stage. After
  `MAX_ATTEMPTS` consecutive failures the filing becomes `FAILED`.
- Timestamps are stored in UTC; anything date-based (call date, quarter, dedup window) is
  computed in Asia/Kolkata time.
