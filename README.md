# ConcallIQ

ConcallIQ watches the NSE and BSE announcement feeds for earnings-call ("concall") transcripts
of a watchlist of eight listed Indian companies. When one is filed, it downloads the PDF, turns
it into clean, speaker-attributed text and writes a structured summary with Google Gemini, in
which every statement carries a verbatim quote that code checks against the transcript. Each
summary is saved as JSON and Markdown, served over a REST API, pushed to any subscriber over a
WebSocket and shown in a small React UI. One command runs all of it.

```mermaid
flowchart LR
    NSE[NSE announcements API]
    BSE[BSE announcements API]
    Gemini[Gemini API]
    subgraph app["One process: python -m concalliq run"]
        W["Watcher<br/>polls every ~2 min"]
        I["1 · Ingest<br/>classify, de-duplicate, download"]
        E["2 · Extract<br/>text, OCR, speaker turns, quarter"]
        S["3 · Summarize<br/>map-reduce + grounding check"]
        DB[("SQLite<br/>via Repository")]
        BUS{{"Event bus"}}
        API["4 · REST API"]
        WS["4 · WebSocket feed"]
        UI["React UI"]
    end
    NSE --> W
    BSE --> W
    W -->|"new filings, one job per company"| I --> E --> S
    S <--> Gemini
    I <--> DB
    E <--> DB
    S <--> DB
    W -. events .-> BUS
    S -. events .-> BUS
    BUS --> WS
    DB --> API
    API --> UI
    WS --> UI
    WS --> Sub["any subscriber"]
```

The four stages only talk through shared pydantic models (`concalliq/models.py`) and the
storage layer: no stage imports another. The pipeline (watcher, worker pool, event bus) wires
them together, and the serve stage runs the pipeline inside the web server's process.

## Quick start

### Prerequisites

- **Docker Desktop** for the one-command start. Or, without Docker: Python 3.11+ with
  [uv](https://docs.astral.sh/uv/), Node 20.19+ (or 22.12+), and `brew install tesseract`
  (OCR, only used for scanned PDFs; the Docker image already has it).
- Optionally a **Gemini API key**: create one in Google AI Studio (aistudio.google.com, "Get API
  key"); the free tier is enough. Without a key everything runs except the summaries
  themselves: filings are found, downloaded and extracted, and wait as `EXTRACTED` until a key
  is set.

### 1. Configure

```bash
cp .env.example .env
```

In `.env`, set `GEMINI_API_KEY=` to your key, and for the first start also
`BACKFILL_ON_EMPTY_DB=true`. Otherwise an empty database only looks at the last 3 days, and
there may be nothing to show until a company files its next transcript. With the backfill the
first start fetches the latest results season (about 6 transcripts and 15 Gemini requests;
see [the free tier](#the-gemini-free-tier)). Every other setting is documented in
`.env.example`.

### 2. Run

**With Docker** (one command):

```bash
docker compose up --build
```

Open **http://localhost:8000**. The first build takes a few minutes. The UI's status footer
(and `GET /api/health`) shows the polls, the queue and the LLM budget. The first backfill
takes about a minute (exchange requests are spaced 2 seconds apart, by design); the summaries
follow at 1–5 minutes each. `docker compose down`
(or Ctrl-C) stops it cleanly: unfinished work resumes on the next start. `./data` is mounted,
so the database, PDFs and summaries survive restarts.

Compose options, set in the shell or in `.env`:

| Variable | Default | What |
|---|---|---|
| `CONCALLIQ_PORT` | `8000` | host port for the UI, API and WebSocket |
| `CONCALLIQ_BIND` | `127.0.0.1` | host address the port is published on. The API has no authentication, so it stays on loopback; `0.0.0.0` opens it to your network |
| `CONCALLIQ_ENV_FILE` | `.env` | the settings file passed to the container |
| `CONCALLIQ_DATA` | `./data` | the folder mounted as the data directory |

To try it without a key (or without touching your data), use
`CONCALLIQ_ENV_FILE=.env.example CONCALLIQ_DATA=/tmp/data-copy docker compose up`.
`GEMINI_API_KEY= docker compose up` does not do that: a shell variable only fills `${…}` in
`docker-compose.yml`, and the container's settings come from the env file.

**Without Docker:**

```bash
make setup     # uv sync (Python .venv) + npm install (frontend)
make run       # builds the UI if it isn't built yet, then everything on http://127.0.0.1:8000
```

`make` only wraps these commands: `uv sync`, `cd frontend && npm ci && npm run build`, then
`uv run python -m concalliq run`. `make help` lists the rest (`dev`, `test`, `coverage`,
`lint`, `samples`).

### 3. Subscribe to the WebSocket

```bash
uv run python examples/ws_client.py                      # all companies
uv run python examples/ws_client.py --company INFY       # NSE symbol, BSE code, ISIN or id
docker compose exec concalliq python examples/ws_client.py   # from inside the container
```

Any WebSocket client works: connect to `ws://localhost:8000/ws/summaries` (optionally
`?company=INFY`). Every message is one JSON envelope:

```text
{"type": "summary_ready", "id": "3f0c9a…", "ts": "2026-11-27T11:12:55.68Z",
 "data": {"id": 130, "company_id": 3, "company": "Infosys Ltd", "quarter": "Q2 FY27",
          "tldr": [{"text": "…", "based_on": ["g1"], "flags": []}], "key_metrics": [...], ...}}
```

| `type` | `data` |
|---|---|
| `hello` | first message: server time and the latest summaries |
| `summary_ready` | a new summary, in full (the same JSON as `GET /api/summaries/{id}`) |
| `summary_updated` | a summary replaced (redone with a better model, or a late copy added to its sources), in full, plus `update_reason` |
| `filing_detected` | a new transcript or audio-only announcement |
| `filing_status_changed` | `filing_id`, `company`, `old_status`, `new_status`, `reason` |
| `ping` | after 25 s without other messages |
| `error` | e.g. an unknown `?company=`; the server then closes with code 4404 |

Each client has its own bounded queue: a slow client loses its oldest messages and never slows
the pipeline or the other clients.

### Other commands

```bash
uv run python -m concalliq backfill --company INFY --quarters 4   # past calls, same worker path
uv run python -m concalliq backfill --all --days 120
uv run python -m concalliq watch                                  # the pipeline without the web server
uv run python -m concalliq summarize --pending --plan             # what a run would cost; no API call
uv run python -m concalliq summarize 14 130 --reverify            # re-run the grounding check; no API call
uv run python -m concalliq extract some/transcript.pdf            # inspect any PDF's extraction
```

`POST /api/backfill {"company": "INFY", "quarters": 4}` starts the same backfill from the API.

## Sample output

[`samples/`](samples/) holds the real output for the six companies that filed a transcript PDF
for Q2 FY27: the PDF, the cleaned text, the JSON and the Markdown summary. All six were written
by `gemini-3.6-flash` on 27 Nov 2026 (why not the primary model, `gemini-3.8-flash`: see
[limitations](#limitations-and-known-issues)).

| Company | PDF pages | Map chunks | LLM calls | Tokens | Kept / flagged / dropped |
|---|---|---|---|---|---|
| HDFC Bank | 17 | 1 | 2 | 33,653 | 29 / 7 / 7 |
| ICICI Bank (media + analyst call) | 42 | 2 | 3 | 57,242 | 38 / 4 / 1 |
| Infosys (media + analyst call) | 48 | 2 | 4 | 78,677 | 45 / 11 / 1 |
| Tata Consultancy Services | 29 | 1 | 2 | 31,646 | 37 / 7 / 1 |
| Sun Pharmaceutical Industries | 19 | 1 | 2 | 34,213 | 39 / 2 / 2 |
| Bharti Airtel | 18 | 2 | 3 | 40,758 | 41 / 9 / 1 |

*Kept* items passed the grounding check, *flagged* items (counted in kept) passed but are only
partly backed by their quotes, *dropped* items failed it ([how](#preventing-hallucination)).
Infosys took 4 calls because Gemini once answered the merge step with an empty summary, which
is rejected and retried. Maruti Suzuki and Larsen & Toubro have no sample: their exchange
filings are cover letters that point to an HTML page on the company website.

## The Gemini free tier

The project runs on Gemini's free tier, which allows **20 requests per day per model**.
Failed requests count too, and the quota day ends at midnight US Pacific (13:30 IST). The
pipeline treats that as a hard budget:

- **Calls per transcript.** One map call per ~16k-token chunk (`SUMMARY_CHUNK_TOKENS`), plus one
  reduce call: 2 calls for a typical one-session transcript, 3 when the PDF holds a media call
  and an analyst call, 4 with a retry. The six samples took 16 calls in total.
- **Daily budget.** Every request is counted per model in the database (`llm_usage`). Before a
  summary starts, its calls are estimated and it runs on the first model of the chain whose
  remaining budget, minus a reserve of 2 for retries, fits. If none fits, it waits as
  `EXTRACTED`, "postponed: daily LLM budget exhausted, resumes after 13:30 IST on …", and picks up
  after the reset. `summarize --pending --plan` shows this without calling the API.
- **Fallback chain.** `gemini-3.8-flash` → `gemini-3.6-flash` → `gemini-3.5-flash-lite`, each
  with its own quota. A call moves to the next model when one stays overloaded (503) after its
  retries, or answers a 429 that asks to wait for hours (its daily quota is spent). A short 429
  only backs off.
- **Upgrades.** A summary a fallback model wrote is queued to be redone when the primary is
  expected back. An upgrade may only use a model ranked above the weakest one that wrote it, so
  a lite summary can go to 3.8- or 3.6-flash, and a 3.6-flash one only to 3.8-flash. With
  `AUTO_UPGRADE_ON_STARTUP=true` (the default) every start also queues any summary another
  model wrote; `false` keeps such summaries as they are. The samples are kept on 3.6-flash
  that way, with their upgrade queue cleared.
- **Outages.** If no model answers, summarising pauses (downloads and extraction carry on), and
  one failed upgrade holds back the others: an outage costs one upgrade's retries, not one set
  per company.

**With your own key:** set `GEMINI_API_KEY`. On a paid tier raise `GEMINI_DAILY_LIMIT` (or set
per-model limits in `GEMINI_DAILY_LIMITS`). `GEMINI_MODEL` and `GEMINI_FALLBACK_MODELS` choose
the chain. Validated answers are cached on disk (`data/cache/llm`), so re-running a summary
with the same prompt costs nothing.

## Design decisions and trade-offs

### Getting data out of NSE and BSE

Both exchanges serve their announcement lists as JSON to their own websites. These endpoints
are undocumented and can change. Their quirks, as probed live in Nov 2026, are documented in
`concalliq/ingest/nse.py` and `bse.py`:

- **NSE** answered its API without cookies, while its homepage returned 403. So the client
  doesn't warm up a session first. It only fetches the homepage for fresh cookies if the API
  returns 401/403, then retries once. Mid-project NSE moved its API from `nseindia.com` to
  `nseindia.in` (301 redirects). The client follows redirects, and the base URLs are settings,
  so the next move is a config change.
- **BSE** needs `Referer`/`Origin` headers. Its `HEADLINE` field sometimes carries the real
  subject (HDFC Bank's transcript is filed as an "Analyst / Investor Meet - Outcome").
- **All outbound HTTP** goes through one polite client (`net/http.py`):
  - browser-like headers;
  - a per-host rate limit (30 requests/minute per exchange, 10 for company websites);
  - retries with exponential backoff and jitter on timeouts, 5xx and 429, honouring
    `Retry-After`;
  - a circuit breaker that stops calling a host for 5 minutes after 3 failures in a row.
- **Polling** asks for each company's announcements, not the whole market's: 8 companies × 2
  exchanges every ~2 minutes, about 8 requests a minute in total.

### Finding the transcripts among the announcements

A rule-based classifier (`ingest/classifier.py`) labels every announcement TRANSCRIPT,
AUDIO_ONLY or NOT_RELEVANT, and stores the reason. Rules beat an LLM here: they are free,
instant and explainable. The exchanges' own categories turned out unreliable: NSE files
transcripts under both "Updates" and "Analysts/Institutional Investor Meet". So the rules read
the subject, the description and BSE's "Earnings Call Transcript" subcategory. Every
announcement is stored, irrelevant ones as `SKIPPED`, so re-polling is idempotent and the
classification can be audited.

### De-duplication across exchanges

Most companies file the same transcript on both exchanges, sometimes a day apart, sometimes
as a corrected re-upload. The rules, in `dedup.py`:

1. Before download: same company, both transcripts, other exchange, within 2 days on the IST
   calendar → `DUPLICATE`, not even downloaded.
2. After download: identical SHA-256 → `DUPLICATE`.
3. After extraction, once the quarter is known: another exchange's copy of the same quarter
   → `DUPLICATE`. A newer upload on the same exchange supersedes the older one.

A duplicate always points at one canonical filing, and the summary lists every copy as a
source. If the canonical copy later fails, its best duplicate is promoted, so one bad download
never loses the call.

### Extraction

- **Text.** PyMuPDF with line positions, so two-column pages are read column by column.
- **Cleaning** removes layout noise only: repeated headers and footers, page numbers, broken
  line wraps, ligatures and font artefacts. It never rewrites words, because the summary's
  quotes are checked against exactly this text.
- **Speaker turns.** Turns are split on the many label styles the PDFs use ("Name:", a name
  alone on a line, "Name – designation", "Name's opening remarks"), checked against the
  participants list and the moderator's introductions to tell management from analysts.
- **Sessions.** Infosys and ICICI Bank file a media call and an analyst call in one PDF; each
  turn is tagged with its session.
- **Quarter and call date.** Read from the first pages; a stated quarter is checked against the
  call date.
- **OCR.** Tesseract runs only when a PDF has almost no text layer (under 200 characters a
  page). It is a fallback, and none of the real transcripts needed it.
- **Not a transcript.** A cover letter or a presentation is `SKIPPED` with the reason. A cover
  letter's links are followed once if they look like a transcript PDF; HTML pages are not
  crawled.

### Why map-reduce, even with a large context window

Gemini could read a whole transcript in one call, but I chose map-reduce for faithfulness:
- **Map:** each chunk (whole speaker turns, a question kept with its answer, sessions never
  mixed) is turned into candidate items, each with 1–3 verbatim quotes.
- **Reduce:** the candidates are merged, the best Q&A picked, and a TL;DR written that may only
  cite merged items by id.

This keeps every item tied to quotes from a small, checkable span, which one call over 40
pages did less reliably. At 16k-token chunks a typical transcript is still only 2–3 calls,
which matters on a 20-request daily budget.

### Preventing hallucination

The model is never trusted to judge its own grounding. `summarize/verify.py` checks every item
in code, against the same cleaned text:

- **Dropped:**
  - a quote that isn't in the transcript (not word for word, nor a 92%+ fuzzy match);
  - a fuzzy match whose numbers differ from the passage it matched (99% similar text can hide
    18.8% written as 21.8%);
  - any number in an item's own words that isn't in that item's quotes (so "INR1,61,000" and
    "₹1,61,000 crore" are compared by value, and "5G" isn't the number 5);
  - a fact (key metric, guidance, management commentary) that only a questioner said: HDFC
    Bank's "margins 3.32" came from an analyst's question, and management never stated it;
  - a TL;DR line whose numbers aren't stated as fact by the items it cites.
- **Flagged** (kept, marked ⚠ with the reason in the Markdown and the UI):
  - a paraphrase that uses a key term (NIM, CASA, margin, guidance, TCV, …) its quotes don't
    contain;
  - a metric or segment name its quotes don't contain;
  - a quote matched only approximately, or attributed to a different speaker.

**The flag rate is high: 19–24% of kept items on four of the six samples.** Most flags are
genuine: gemini-3.6-flash paraphrases with terms its quotes don't contain ("in constant
currency", "headwinds", "Bharti Hexacom revenue" for a quote that doesn't say Hexacom). I show
flags rather than hide or silently drop them, so a reader can see exactly what is only partly
backed. A stricter prompt (v4, requiring a quote to name every entity or segment used in a
metric's name) is written but not yet run on all companies: that needs another day of
free-tier quota.

### Real time means polling

Neither exchange offers push notifications, webhooks or a stream, so "the moment it is filed"
means polling. Every ~2 minutes (±10% jitter) the watcher asks for each company's last 3 days,
so a missed poll or a restart never loses a filing. Re-seen announcements are ignored. A new
transcript is downloaded and extracted within seconds of being seen. The summary follows in 1–5
minutes on the free tier, longer when Gemini is overloaded. Polling more often would only add
load on the exchanges' undocumented APIs for little gain.

### State: SQLite, an in-process event bus, and the status as checkpoint

- **One process.** One process and a SQLite file (WAL mode, async SQLAlchemy) are all a
  watchlist of eight companies needs, and keep "one command" true.
- **The checkpoint.** Each filing's status is the last step that succeeded. A failure counts
  an attempt and retries with exponential backoff; after 3 it is `FAILED`. A restart simply
  continues every unfinished filing.
- **Events** go through an in-process bus with one bounded queue per subscriber.

I would move to **Postgres** once there is more than one process: several workers, an API
scaled out, or many companies. I would add **Redis Streams or Kafka** when other services need
the events durably, with replay and consumer groups, instead of a live WebSocket. The
Repository and the event bus are the only places that would change.

## Summary schema

The assignment's example uses plain strings for `tldr`, `management_commentary`, `guidance` and
`risks`, and small objects for `segment_performance`, `key_metrics` and `notable_qa`. I kept
every field name and changed the shapes where faithfulness needed it:

| Change | Why |
|---|---|
| Every item is an object with `evidence` (verbatim quote + speaker) and `flags`, instead of a string | the claim can be checked, by code and by a reader; the UI expands each item to its quotes |
| TL;DR lines are `{text, based_on: [item ids]}` | a TL;DR line may only restate items that survived the check |
| Items get an `id` (`mc1`, `km2`, …) | so the TL;DR can cite them |
| `key_metrics` gain `period` and `unit` | "11.2%" means little without "Sep-26, YoY"; the unit is rendered once, not twice |
| `notable_qa` gains `session` | Infosys and ICICI hold a media call and an analyst call in one PDF |
| `source` can be `company_website (linked from BSE filing)`; new `sources` list | a transcript is usually filed on both exchanges; all copies are listed |
| New `tone` (label, score −1…1, rationale) | the management-tone bonus |
| New `meta`: `model` (the model that wrote it), `primary_model` (the one configured), `models_used`, a per-call record (model, tokens, fallback reason), prompt version, chunks, calls, tokens, transcript hash, verification counts and reasons | provenance: what produced this summary, and what the check removed |

`samples/*/summary.json` shows the full shape; `concalliq/models.py` (`ConcallSummary`)
defines it.

## Bonus items

- **Caching:** downloaded PDFs are stored once (deduplicated by hash) and never re-fetched.
  Validated LLM answers are cached on disk by prompt version, model and input, so re-running
  costs no quota. `--reverify` re-checks summaries from saved drafts with no LLM call.
- **Tone scoring:** label, score and rationale per call, shown in the UI and the Markdown.
- **Audio-only filings:** an announcement with only a recording link is stored as
  `AUDIO_ONLY`. When the transcript arrives, the recording is linked to it and listed as a
  source.
- **Backfill:** `backfill --company X --quarters N` (or `--days N`) from the CLI, `POST
  /api/backfill` from the API, and `BACKFILL_ON_EMPTY_DB` on first start. Backfills run through
  the same worker path, so de-duplication and budgets apply.

## REST API

Interactive docs at `/docs`. Every error is `{"error": {"code", "message", "details"}}`;
company parameters accept an NSE symbol, a BSE scrip code, an ISIN or an id.

| Endpoint | What |
|---|---|
| `GET /api/health` | last poll per exchange, queue, filings by status, postponed summaries, per-model LLM budget with reset time |
| `GET /api/companies` | the watchlist with each company's latest quarter, tone and (if no summary) why |
| `GET /api/companies/{id}/summaries` | a company's summaries, newest first |
| `GET /api/summaries/{id}` / `…/markdown` | one summary as JSON (with quotes and flags) or Markdown |
| `GET /api/filings?status=&company=` | every announcement with its status, reason and source URLs |
| `POST /api/backfill`, `GET /api/backfill/{job_id}` | start a backfill job (202) and follow it |

## Testing

```bash
make test          # 656 pytest + 37 Vitest tests
make coverage      # with coverage: Python 97%, frontend 93% of lines
make lint          # ruff + ESLint
uv run pytest -m live   # opt-in: real NSE/BSE requests, and one real Gemini summary (~2 requests)
```

- **No network in unit tests:** `pytest-socket` blocks real sockets, so an accidental network
  call fails the test.
- **Exchanges:** mocked with `respx`, replaying **real** saved responses in `tests/fixtures/`.
- **Extraction:** tested on trimmed real transcripts plus synthetic PDFs (two columns, headers,
  scanned pages).
- **The LLM:** a fake client, and a stand-in for the Gemini SDK to test retries, 503/429
  fallback, the daily budget and upgrades.
- **The pipeline:** tested end to end with a controllable clock.
- **The API and WebSocket:** tested with Starlette's TestClient on a temporary database.
- **The UI:** tested with Vitest and Testing Library, with fetch and the WebSocket mocked.
- **Skipped test:** the OCR test runs only when Tesseract is installed.

## Limitations and known issues

From what actually went wrong while building and running it:

- **Undocumented exchange APIs.** Endpoints, parameters and domains can change without notice:
  NSE's moved from `.com` to `.in` mid-project. BSE occasionally answered HTTP 400 during
  polling (twice on 27 Nov, for different companies); the next poll recovered.
- **IP blocking.** Both sites are hostile to scrapers (NSE's homepage returned 403). Polite rate
  limits help, but a blocked IP would stop ingestion until the circuit breaker's retries succeed.
- **No XBRL.** Neither API exposed an XBRL link for these filings, so metadata comes from the
  announcement and the PDF text, not from XBRL.
- **Cover-letter-only filings.** Maruti Suzuki and L&T file a letter pointing to an HTML page
  on their website. The pipeline records "transcript only on company website" and does not
  crawl websites.
- **Gemini overload and the free tier.** On 27 Nov `gemini-3.8-flash` answered every request
  with 503 or 504 (18 failed requests). The samples are therefore on `gemini-3.6-flash`, the
  next full Flash model, and never on the lite model. 20 requests/day per model limits a day's
  output to roughly 6–9 transcripts per model.
- **Flag rate** of 19–24% on four companies (see [above](#preventing-hallucination)); prompt v4
  is written but not yet run on all of them.
- **Heuristic extraction.** Speaker labels vary between companies. Two layouts mis-attributed
  turns until fixed (a heading run into its paragraph; a one-word analyst name), and an unseen
  layout could do it again. Multi-call PDFs rely on title lines to split sessions. OCR quality
  is untested on real scanned transcripts (none of these needed it).
- **Fuzzy matching.** A slightly misquoted quote (an added "%" or "So,") is flagged, not
  dropped. A quote broken across a page boundary can fail to match and be dropped. The
  speaker and "only said by a questioner" checks only apply to quotes found word for word.
- **Latency.** About 2 minutes to detect a filing, plus minutes to summarise; not sub-second.
- **Operations:**
  - one process and one SQLite file, so it can't scale out as is;
  - backfill jobs started from the API are tracked in memory (the filings they find are not);
  - no authentication (it binds 127.0.0.1 locally, and Docker publishes only on loopback);
  - the Docker image is about 1 GB, a quarter of which is PyMuPDF's dependencies.

## What I'd do with more time

- Run prompt v4 on all companies with `gemini-3.8-flash`, and build a small hand-checked set of
  summaries to measure what is missed, not just what is unbacked.
- Add a second LLM provider to the fallback chain, so one vendor's outage doesn't stop
  summaries.
- Per-company website adapters for transcripts published only as HTML (Maruti, L&T), and XBRL
  parsing if the exchanges expose it.
- A larger corpus of real transcripts as regression tests for extraction (speaker labels,
  multi-call PDFs, scanned pages).
- Postgres, a durable event stream with replay (the envelope ids are there; the server doesn't
  replay yet), persistent backfill jobs, API keys for the API and WebSocket, and metrics and
  alerts for failed polls and the LLM budget.
- A smaller Docker image.

## AI usage

Built with AI assistance (Claude Code), as the assignment encourages. I directed and reviewed
every phase: scope, design decisions, corrections after reading real outputs, and the final
review.

## Project layout

```
concalliq/
  ingest/       stage 1: NSE/BSE clients, classifier, discovery and download
  extract/      stage 2: PDF text, cleaning, OCR, speaker turns, metadata, cover-letter links
  summarize/    stage 3: chunker, prompts, Gemini client + budget, grounding check, Markdown
  serve/        stage 4: FastAPI REST API, WebSocket feed, static UI; runs the pipeline
  pipeline/     watcher, worker pool, event bus (the orchestrator, not a stage)
  storage/      SQLite tables + Repository (the only SQL access)
  net/          polite HTTP client and validated PDF download
  models.py     the shared pydantic models (the stages' only contract)
  dedup.py, timeutils.py, textnorm.py, config.py, watchlist.py, logging.py, __main__.py (CLI)
frontend/       React + Vite + TypeScript UI
config/         watchlist.yaml (the eight companies)
examples/       ws_client.py, a WebSocket subscriber
samples/        sample outputs (see above); regenerate with `make samples`
scripts/        make_samples.py
tests/          pytest suite (fixtures are real exchange responses and trimmed transcripts)
```
