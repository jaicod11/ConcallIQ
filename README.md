# ConcallIQ

A real-time pipeline that watches NSE and BSE corporate announcements for earnings
conference-call ("concall") transcripts from a watchlist of companies, extracts the transcript
text, and produces a faithful, structured AI summary (JSON + Markdown) with Google Gemini.
Results are served over a REST API, a WebSocket feed and a React UI.

> **Status: Phase 4 (real-time pipeline).** `watch` polls NSE/BSE unattended and runs every
> new transcript through download → extract → summarise (Gemini map-reduce with a grounding
> check in code), publishing events as it goes; `backfill` does the same for past quarters.
> Serve (REST API, WebSocket, UI) comes next.

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/) (`brew install uv`). Scanned PDFs
need Tesseract for OCR (`brew install tesseract`); text PDFs don't.

```bash
uv sync                      # creates .venv and installs everything (incl. dev tools)
cp .env.example .env         # then fill in GEMINI_API_KEY
uv run python -m concalliq --help

# The service: poll NSE/BSE every POLL_INTERVAL_SECONDS and process new transcripts.
# Ctrl-C (or SIGTERM) stops it cleanly; unfinished work resumes on the next start.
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
  serve/           (Phase 5: REST API, WebSocket, UI)
config/watchlist.yaml   companies to watch (codes verified against live APIs)
data/                   runtime state: raw PDFs, text, summaries, LLM cache, SQLite db (gitignored)
samples/                sample outputs (committed)
tests/
```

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
