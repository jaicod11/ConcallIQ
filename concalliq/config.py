"""Application settings, loaded from environment variables and an optional `.env` file.

Precedence (highest first): constructor args > environment variables > `.env` > defaults.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Domain terms the grounding check looks for in an item's paraphrase: if one is used there, the
# item's own evidence quotes must use it too (or a synonym after "|"), else the item is flagged.
# Matched case-insensitively at word starts, plural "s" allowed ("margin" matches "margins").
DEFAULT_KEY_TERMS = (
    "NIM|net interest margin",
    "CASA|current account|savings account",
    "GNPA|gross NPA|gross non-performing",
    "NNPA|net NPA|net non-performing",
    "PAT|profit after tax|net profit",
    "ROA|return on asset",
    "ROE|return on equity",
    "LCR|liquidity coverage",
    "LDR|loan to deposit|loan-to-deposit|CD ratio",
    "PSL|priority sector",
    "MCLR",
    "credit cost",
    "slippage",
    "provision",
    "repricing|repriced",
    "back book",
    "floating",
    "rate hike|rate increase",
    "rate cut",
    "tailwind",
    "headwind",
    "margin",
    "guidance|outlook",
    "EBITDA",
    "ARPU",
    "capex|capital expenditure",
    "TCV|total contract value|deal value",
    "attrition",
    "utilisation|utilization",
    "headcount|workforce|employees",
    "constant currency|CC",
    "R&D|research and development",
)

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
ThinkingLevel = Literal["minimal", "low", "medium", "high"]
LogFormat = Literal["console", "json"]


class Settings(BaseSettings):
    """All service settings; each field maps to an env var (GEMINI_API_KEY -> gemini_api_key)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Gemini ---
    # SecretStr so the key never shows up in logs, reprs or tracebacks by accident.
    # Optional at load time: only the summarize stage needs it, and it checks when it starts.
    gemini_api_key: SecretStr | None = None
    # gemini-3.8-flash: newest Flash model, listed as free of charge on the free tier
    # (ai.google.dev pricing page, checked 2026-11-26).
    gemini_model: str = "gemini-3.8-flash"
    # Tried in order, per call, only when the model before is overloaded (503 / 5xx after its
    # retries). Never on 429 (rate limit): that just backs off. Comma-separated; "" = no fallback.
    # Default checked on a free-tier key 2026-11-26: gemini-3.8-flash (GEMINI_MODEL) ->
    # gemini-3.6-flash -> gemini-3.5-flash-lite, each with its own daily quota. Not
    # gemini-3.7-flash: its requests count against gemini-3.8-flash's daily quota.
    gemini_fallback_models: str = "gemini-3.6-flash,gemini-3.5-flash-lite"
    gemini_requests_per_minute: int = Field(default=10, gt=0)
    # Free tier: 20 requests per model per quota day (resets at midnight US Pacific, ~13:30 IST);
    # failed requests count too. Counted in the DB (llm_usage); a model at its cap is skipped.
    gemini_daily_limit: int = Field(default=20, ge=1)
    # Per-model caps that differ, as JSON: GEMINI_DAILY_LIMITS='{"gemini-3.5-flash-lite": 500}'.
    gemini_daily_limits: dict[str, int] = Field(default_factory=dict)
    # Requests per model kept back for retries (503s, an invalid-JSON retry): a summary is only
    # started on a model if its estimated calls fit in limit - used - reserve.
    gemini_budget_reserve: int = Field(default=2, ge=0)
    # Thinking effort per step. The model defaults to "medium"; the map step only extracts
    # quotes from one chunk, so "low" is enough and cheaper. Values: minimal/low/medium/high.
    gemini_map_thinking_level: ThinkingLevel = "low"
    gemini_reduce_thinking_level: ThinkingLevel = "medium"
    gemini_max_attempts: int = Field(default=4, ge=1)  # per call, on 429 / 5xx / timeouts
    gemini_timeout_seconds: float = Field(default=180.0, gt=0)

    # How long to wait before trying the primary model again to upgrade a summary a fallback
    # model wrote, when Gemini gave no retryDelay (a 503 outage rather than a spent quota).
    summary_upgrade_retry_minutes: int = Field(default=60, ge=1)

    # --- Summarize stage ---
    # Chunk budget for the map step, estimated as characters / 4. 16k tokens (~64k characters)
    # makes a typical 15-40 page transcript one or two map calls; longer ones get more chunks.
    summary_chunk_tokens: int = Field(default=16_000, ge=500)
    # How much of the previous chunk's last turn is repeated as context in the next chunk.
    summary_overlap_chars: int = Field(default=600, ge=0)
    # Minimum rapidfuzz partial_ratio (0-100) for an evidence quote to count as found.
    grounding_min_score: int = Field(default=92, ge=50, le=100)
    # See DEFAULT_KEY_TERMS. As an env var: a JSON list, e.g. GROUNDING_KEY_TERMS='["NIM|..."]'.
    grounding_key_terms: list[str] = Field(default_factory=lambda: list(DEFAULT_KEY_TERMS))
    # Re-runs reuse LLM answers from data/cache/llm instead of spending quota again.
    llm_cache_enabled: bool = True

    # --- Pipeline (watch / backfill) ---
    # Lower bound stops a typo like POLL_INTERVAL_SECONDS=1 from hammering the exchanges
    # (and getting our IP blocked).
    poll_interval_seconds: int = Field(default=120, ge=10)
    # Each wait is the interval +/- this fraction, so polls don't land on a fixed beat.
    poll_jitter_fraction: float = Field(default=0.1, ge=0, le=0.5)
    # Every poll asks for this many past days (IST), so nothing is missed between polls or
    # after the service was down for a while.
    watch_lookback_days: int = Field(default=3, ge=1, le=60)
    # Filings processed at the same time (filings of one company always one after another).
    worker_concurrency: int = Field(default=2, ge=1, le=16)
    # After a failed attempt a filing waits base * 2^(attempts-1) seconds (capped) to retry.
    retry_backoff_base_seconds: float = Field(default=60.0, gt=0)
    retry_backoff_max_seconds: float = Field(default=3600.0, gt=0)
    # When no LLM model can answer at all, summarising pauses this long (others carry on).
    llm_outage_pause_seconds: float = Field(default=600.0, gt=0)
    # On SIGINT/SIGTERM, in-flight steps get this long to finish before they are cancelled.
    shutdown_timeout_seconds: float = Field(default=30.0, gt=0)
    # With an empty database, `watch` first backfills the latest results season.
    backfill_on_empty_db: bool = False
    # At startup, queue an upgrade for every summary (partly) written by another model than
    # GEMINI_MODEL. false: only upgrades queued when a summary is written are run, so summaries
    # kept on a fallback model on purpose (with their queue cleared) stay as they are.
    auto_upgrade_on_startup: bool = True
    # An audio-only announcement up to this many days before a transcript can be its call's.
    audio_link_window_days: int = Field(default=10, ge=1)
    # Events buffered per subscriber (WebSocket client); beyond that the oldest are dropped.
    event_queue_size: int = Field(default=100, ge=1)

    # --- Exchanges ---
    # Exchange base URLs. NSE moved its API from www.nseindia.com to www.nseindia.in in Nov 2026;
    # making these settings means the next move is a config change, not a code change.
    nse_base_url: str = "https://www.nseindia.in"
    bse_api_base_url: str = "https://api.bseindia.com"
    bse_site_base_url: str = "https://www.bseindia.com"
    # Per host of that exchange; 30/min = one request every 2 seconds.
    nse_requests_per_minute: int = Field(default=30, gt=0)
    bse_requests_per_minute: int = Field(default=30, gt=0)
    # Company websites (transcripts linked from cover letters): be at least as polite.
    website_requests_per_minute: int = Field(default=10, gt=0)
    http_timeout_seconds: float = Field(default=30.0, gt=0)
    # Tries per HTTP request (timeouts / 5xx / 429) before the request counts as failed.
    http_max_attempts: int = Field(default=4, ge=1)
    # After this many failed requests in a row, a host is paused for the cooldown.
    circuit_breaker_threshold: int = Field(default=3, ge=1)
    circuit_breaker_cooldown_seconds: float = Field(default=300.0, gt=0)
    # Consecutive failures of one pipeline stage before a filing is marked FAILED.
    max_attempts: int = Field(default=3, ge=1)
    # Two transcripts of one company announced within this many IST days are the same call.
    dedup_window_days: int = Field(default=2, ge=0)

    # --- Extract stage ---
    # Below this many characters per page (on average), the PDF is treated as scanned and OCR'd.
    ocr_min_chars_per_page: int = Field(default=200, ge=0)
    # Resolution pages are rendered at for OCR; 300 dpi is Tesseract's sweet spot for print.
    ocr_dpi: int = Field(default=300, ge=72, le=600)

    # --- Paths / storage ---
    data_dir: Path = Path("data")
    watchlist_path: Path = Path("config/watchlist.yaml")
    # Empty means "derive from data_dir" (see _default_database_url), so a blank
    # DATABASE_URL= line in .env works.
    database_url: str = ""

    # --- Logging ---
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "console"

    # --- API server (`run`) ---
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, gt=0, lt=65536)
    # false: `run` serves the API and keeps the workers going, but doesn't poll the exchanges
    # (tests, UI work). `watch` / `run` otherwise poll every POLL_INTERVAL_SECONDS.
    watcher_enabled: bool = True
    # The WebSocket's "hello" message carries this many latest summaries.
    ws_recent_summaries: int = Field(default=10, ge=0, le=100)
    # Seconds between "ping" messages on an otherwise quiet WebSocket.
    ws_ping_seconds: float = Field(default=25.0, gt=0)
    # Browser origins allowed to call the API (the Vite dev server in development).
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    # The built React app (Phase 6). Served at / with SPA fallback when index.html exists.
    frontend_dist_dir: Path = Path("frontend/dist")

    @field_validator("log_level", mode="before")
    @classmethod
    def _uppercase_log_level(cls, value: object) -> object:
        """Accept LOG_LEVEL=debug as well as DEBUG."""
        return value.upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _default_database_url(self) -> Self:
        """Put the SQLite file inside data_dir unless a URL was given explicitly.

        WHY: keeps all runtime state (PDFs, cache, db) under one folder, which is what gets
        mounted as a volume in Docker and gitignored locally.
        """
        if not self.database_url:
            db_path = (self.data_dir / "concalliq.db").as_posix()
            self.database_url = f"sqlite+aiosqlite:///{db_path}"
        return self

    @property
    def raw_dir(self) -> Path:
        """Downloaded transcript PDFs, as data/raw/<exchange>/<company>/<announcement>.pdf."""
        return self.data_dir / "raw"

    @property
    def text_dir(self) -> Path:
        """Clean transcript text, as data/text/<company>/<quarter>.txt."""
        return self.data_dir / "text"

    @model_validator(mode="after")
    def _reserve_below_limit(self) -> Self:
        if self.gemini_budget_reserve >= self.gemini_daily_limit:
            raise ValueError("GEMINI_BUDGET_RESERVE must be below GEMINI_DAILY_LIMIT")
        return self

    def daily_limit(self, model: str) -> int:
        """Requests per quota day for `model` (GEMINI_DAILY_LIMITS, else GEMINI_DAILY_LIMIT)."""
        return self.gemini_daily_limits.get(model, self.gemini_daily_limit)

    @property
    def fallback_models(self) -> list[str]:
        """GEMINI_FALLBACK_MODELS as a list, without blanks or the primary model itself."""
        names = [name.strip() for name in self.gemini_fallback_models.split(",")]
        return [name for name in names if name and name != self.gemini_model]

    @property
    def summaries_dir(self) -> Path:
        """Summaries, as data/summaries/<company>/<quarter>.json and .md."""
        return self.data_dir / "summaries"

    @property
    def llm_cache_dir(self) -> Path:
        return self.cache_dir / "llm"

    @property
    def cache_dir(self) -> Path:
        """Scratch space for intermediate artefacts (e.g. LLM chunk results)."""
        return self.data_dir / "cache"

    def ensure_dirs(self) -> None:
        """Create the runtime folders. Called at startup, never at import time."""
        for directory in (
            self.data_dir,
            self.raw_dir,
            self.text_dir,
            self.summaries_dir,
            self.cache_dir,
            self.llm_cache_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """Process-wide settings, read once. Tests build their own `Settings(...)` instead."""
    return Settings()
