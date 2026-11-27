# ConcallIQ

A real-time pipeline that watches NSE and BSE corporate announcements for earnings
conference-call ("concall") transcripts from a watchlist of companies, extracts the transcript
text, and produces a faithful, structured AI summary (JSON + Markdown) with Google Gemini.
Results are served over a REST API, a WebSocket feed and a React UI.

> **Status: Phase 6 (UI).** `python -m concalliq run` is one process for everything: it polls
> NSE/BSE, runs every new transcript through download → extract → summarise (Gemini map-reduce
> with a grounding check in code, within the free tier's daily budget), and serves a REST API,
> a WebSocket feed of new summaries and a small React UI that updates live.

## Quick start

**With Docker** (nothing else to install):

```bash
cp .env.example .env            # then fill in GEMINI_API_KEY
docker compose up --build       # UI on http://localhost:8000, /api/health, ws://localhost:8000/ws/summaries
docker compose down             # stops cleanly (Ctrl-C does too)
```

One container runs the watcher, the workers, the API, the WebSocket and the UI. `./data` is
mounted, so the database, PDFs, transcripts and summaries survive restarts. Settings come from
`.env`; the container's own paths and `API_HOST=0.0.0.0` are set in `docker-compose.yml`. To
look around without spending Gemini quota, point it at an env file without the key and a
copy of the data: `CONCALLIQ_ENV_FILE=my-test.env CONCALLIQ_DATA=/tmp/data-copy docker compose up`.
Tesseract (OCR for scanned PDFs) is included in the image.

**With make** (needs uv and Node 20+):

```bash
make setup      # Python .venv (uv) + frontend node_modules
make run        # builds the UI if it isn't built yet, then everything on http://127.0.0.1:8000
make dev        # backend (no Gemini key: no quota spent) + Vite dev server on :5173
make test       # pytest + vitest
```

**By hand:** requires Python 3.11+ and [uv](https://docs.astral.sh/uv/) (`brew install uv`).
Scanned PDFs need Tesseract for OCR (`brew install tesseract`); text PDFs don't.

```bash
uv sync                      # creates .venv and installs everything (incl. dev tools)
cp .env.example .env         # then fill in GEMINI_API_KEY
uv run python -m concalliq --help

# Everything in one process: pipeline + REST API + WebSocket on http://127.0.0.1:8000
# (API docs at /docs). Ctrl-C (or SIGTERM) stops it cleanly; unfinished work resumes later.
uv run python -m concalliq run

# Follow new summaries from another terminal (any service can subscribe the same way):
uv run python examples/ws_client.py                  # or --company INFY

# The pipeline alone, without the web server:
uv run python -m concalliq watch

# Past transcripts, through the same worker path, then exit:
uv run python -m concalliq backfill --company INFY --quarters 4    # last 4 results seasons
uv run python -m concalliq backfill --all --days 120

# Maintenance / debugging (temporary)
uv run python -m concalliq extract some/transcript.pdf             # any PDF, read-only
uv run python -m concalliq extract 14 [--again]                    # show (or redo) a filing's extraction
uv run python -m concalliq summarize 14 130 --again                # redo summaries (new prompt / model)
uv run python -m concalliq summarize 14 130 --reverify             # re-run the grounding check, no LLM
```

Without `GEMINI_API_KEY` everything except summarising still runs; filings wait as `EXTRACTED`
("summary postponed") until a key is set.

Clean transcripts are written to `data/text/<company>/FYxx-Qn.txt`, summaries to
`data/summaries/<company>/FYxx-Qn.json` and `.md`.

### The UI

Needs Node 20+ (`brew install node`).

**Production** (one process, the backend serves the built app):

```bash
cd frontend && npm install && npm run build && cd ..   # -> frontend/dist
uv run python -m concalliq run                          # open http://127.0.0.1:8000
```

**Development** (hot reload; Vite proxies /api and /ws to the backend):

```bash
GEMINI_API_KEY= uv run python -m concalliq run          # terminal 1: backend on :8000
cd frontend && npm install && npm run dev               # terminal 2: open http://localhost:5173
```

The empty `GEMINI_API_KEY=` means no Gemini quota is spent while you work on the UI: it shows
the summaries already in `data/`; add `WATCHER_ENABLED=false` to skip polling the exchanges as
well. Another backend address: `VITE_BACKEND_URL=http://host:port npm run dev`
(see `frontend/.env.example`).

What it shows: the companies (latest quarter, tone, a dot when a summary just arrived; for
companies without one, why: e.g. Maruti and L&T publish the transcript only on their
website), the selected summary (every item expands to the verbatim quotes it is built on; ⚠
marks items the grounding check only partly backed, with the reason; the model that wrote it
and a "fallback model, upgrade pending" badge; kept / flagged / dropped counts), a quarter
switcher, "View Markdown" / "Download JSON", live activity and toasts from the WebSocket, and
a status footer (last poll per exchange, today's LLM budget per model with its reset time,
postponed summaries, recent filings with their status and reason).

Without uv: `python -m venv .venv && source .venv/bin/activate && pip install -e . pytest pytest-asyncio pytest-cov pytest-socket respx ruff`.

## Tests

```bash
uv run pytest                          # unit tests (no network: real sockets are blocked)
uv run pytest --cov --cov-report=term-missing
uv run pytest -m live                  # opt-in smoke tests against the real NSE/BSE APIs
uv run ruff check .
cd frontend && npm test && npm run lint # UI: Vitest + Testing Library (jsdom), ESLint
```

Parser tests run against real NSE/BSE responses saved in `tests/fixtures/`. No test calls the
real Gemini API: the LLM is faked (and the UI tests mock fetch and the WebSocket).

## Layout

```
concalliq/
  __main__.py      CLI (Typer): watch, backfill, extract, summarize, version
  config.py        settings from env / .env (pydantic-settings)
  logging.py       structlog setup (console or JSON lines)
  models.py        shared pydantic models + filing status state machine
  storage/         SQLite (async SQLAlchemy) tables + Repository (the only SQL access)
  timeutils.py     IST calendar helpers (dates, fiscal quarter/year, results seasons)
  textnorm.py      unicode clean-up shared by extract and the grounding check
  dedup.py         "is this the same transcript / call?" rules
  net/             polite HTTP (rate limit, retries, circuit breaker) + validated PDF download
  watchlist.py     loads config/watchlist.yaml
  ingest/          NSE/BSE clients + parsers, classifier, discover + download (stage 1)
  extract/         PDF text, cleaning, speaker turns, metadata, OCR, cover-letter links (stage 2)
  summarize/       chunker, prompts, Gemini client + fallback chain, verify, Markdown (stage 3)
  pipeline/        watcher, worker pool, event bus, service (runs the stages unattended)
  serve/           FastAPI app: REST API, WebSocket feed, built frontend; runs the pipeline
frontend/               React + Vite + TypeScript UI (src/components, src/hooks/useLiveFeed.ts)
examples/ws_client.py   prints each new summary from the WebSocket feed
config/watchlist.yaml   companies to watch (codes verified against live APIs)
data/                   runtime state: raw PDFs, text, summaries, LLM cache, SQLite db (gitignored)
samples/                sample outputs (committed)
tests/
```

## API and WebSocket

`python -m concalliq run` serves at `http://API_HOST:API_PORT` (default 127.0.0.1:8000);
interactive docs at `/docs`. Every error is `{"error": {"code", "message", "details"}}`.
Company parameters accept an NSE symbol, BSE scrip code, ISIN or company id.

| Endpoint | What |
|---|---|
| `GET /api/health` | status, last poll per exchange, queue, filings by status, postponed summaries, pending upgrades, per-model LLM budget (limit / used / failed / remaining, reset time in IST) |
| `GET /api/companies` | the watchlist with latest summarised quarter, last call date, tone, summary count |
| `GET /api/companies/{id}/summaries` | a company's summaries, newest first |
| `GET /api/summaries/{id}` | one summary: every item with its quotes and ⚠ `flags`, `meta.models_used`, `meta.verification` (kept / dropped / flagged), `upgrade_pending` |
| `GET /api/summaries/{id}/markdown` | the same as Markdown (`text/markdown`) |
| `GET /api/filings?status=&company=` | every announcement with status, `status_reason`, `canonical_id`, source exchange and URL, `postponed` |
| `POST /api/backfill` | `{"company": "INFY", "quarters": 4}` or `{"company": ..., "days": 120}` → 202 + job; `GET /api/backfill/{job_id}` |

**WebSocket** `ws://host:port/ws/summaries` (optional `?company=INFY`). Every message is
`{"type", "id", "ts", "data"}`:

| `type` | `data` |
|---|---|
| `hello` | first message: `server_time` and `recent` (the latest summaries, like `GET /api/summaries/{id}`) |
| `summary_ready` | a new summary, in full |
| `summary_updated` | a replaced summary (redone with the primary model, or a late copy added to its sources), in full, plus `update_reason` |
| `filing_status_changed` | `filing_id`, `company`, `old_status`, `new_status`, `reason` |
| `ping` | sent when the connection has been quiet for `WS_PING_SECONDS` (25) |
| `error` | e.g. an unknown `?company=`; the server then closes with code 4404 |

Each client has its own bounded queue: a slow or dead client loses its oldest messages and
never slows the pipeline or other clients. In development the API allows the Vite dev server
(`CORS_ORIGINS`); once built, the frontend in `frontend/dist` is served at `/` (SPA fallback).
`WATCHER_ENABLED=false` serves the API without polling the exchanges.

## How the pipeline runs (`watch`)

- **Watcher.** Every `POLL_INTERVAL_SECONDS` (default 120, ±10% jitter) it asks NSE and BSE for
  each company's announcements over the last `WATCH_LOOKBACK_DAYS` (3) IST days, so nothing is
  missed between polls or after downtime; re-seen announcements are ignored (idempotent). One
  exchange failing never stops the other. Each cycle logs a `poll_cycle` heartbeat
  (seen / new / errors).
- **Worker pool** (`WORKER_CONCURRENCY`, default 2). A job is a company: its due filings go
  through download → extract → summarise, oldest first (so the earliest copy becomes canonical
  and the other exchange's copy a `DUPLICATE`, never downloaded). Different companies run in
  parallel.
- **Resumable.** The status is the checkpoint (the last step that succeeded), so on restart
  every unfinished filing continues where it stopped; an `EXTRACTED` one is only summarised.
- **Retries.** A failed step counts an attempt and waits `RETRY_BACKOFF_BASE_SECONDS` ·
  2^(attempts−1) (capped) before the next try; after `MAX_ATTEMPTS` the filing is `FAILED` with
  `last_error`. If no LLM model answers at all, summarising pauses for
  `LLM_OUTAGE_PAUSE_SECONDS`, while downloads and extraction carry on.
- **Audio first, transcript later.** An `AUDIO_ONLY` announcement stays stored; when the call's
  transcript is filed and extracted, the recording is linked to it (`SUPERSEDED`, pointing at the
  transcript) and listed among the summary's sources.
- **Upgrades.** A summary written (partly) by a fallback model, or while another model was the
  primary, is queued in `summary_upgrades`. When the primary is expected back (its quota's
  `retryDelay`), the worker redoes it with the primary only and replaces it.
- **Events** (`pipeline/events.py`, for the WebSocket in Phase 5): `filing_detected`,
  `filing_status_changed`, `summary_ready` (once per filing), `summary_updated` (upgrade, or
  a late copy added to its sources) and `pipeline_error`. Every subscriber has its own bounded
  queue; a slow one loses its oldest events instead of slowing anyone down.
- **Shutdown** on Ctrl-C / SIGTERM: no new polls or jobs; steps in progress get
  `SHUTDOWN_TIMEOUT_SECONDS` to finish, otherwise they are cancelled and simply rerun next time.
- **Backfill** (`backfill --quarters N` / `--days N`) runs the same discovery and worker path
  over a past window (split into 60-day requests), waits until everything is processed, and
  prints the result. With `BACKFILL_ON_EMPTY_DB=true`, `watch` first backfills the latest
  results season when the database is empty.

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

## How summarize works

1. **Chunk** the speaker turns (`SUMMARY_CHUNK_TOKENS`, default ~16k tokens, so a typical
   transcript is one map call per session): never mid-turn, an analyst's question stays with
   management's answer, the media call and the earnings call are never mixed.
2. **Map** (Gemini, thinking "low"): per chunk, candidate items for every section, each with one
   to three verbatim quotes and the speaker. The paraphrase may only restate its quotes (no
   added facts, causes or terms); a metric's quotes must name it in the speaker's own words.
   The prompt lists the metrics the company's sector usually reports (banks: NIM, CASA,
   GNPA/NNPA ...; IT: constant-currency growth, TCV, attrition ...), to extract only if stated.
3. **Reduce** (thinking "medium"): merge and de-duplicate, keep the sharpest 5-8 Q&A, write the
   TL;DR only from the merged items (each line cites item ids), score the tone. Guidance and key
   metrics count from either session (Infosys stated its old guidance only in the media call).
4. **Verify in code** against the cleaned transcript:
   - a quote that isn't in the transcript drops its item, and so does a fuzzy match whose
     numbers differ;
   - every number in an item's own words must be in that item's quotes, else it is dropped;
   - a key term (NIM, CASA, margin, guidance, ... `GROUNDING_KEY_TERMS`) or a metric/segment
     name that its quotes don't use flags the item;
   - a TL;DR line must cite kept items.
   Flagged items stay, with a ⚠ marker and the reason in the Markdown and `flags` in the JSON.
   Counts and reasons go in `meta.verification`.
5. **Render** Markdown from the verified JSON only, and save both, plus the unverified draft
   (`FYxx-Qn.draft.json`) so `summarize --reverify` can re-run the check from scratch.

LLM answers are cached on disk, so re-running costs no quota; token usage is logged per call.

**When Gemini is overloaded or rate limited:**
- **503 / 5xx / dropped connection:** retried with exponential backoff. If the model is still
  overloaded, the same call moves to the next model in `GEMINI_FALLBACK_MODELS` (default
  `gemini-3.6-flash,gemini-3.5-flash-lite`: a full Flash model first, a lite one last).
  Not `gemini-3.7-flash`: on the free tier its requests count against `gemini-3.8-flash`'s quota.
- **429 (rate limit):** backs off as long as Gemini's `retryDelay` asks, without switching model.
- **429 with a retryDelay over ~90 s** (the free tier's 20 requests/day/model answers "retry in
  ~18 h"): the model is out for the day, so the call moves on like a 503. The model is skipped
  (no request) until its quota resets, and the summary is queued to be redone with the primary
  then (see the pipeline section).
- **Which model wrote a summary:** recorded per call (`meta.calls`) and overall
  (`meta.models_used`), and named in the Markdown footer. A fallback model is called out there.
  Fallback answers are cached under the fallback's own name, so once the primary model is back
  it is asked again.
- **If every model is down, or the quota is spent:** the filing stays `EXTRACTED`, no attempt is
  counted, and `status_reason` says "summary postponed, will retry: ...". The run then stops,
  and the next run picks the filing up again.

### Summary schema

The assignment's fields, unchanged: `company, scrip_code, nse_symbol, quarter, call_date, source,
source_url, tldr, management_commentary, guidance, segment_performance{segment, notes},
key_metrics{metric, value, context}, notable_qa{question, answer, asked_by}, risks`.

Extensions:
- `evidence` on every item: verbatim quote(s) + speaker (TL;DR lines cite items via `based_on`).
- `period` and `unit` on key metrics.
- `sources`: every exchange filing (and company-website PDF) of the transcript.
- `tone`: label, score (-1..1) and rationale.
- `meta`: model (configured) and `models_used` (actually answered), every call (`calls`: step,
  model, cached, tokens), prompt version, chunk and LLM call counts, tokens, transcript SHA-256
  and the verification stats (kept / dropped / flagged, with reasons).

## Filing lifecycle

```
DISCOVERED ──▶ DOWNLOADED ──▶ EXTRACTED ──▶ SUMMARIZED
     └────────────┴──────────────┴──▶ SKIPPED | AUDIO_ONLY | DUPLICATE | FAILED
                  └──────────────┴───────────┴──▶ SUPERSEDED
FAILED ──▶ DISCOVERED   (manual reset)
```

- `SKIPPED`: not a transcript / irrelevant. `AUDIO_ONLY`: only a recording link so far.
  `DUPLICATE`: same document as `canonical_id`. `SUPERSEDED`: an earlier announcement of the
  same call replaced by `canonical_id`: an older upload on the same exchange, or an audio-only
  announcement once the transcript is in (`AUDIO_ONLY ──▶ SUPERSEDED`).
- The status is always the last stage that succeeded. A failure leaves it unchanged, increments
  `attempts` and stores `last_error`, so the next poll retries just that stage. After
  `MAX_ATTEMPTS` consecutive failures the filing becomes `FAILED`.
- Timestamps are stored in UTC; anything date-based (call date, quarter, dedup window) is
  computed in Asia/Kolkata time.
