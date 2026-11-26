from pathlib import Path

import pytest
from pydantic import ValidationError

from concalliq.config import Settings, get_settings


def test_defaults_without_env_or_dotenv() -> None:
    settings = Settings(_env_file=None)

    assert settings.gemini_api_key is None
    assert settings.gemini_model == "gemini-3.8-flash"
    assert settings.fallback_models == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert settings.poll_interval_seconds == 120
    assert settings.data_dir == Path("data")
    assert settings.watchlist_path == Path("config/watchlist.yaml")
    assert settings.log_level == "INFO"
    assert settings.log_format == "console"
    assert settings.max_attempts == 3


def test_fallback_models_are_parsed_without_blanks_or_the_primary() -> None:
    settings = Settings(
        _env_file=None,
        gemini_model="gemini-3.8-flash",
        gemini_fallback_models=" gemini-3.7-flash, ,gemini-3.8-flash,gemini-3.5-flash-lite ",
    )
    assert settings.fallback_models == ["gemini-3.7-flash", "gemini-3.5-flash-lite"]
    assert Settings(_env_file=None, gemini_fallback_models="").fallback_models == []


def test_database_url_defaults_to_sqlite_file_inside_data_dir(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path)
    assert settings.database_url == f"sqlite+aiosqlite:///{tmp_path.as_posix()}/concalliq.db"


def test_blank_database_url_env_var_still_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "")
    assert Settings(_env_file=None).database_url == "sqlite+aiosqlite:///data/concalliq.db"


def test_explicit_database_url_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    assert Settings(_env_file=None).database_url == "sqlite+aiosqlite:///:memory:"


def test_environment_variables_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "secret-from-env")
    monkeypatch.setenv("POLL_INTERVAL_SECONDS", "120")
    monkeypatch.setenv("NSE_REQUESTS_PER_MINUTE", "5")
    monkeypatch.setenv("LOG_LEVEL", "debug")  # lower-case is accepted
    monkeypatch.setenv("LOG_FORMAT", "json")

    settings = Settings(_env_file=None)

    assert settings.gemini_api_key is not None
    assert settings.gemini_api_key.get_secret_value() == "secret-from-env"
    assert settings.poll_interval_seconds == 120
    assert settings.nse_requests_per_minute == 5
    assert settings.log_level == "DEBUG"
    assert settings.log_format == "json"


def test_values_are_read_from_dotenv_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_MODEL=gemini-test\nBSE_REQUESTS_PER_MINUTE=7\n")

    settings = Settings(_env_file=env_file)

    assert settings.gemini_model == "gemini-test"
    assert settings.bse_requests_per_minute == 7


def test_real_env_var_beats_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_MODEL=from-dotenv\n")
    monkeypatch.setenv("GEMINI_MODEL", "from-env")

    assert Settings(_env_file=env_file).gemini_model == "from-env"


def test_api_key_is_not_leaked_in_repr() -> None:
    settings = Settings(_env_file=None, gemini_api_key="super-secret")
    assert "super-secret" not in repr(settings)
    assert "super-secret" not in str(settings.model_dump())


@pytest.mark.parametrize(
    ("env_var", "value"),
    [
        ("POLL_INTERVAL_SECONDS", "1"),  # below the safety floor
        ("POLL_INTERVAL_SECONDS", "soon"),
        ("NSE_REQUESTS_PER_MINUTE", "0"),
        ("MAX_ATTEMPTS", "0"),
        ("LOG_LEVEL", "LOUD"),
        ("LOG_FORMAT", "xml"),
        ("API_PORT", "70000"),
    ],
)
def test_invalid_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch, env_var: str, value: str
) -> None:
    monkeypatch.setenv(env_var, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_ensure_dirs_creates_runtime_folders(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path / "fresh")

    settings.ensure_dirs()

    assert settings.raw_dir.is_dir()
    assert settings.text_dir.is_dir()
    assert settings.cache_dir.is_dir()
    assert settings.raw_dir.parent == settings.data_dir


def test_get_settings_is_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # so no real .env in the repo root is picked up
    get_settings.cache_clear()
    try:
        assert get_settings() is get_settings()
    finally:
        get_settings.cache_clear()


def test_settings_fixture_is_isolated(settings: Settings, data_dir: Path) -> None:
    assert settings.data_dir == data_dir
    assert settings.database_url.endswith(":memory:")


def test_budget_defaults_and_per_model_limits() -> None:
    settings = Settings(_env_file=None, gemini_daily_limits={"gemini-3.5-flash-lite": 500})
    assert (settings.gemini_daily_limit, settings.gemini_budget_reserve) == (20, 2)
    assert settings.daily_limit("gemini-3.8-flash") == 20
    assert settings.daily_limit("gemini-3.5-flash-lite") == 500
    assert settings.fallback_models == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]  # no 3.7


def test_the_reserve_must_leave_room_for_summaries() -> None:
    with pytest.raises(ValidationError, match="RESERVE must be below"):
        Settings(_env_file=None, gemini_daily_limit=2, gemini_budget_reserve=2)
