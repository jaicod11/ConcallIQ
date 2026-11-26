"""Application settings, loaded from environment variables and an optional `.env` file.

Precedence (highest first): constructor args > environment variables > `.env` > defaults.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LogFormat = Literal["console", "json"]


class Settings(BaseSettings):
    """All service settings; each field maps to an env var (GEMINI_API_KEY -> gemini_api_key)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Gemini ---
    # SecretStr so the key never shows up in logs, reprs or tracebacks by accident.
    # Optional at load time: only the summarize stage needs it, and it checks when it starts.
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.8-flash"
    gemini_requests_per_minute: int = Field(default=10, gt=0)

    # --- Polling / exchanges ---
    # Lower bound stops a typo like POLL_INTERVAL_SECONDS=1 from hammering the exchanges
    # (and getting our IP blocked).
    poll_interval_seconds: int = Field(default=60, ge=10)
    nse_requests_per_minute: int = Field(default=20, gt=0)
    bse_requests_per_minute: int = Field(default=30, gt=0)
    http_timeout_seconds: float = Field(default=30.0, gt=0)
    max_attempts: int = Field(default=3, ge=1)

    # --- Paths / storage ---
    data_dir: Path = Path("data")
    watchlist_path: Path = Path("config/watchlist.yaml")
    # Empty means "derive from data_dir" (see _default_database_url), so a blank
    # DATABASE_URL= line in .env works.
    database_url: str = ""

    # --- Logging ---
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "console"

    # --- API server ---
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, gt=0, lt=65536)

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
    def pdf_dir(self) -> Path:
        """Where downloaded transcript PDFs are stored."""
        return self.data_dir / "pdfs"

    @property
    def cache_dir(self) -> Path:
        """Scratch space for intermediate artefacts (e.g. LLM chunk results)."""
        return self.data_dir / "cache"

    def ensure_dirs(self) -> None:
        """Create the runtime folders. Called at startup, never at import time."""
        for directory in (self.data_dir, self.pdf_dir, self.cache_dir):
            directory.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """Process-wide settings, read once. Tests build their own `Settings(...)` instead."""
    return Settings()
