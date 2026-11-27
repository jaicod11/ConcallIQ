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
docker compose up --build                                         # everything in a container on :8000
make setup | make run | make dev | make test | make coverage | make lint | make samples   # Makefile
uv run python -m concalliq run                                    # THE command: API + WebSocket + pipeline
uv run python -m concalliq watch                                  # pipeline only, no web server
uv run python examples/ws_client.py [--company INFY]              # follow new summaries live
cd frontend && npm install && npm run dev                         # UI dev server :5173 (proxies /api, /ws)
cd frontend && npm test && npm run lint && npm run build          # Vitest, ESLint, -> frontend/dist
uv run python -m concalliq backfill --company INFY --quarters 4 | --all --days 120
uv run python -m concalliq extract <filing_id|path.pdf> [--pending] [--again]   # maintenance
uv run python -m concalliq summarize <ids...> | --pending [--again] [--reverify] [--plan]  # maintenance
```
**Never call the real Gemini API during development or tests**, only when the user explicitly
asks for the real run: we are on the free tier for good (Finosauras provides no key), 20
requests/day/model, failed ones count. For smoke tests use `GEMINI_API_KEY=` (blank) and a copy
of `data/` (`DATA_DIR=...`): the pipeline then runs without any LLM call. `summarize --pending
--plan` shows what a real run would do (calls, model, budget left) without calling the API.

## Design decisions already agreed with the user (don't re-litigate)

- **Filing status = last stage that succeeded.** A failed attempt leaves status unchanged,
  increments `attempts`, sets `last_error`; the next poll retries the same stage. At
  `MAX_ATTEMPTS` consecutive failures → `FAILED` (terminal until a manual reset to `DISCOVERED`).
  `attempts` resets to 0 on every successful transition. Allowed edges live in
  `ALLOWED_TRANSITIONS` in `concalliq/models.py`; the Repository enforces them.
- **Every announcement is stored, classified.** One `filings` row per exchange announcement,
  unique on `(exchange, exchange_announcement_id)`, so re-polling is idempotent. The rule-based
  classifier (`concalliq/ingest/classifier.py`) stores `classification` + `classification_reason`.
  TRANSCRIPT starts as `DISCOVERED`; AUDIO_ONLY is stored as status `AUDIO_ONLY`; NOT_RELEVANT as `SKIPPED`.
- **Statuses that point elsewhere:** `SKIPPED` = not a transcript / irrelevant (with
  `status_reason` when the extract stage decided it). `DUPLICATE` = same document as
  `canonical_id`. `SUPERSEDED` = an earlier announcement of the same call replaced by
  `canonical_id`: an older upload on the same exchange, or an AUDIO_ONLY announcement once the
  call's transcript is extracted (the only edge out of AUDIO_ONLY; dedup rule (e)). Both always point at the canonical filing (never a chain;
  `mark_duplicate` follows a pointer, `mark_superseded` re-points the old filing's copies), with
  the evidence in `status_reason`. Set them only via `Repository.mark_duplicate()` /
  `mark_superseded()`. `Repository.get_sources()` returns the canonical filing plus everything
  pointing at it (exchange + URL + status), so summaries can list all sources.
- **Dedup rules** (all in `concalliq/dedup.py`, shared by ingest and extract):
  1. ingest, before download: same company + both TRANSCRIPT + **different exchange** + announced
     within `DEDUP_WINDOW_DAYS` (2) on the IST calendar -> DUPLICATE (not downloaded). Within the
     **same exchange** this rule never applies: both uploads are downloaded.
  2. ingest, after download: identical SHA-256 (any exchange) -> DUPLICATE.
  3. extract, once the fiscal quarter is known (same company + same quarter):
     different exchange -> DUPLICATE of the canonical; same exchange (different hash) -> the
     NEWER upload supersedes the older (older = SUPERSEDED, newer = canonical, gets summarised);
     different quarter -> both kept.
  4. pipeline, after extraction (rule (e)): an AUDIO_ONLY announcement of the same company made
     between the call date and the transcript (at most `AUDIO_LINK_WINDOW_DAYS` before it) is
     that call's recording -> SUPERSEDED by the transcript, listed as a summary source.
  Only downloaded-or-later transcripts can be canonical at ingest, so a copy whose download keeps
  failing never swallows the other exchange's copy.
- **Lost canonicals hand over to a copy.** Whenever a canonical filing ends SKIPPED or FAILED (any
  stage), `Repository._promote_next_copy` moves its best DUPLICATE (other exchange first, then
  oldest) back to DISCOVERED as the new canonical and re-points the remaining copies to it, with
  "promoted to canonical: ..." in `status_reason`. SUPERSEDED filings (older versions) are not
  promoted. `status_reason` is only overwritten when a transition brings a new reason.
- **Cover letters that link to the transcript** (Maruti, L&T): when the sanity check finds a short
  document, `extract/links.py` collects its URLs (link annotations *and* plain text; they can
  differ) and keeps transcript-looking ones (transcript/earnings call wording in the URL or nearby
  text, or a PDF on a domain the letter names). Each is fetched once through the polite HTTP
  layer with PDF validation; a real PDF replaces the letter as the filing's document
  (`Document.source=company_website`, `source_url`), the exchange URL stays on the filing. HTML
  pages are never crawled: the filing becomes SKIPPED "transcript only on company website: <url>".
  Both Maruti and L&T link to HTML pages (verified live 2026-11-26).
- **Sessions:** each `Turn` has `session` (earnings_call / media_call / unknown) from the call title
  lines inside the PDF (Infosys and ICICI Bank file a media call and an earnings call together).
  Summaries treat the earnings call as the main content for commentary and Q&A, but **guidance
  and key metrics count from either session** (Infosys stated its old guidance only in the
  media call); media-call Q&A is attributed to the journalist and outlet.
- **Speaker headings:** besides "Name:" labels, "<Name>'s opening/closing remarks:" headings
  (ICICI Bank) start a turn; the short name is resolved from the participants list, other
  labels ("Anindya Banerjee:") or a mention in the text ("over to Mr. Sandeep Bakhshi").
  A "Name – designation" heading the PDF ran into its paragraph (Airtel: "Soumen Ray - Group
  CFO, ... I won't say") starts a turn when that exact heading stands alone elsewhere; a
  one-word label ("Chintan:", HDFC/ICICI) counts when the moderator announced exactly that name.
- **Logging:** structlog over stdlib logging (`concalliq/logging.py`), console or JSON lines
  (`LOG_FORMAT`). Log events as `log.info("event_name", key=value)`.
- **CLI:** Typer, in `concalliq/__main__.py`.
- **DB:** SQLite file in `DATA_DIR`, async SQLAlchemy + aiosqlite, `create_all` at startup (no
  Alembic). New tables are created automatically; a changed column means deleting
  `data/concalliq.db` during development, so prefer a new table (as `summary_upgrades` did).
- **Time:** every timestamp is *stored* tz-aware UTC. Pydantic models use `UtcTimestamp` (rejects
  naive, converts e.g. IST → UTC on construction); the DB column type `UTCDateTime` stores/returns
  UTC. But anything **date-based for business logic** (call date, fiscal quarter/year, the dedup
  window) is computed on the **Asia/Kolkata** calendar via `concalliq/timeutils.py`
  (`ist_date`, `ist_days_apart`, `fiscal_year`, `fiscal_quarter`). Never use `.date()` on a UTC
  datetime for business logic: 00:30 IST on 1 Oct is still 30 Sep in UTC.
- **Exchange API facts (verified live 2026-11-26)** are documented in the docstrings of
  `concalliq/ingest/nse.py` and `bse.py`. Key ones: NSE moved its API to www.nseindia.in (.com now
  301-redirects); it worked without cookies, so cookies are refreshed only on a 401/403; NSE's
  category is unreliable; BSE's HEADLINE can carry the real subject; BSE has an "Earnings Call
  Transcript" subcategory. Neither exchange exposes an XBRL link, so no XBRL parsing exists.
- **Extract stage** (`concalliq/extract/`): PyMuPDF text with line positions (column-aware order)
  -> cleaning (layout noise only, **never rewrite words**) -> speaker turns -> metadata read from the
  *raw* first pages (headers carry title and call date). Quarter: stated in text first, validated
  against the call date; else the last fiscal quarter before the call date; the source is
  recorded. OCR (pytesseract) only if < `OCR_MIN_CHARS_PER_PAGE` chars/page; Tesseract missing ->
  FAILED immediately with "brew install tesseract". Not a transcript (cover letter, presentation,
  no turns) -> SKIPPED with reason. Canonical transcripts are written to
  `data/text/<company>/FYxx-Qn.txt`; results (incl. turns, warnings) are stored in `transcripts`.
  `ExtractService.reextract()` (`extract <id> --again`) redoes an EXTRACTED/SUMMARIZED filing's
  text after an extraction fix, without touching status or dedup. textnorm maps a backtick
  before a digit to ₹ (Infosys's "Rupee Foradian" font).
- **Summarize stage** (`concalliq/summarize/`): map-reduce even though the context window is big
  (the assignment tests it; per-chunk extraction gives quote-level evidence). Chunks follow speaker
  turns (Q&A kept together, sessions never mixed, previous turn's end as read-only context);
  `SUMMARY_CHUNK_TOKENS` default 16k, so a typical transcript is one map call per session.
  Map (prompt v3): candidates with 1-3 verbatim quotes + speaker; the paraphrase may only restate
  its quotes; a metric's quotes must name it in the speaker's own term; the company's sector
  checklist (`SECTOR_CHECKLISTS` in prompts.py, matched on watchlist `sector`) lists metrics to
  extract ONLY if stated. Reduce: merge, 5-8 Q&A, TL;DR only from merged items (`based_on` ids),
  tone. **Grounding is checked in code** (`verify.py`), against the same cleaned text as
  data/text/ and normalised with `textnorm.py`:
  - quote not found -> drop; a fuzzy match never forgives a number -> drop;
  - every number in an item's own words (text, question+answer, segment+notes, metric name,
    value, context; not the period) must be in that item's quotes -> else **drop**;
  - a key term (`GROUNDING_KEY_TERMS`, synonyms with "|") used in the paraphrase but not in its
    quotes -> **flag**; a metric/segment name whose content words its quotes don't contain ->
    flag (key-term words are left to the term check); speaker mismatch / fuzzy match -> flag;
  - a fact (key_metrics, guidance, management_commentary) whose quotes are ALL in analyst /
    journalist turns (role from the speaker parsing) -> **drop** ("only said by a questioner"):
    HDFC's "margins 3.32" was Kunal Shah's question. Unlocated (fuzzy) quotes don't count.
  - TL;DR must cite kept items, its numbers in what they state as fact (own words + quotes not
    by a questioner; for Q&A only the answer, never the question).
  Flags are written onto the item (`flags`), shown with ⚠ + reason in the Markdown. Number
  parsing: "Rs.60,900" is 60900; "INR1,61,000" / "USD455" (code glued on, Sun Pharma) are 161000
  / 455; "September'26" counts as 2026; "5G" is a name, not 5. Never let
  the LLM judge its own grounding. Only canonical EXTRACTED filings are summarised.
  The unverified draft is saved as `FYxx-Qn.draft.json`; `summarize --reverify` re-runs the check
  from it (no LLM, repeatable). `--again` re-summarises SUMMARIZED filings; invalid JSON on a
  re-run keeps the old summary, and so does a re-run whose items were **all** dropped (never
  replace a summary with an empty one). `refresh_sources()` adds a late copy to a summary's sources.
  Metric/segment names stay backed by the item's *own quotes* only (no "nearby context" rule:
  HDFC says 11.2% twice in one speech, retail CASA and retail assets ex agri).
- **LLM rules:** temperature 0, JSON-schema structured output validated with pydantic, one retry
  with the validation error, then FAILED. A reduce answer with every section empty (only TL;DR
  + tone: gemini-3.6-flash under load did this twice on 27 Nov) is invalid too; a map step that
  found nothing fails before the reduce call. Thinking level per step (`GEMINI_MAP_THINKING_LEVEL`=low,
  `GEMINI_REDUCE_THINKING_LEVEL`=medium). Client-side RPM limiter + backoff honouring Gemini's
  retryDelay. Token usage logged per call (`llm_call`) and summed in `meta.tokens`. Validated
  answers cached on disk (`data/cache/llm`, keyed by prompt version, model, step, thinking level,
  prompts, schema). **Bump `PROMPT_VERSION` in `summarize/prompts.py` when prompts change.**
  Unit tests use `FakeLLMClient`; the Gemini client is tested against a stand-in SDK object
  (`tests/summarize/gemini_stub.py`).
- **Model fallback chain** (`GEMINI_FALLBACK_MODELS`, default `gemini-3.6-flash,gemini-3.5-flash-lite`,
  checked on the key 2026-11-26; not 3.7-flash, whose requests count against 3.8-flash's quota):
  per call, the next model takes over when a model is still overloaded (503/5xx/connection
  error) after its retries, **or** answers a 429 whose retryDelay exceeds ~90 s (free tier: 20
  requests/day/model, "retry in ~18 h"): that model is out for the day, remembered as
  unavailable until the reset and skipped without a request. A **short 429 never falls back**
  (just backs off). Every request counts against the free-tier daily quota, including failed 503s.
  **Upgrades:** a summary written (partly) by a fallback is queued in `summary_upgrades`
  (Repository `schedule_summary_upgrade`), due when the primary's quota resets (or
  `SUMMARY_UPGRADE_RETRY_MINUTES` after a 503); `SummarizeService.upgrade()` redoes it and
  replaces it, or re-queues it. **Full Flash tier (27 Nov, deadline):** an upgrade may only use
  the models ranked *above the weakest one that wrote the summary* (`_upgrade_chain`): lite ->
  3.8-flash, else 3.6-flash; 3.6-flash -> 3.8-flash only; never a model as weak as the original
  (a model outside the chain -> primary only). An upgrade that lands on 3.6-flash is good
  enough for today: its upgrade to 3.8-flash is re-queued for the **next quota reset** (not
  after 60 min). 3.6-flash summaries are still `fallback` in the API/UI. At `watch` startup
  (if AUTO_UPGRADE_ON_STARTUP), summaries any other model wrote (part of) are queued too.
- **Daily request budget** (`summarize/budget.py` `CallBudget`, table `llm_usage`): every
  request sent to a model (ok or failed, retries included) is counted per model and *quota day*
  (US Pacific date, `timeutils.quota_day`; resets at midnight PT = 13:30 IST winter / 12:30
  summer, `next_quota_reset`). Cap `GEMINI_DAILY_LIMIT` (20) per model, overrides in
  `GEMINI_DAILY_LIMITS`; a long-delay 429 marks the model `exhausted` for the quota day (beats
  our count, survives restarts). GeminiClient checks the cap before every attempt and skips a
  model at its cap without a request. Before a summary starts, the service estimates its calls
  (`chunks + 1`) and takes the first model of the chain whose `limit - used - reserve`
  (`GEMINI_BUDGET_RESERVE`, 2) fits (`choose_model`); none -> stays EXTRACTED, status_reason
  "postponed: daily LLM budget exhausted, resumes after <HH:MM IST on DD Mon YYYY>", and the
  worker skips it (in memory) until the reset. Upgrades plan on their allowed models and wait
  for the reset the same way; new summaries always go before upgrades. Summaries run one at a
  time (`SummarizeService._llm_lock`) so a plan stays valid. `plan()` / `summarize --plan`
  simulate the queue (new first, then upgrades earliest due first) without any API call. LLM
  clients take an explicit chain `generate(request, models=[...])` (an upgrade passes its
  allowed models).
- **Health hook (Phase 5):** `Pipeline.llm_budget()` -> `SummarizeService.budget_status()` ->
  `list[LLMBudgetStatus]` (model, quota_day, limit, reserve, used, failed, remaining, plannable,
  resets_at) for GET /api/health.
- **Serve stage** (`concalliq/serve/`, Phase 5): FastAPI. `create_app(settings,
  pipeline_factory=)`; its lifespan opens the pipeline (`open_pipeline` by default: same budget
  logic as `watch`), runs `Pipeline.run(stop, watch=WATCHER_ENABLED)` in the background and
  stops it gracefully on shutdown, so `python -m concalliq run` (uvicorn, API_HOST/API_PORT,
  `log_config=None` to keep structlog) is ONE process for everything. watch=False still runs
  the workers and sweeps, without polling. The serve stage talks to the pipeline (bus, status,
  backfill) and the Repository only, never to the other stages; `views.py` builds responses.
  - REST under /api: health (PipelineStatus: per-exchange last poll, queue, filings by status,
    postponed summaries, pending upgrades, per-model LLM budget with `resets_at_ist`),
    companies, companies/{id}/summaries (newest first), summaries/{id} (= ConcallSummary +
    `id` (= filing id), `filing_status`, `upgrade_pending`, `upgrade`), summaries/{id}/markdown,
    filings?status=&company=&limit= (status_reason, canonical_id, source URL, `postponed`),
    POST backfill (202 + job; GET backfill/{job_id}). Company params accept NSE symbol, BSE
    code, ISIN or id. Every error: `{"error": {"code", "message", "details"}}` (`errors.py`).
  - WebSocket /ws/summaries[?company=]: envelope `{"type","id","ts","data"}`; types hello
    (server time + latest WS_RECENT_SUMMARIES), summary_ready / summary_updated (full summary,
    updated adds `update_reason`), filing_status_changed (lightweight), ping (every
    WS_PING_SECONDS when quiet), error (unknown company -> close 4404). `feed.py`: ONE bus
    subscription, envelopes built once, fanned out to a bounded drop-oldest queue per client.
    Event payloads carry `company_id` for the filter; events have an `id`.
  - CORS for CORS_ORIGINS (Vite at :5173). `static.py` serves FRONTEND_DIST_DIR at / with SPA
    fallback when index.html exists; /api and /ws never fall back.
  - Tests (`tests/serve/`): Starlette TestClient (sync) runs the lifespan in its own loop, so
    the seeded DB + pipeline are built inside a test `pipeline_factory` on a temp-file SQLite DB
    (`tests/serve/helpers.py`); publish on the bus with `client.portal.call(bus.publish, ...)`.
    NoKeyLLMClient + watcher disabled: never a real API or exchange call.
- **Frontend** (`frontend/`, Phase 6): React 19 + Vite + TypeScript, plain CSS modules, no
  UI framework. **UI work never spends Gemini quota:** start the backend with
  `GEMINI_API_KEY= uv run python -m concalliq run` (and/or `WATCHER_ENABLED=false`) and use the
  existing data/ summaries. Dev: `npm run dev` on :5173 proxies /api and /ws to
  VITE_BACKEND_URL (default http://127.0.0.1:8000); `VITE_API_BASE` / `VITE_WS_URL` default to
  same origin. Prod: `npm run build` -> frontend/dist, served by the backend at / (SPA fallback).
  - `src/types.ts` mirrors serve/schemas.py; `api.ts` (fetch, ApiError with the backend's error
    message), `hooks/useLiveFeed.ts` (WebSocket, backoff 1 s -> 30 s, latest handlers in a ref),
    `App.tsx` (data loaded inside effects with cancellation; bump a version to reload),
    components: CompanyList, SummaryView (each item a `<details>` with its quotes; ⚠ + reason
    for flags; provenance: models used, fallback badge "upgrade pending until <IST>", grounding
    stats), NoSummary (latest_filing status + reason: Maruti/L&T "transcript only on company
    website"), LiveActivity, StatusPanel (collapsible footer: /api/health + /api/filings),
    Toasts. summary_ready -> refresh list + "new" dot + toast; summary_updated -> replace the
    open summary in place with "Updated: <reason>".
  - Backend additions for it: CompanyOut.latest_filing (newest canonical transcript filing),
    SummaryResponse.company_id, WebSocket `filing_detected` (transcripts / audio only).
  - Tests: Vitest + Testing Library (jsdom), `src/test/fixtures.ts` (a fixture summary JSON,
    `mockApi` fetch router, `MockWebSocket`). ESLint flat config incl. the React Compiler rules
    (`react-hooks` v7: no setState called synchronously inside an effect).
- **Rendering rules shared by both renderers** (`summarize/markdown.py value_with_unit` and
  `frontend/src/format.ts valueWithUnit`, same alias table, same test cases): a key metric's
  unit is appended only for the words the value doesn't already say (% = percent, bps = basis
  points, crore = crores = Cr, ₹ = Rs = INR, million = mn, billion = bn ...), never a space
  before %. Fix display issues in the renderers, never in the stored data.
- **Fallback marking:** `serve/views.is_fallback` = an upgrade is queued, or any of
  `meta.models_used` (else `meta.model`) isn't the *configured* GEMINI_MODEL; exposed as
  `fallback` (+ `primary_model`) on summaries and list items and `latest_fallback` on companies.
  A manual GEMINI_MODEL override counts too (the six lite summaries of 26 Nov).
- **Provenance is truthful (27 Nov):** `meta.model` = the model that WROTE the summary (answered
  its last call), `meta.primary_model` = GEMINI_MODEL then, `meta.models_used` = every model that
  answered; the `summaries.model` column stores the writer. Older stored meta (no
  `primary_model`) is read by `SummaryMeta._read_older_meta` (old `model` was the primary).
  Never relabel a stored model to steer the upgrade logic. `list_summaries_not_written_by`
  checks every model used. `AUTO_UPGRADE_ON_STARTUP` (default true): startup queues upgrades
  for summaries another model wrote; false keeps them (the six gemini-3.6-flash samples: queue
  cleared by deleting the `summary_upgrades` rows; the user's .env needs
  AUTO_UPGRADE_ON_STARTUP=false or the next `run` re-queues them).
- **Docker** (Phase 7a): multi-stage `Dockerfile` (node:26-slim builds the UI; python:3.12-slim
  + tesseract-ocr; `uv sync --frozen` from uv.lock with uv 0.11.19 mounted only at build time,
  cache mount: no uv or cache in the image; non-root uid 1000; ~1 GB, of which PyMuPDF 2.x
  with its onnxruntime/numpy is ~250 MB). `docker-compose.yml`: one service, env from .env
  (`CONCALLIQ_ENV_FILE` to pick another), `environment` pins the container layout
  (API_HOST=0.0.0.0, DATA_DIR=/app/data, ...) over .env, ./data mounted (`CONCALLIQ_DATA` to
  pick another), port 8000 (`CONCALLIQ_PORT`) published on the host's **127.0.0.1** only (no
  auth; `CONCALLIQ_BIND=0.0.0.0` opens it), healthcheck on /api/health, `init: true`,
  stop_grace_period 40s, restart unless-stopped. Outside Docker API_HOST stays 127.0.0.1.
  `examples/` is in the image (`docker compose exec concalliq python examples/ws_client.py`).
  **Never test Docker with the real key:** ./data is mounted, so the queued summary upgrades
  would start. Test with `CONCALLIQ_ENV_FILE=<a copy of .env.example> CONCALLIQ_DATA=<a copy
  of data/> docker compose up --build`. Verified on Apple Silicon (linux/arm64) 2026-11-27.
- **Makefile:** `setup` (uv sync + npm install), `run` (builds frontend/dist only if missing,
  so it works from a fresh clone), `build`, `dev` (backend with an empty GEMINI_API_KEY + Vite;
  `make -j2`), `test` (pytest + vitest), `coverage` (pytest --cov + `npm run test:coverage`,
  @vitest/coverage-v8), `lint`, `samples` (`scripts/make_samples.py`: samples/<SYMBOL>/ +
  generated samples/README.md from the DB; refuses unless every latest summary is by a full
  Flash model, never lite; tested in tests/test_make_samples.py).
- **Secrets:** .env is gitignored; checked 2026-11-27 that the key (53 chars, not the old
  `AIza...` form, so check by exact value, never print it) appears in no file but .env, not in
  git history, not in the Docker image.
- **README still to write (later):** free-tier limits (20/day/model, reset time), expected calls
  per transcript (chunks + 1 at 16k tokens: ~2 for one session, ~3 for media + earnings call;
  15 for the six current transcripts), and how a reviewer runs it with their own key
  (GEMINI_API_KEY, raise GEMINI_DAILY_LIMIT for a paid key).
  The model that answered is recorded per call (`meta.calls`), in `meta.models_used` and in
  the Markdown footer. The cache is read under the primary model only and written under the
  model that answered, so fallback answers are never replayed once the primary is back. Quota
  spent or every model down: the filing stays EXTRACTED (no attempt counted) with
  status_reason "summary postponed, will retry: ...", and the run stops. Never switch the
  default model to a lite one because of an outage.
- **Summary schema** = the assignment's field names, in `models.py` (`ConcallSummary`, the
  contract with the serve stage); `summarize/schema.py` holds the LLM-facing map/reduce shapes.
  Saved to `data/summaries/<company>/FYxx-Qn.{json,md}` and the `summaries` table (JSON + Markdown).
- **Shared, non-stage modules** any stage may import: `models.py`, `storage/`, `dedup.py`,
  `timeutils.py`, `textnorm.py` (unicode clean-up used by extract *and* by summary grounding),
  `net/` (polite HTTP + PDF download), `config.py`, `logging.py`.
- **Pipeline** (`concalliq/pipeline/`, Phase 4): the orchestrator, not a stage: it may import
  the stages (they still never import each other). `watcher.py` polls both exchanges every
  `POLL_INTERVAL_SECONDS` (120, ±`POLL_JITTER_FRACTION`) over the last `WATCH_LOOKBACK_DAYS`
  (3) IST days (longer windows split into 60-day requests), logs a `poll_cycle` heartbeat and
  queues new DISCOVERED filings. `worker.py`: **a job is a company**; a worker advances its ready
  filings oldest first (re-reading the list after each: steps change siblings), each through
  every step it can, then its due upgrades; `WORKER_CONCURRENCY` (2) companies in parallel.
  Status is the checkpoint, so `sweep()` (startup + every poll) is the crash recovery and the
  retry scheduler: a filing with attempts is due at `updated_at + base * 2^(attempts-1)`
  (capped). An LLM outage (no model answers) pauses summarising for `LLM_OUTAGE_PAUSE_SECONDS`.
  An upgrade that finds the primary out (503 after retries) pauses **all** upgrades until the
  time the stage re-queued it for (new summaries carry on: they can fall back). LLM steps take
  turns across workers (`Worker._llm_turn`) and re-check the pauses once it's their turn, so an
  outage is paid for once, not once per company (27 Nov: six upgrades x 2 requests on one 503).
  Events (`events.py`): filing_detected, filing_status_changed, summary_ready (once),
  summary_updated (upgrade, or a late copy added to sources), pipeline_error; each subscriber
  has a bounded queue that drops its oldest event when full. The worker publishes status
  changes by diffing the company's filings before/after each step. `service.py`: start
  (queue upgrades for other-model summaries, start workers, sweep), poll loop, graceful stop
  (`SHUTDOWN_TIMEOUT_SECONDS`, then cancel), backfill (same worker path, then drain),
  optional `BACKFILL_ON_EMPTY_DB`. Without GEMINI_API_KEY the pipeline uses `NoKeyLLMClient`:
  everything runs, summaries wait as EXTRACTED.
- **HTTP politeness:** all outbound HTTP goes through `net/http.py` `PoliteHttp` (per-host rate
  limit, tenacity retries with backoff/Retry-After, circuit breaker, follows redirects). Exchange
  base URLs are settings (`NSE_BASE_URL`, `BSE_API_BASE_URL`, `BSE_SITE_BASE_URL`).
- **Watchlist:** `config/watchlist.yaml`, loaded by `concalliq/watchlist.py`. ISINs are
  check-digit validated. Symbols and scrip codes were verified live; ISINs come from NSE's
  `sm_isin` (BSE's header API returned 403). The NSE parser logs `watchlist_isin_mismatch` if they
  drift. Bharti Airtel replaced ITC (ITC holds no earnings calls).

## Conventions

- Python 3.11+ (venv pinned to 3.12 via `.python-version`), managed with `uv`; deps in `pyproject.toml`.
- Async throughout (httpx, SQLAlchemy async). Retries with tenacity; per-exchange rate limits from settings.
- The Repository returns pydantic models, never ORM rows; each method is its own transaction.
- Test helpers live in `tests/factories.py` (don't import from `conftest.py`). Tests build
  `Settings(_env_file=None, ...)` so a developer's real `.env` never leaks in.
- Parser tests use **real** exchange responses saved in `tests/fixtures/` (records unmodified,
  just a subset). When an exchange changes its API, refresh fixtures from a live probe.
- Extract tests use trimmed **real** transcripts in `tests/fixtures/transcripts/` (see its README)
  plus synthetic PDFs built in `tests/extract/pdfs.py`. When tuning a heuristic, re-run it over
  all PDFs in `data/raw/` and check no transcript regresses before changing tests.
- Pipeline tests (`tests/pipeline/helpers.py`) drive poll cycles by hand (`cycle()`), mock the
  exchanges with respx (`FakeExchanges`, records shaped like the real fixtures) and use a clock
  that starts at the real now (backoff compares it with DB timestamps).
- Tests must not depend on today's date: pin it (e.g. monkeypatch `ist_today`) when a code path
  computes a window from "now".
- Runtime files go under `DATA_DIR` (gitignored). Sample outputs for the README go in `samples/` (committed):
  `samples/<symbol>/` = transcript.pdf (or source_url.txt if > 5 MB), transcript.txt (cleaned),
  summary.json, summary.md; `samples/README.md` table with the model per company. Only
  summaries by a full Flash model (gemini-3.8-flash or gemini-3.6-flash), **never lite**.
