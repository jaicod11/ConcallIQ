import logging
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
import structlog
from typer.testing import CliRunner

from concalliq import __version__
from concalliq.__main__ import app, upgrade_order
from concalliq.config import get_settings
from concalliq.models import SummaryUpgrade
from tests.factories import load_fixture

runner = CliRunner()


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "version" in result.output


def test_version_command_prints_version() -> None:
    result = runner.invoke(app, ["version"])

    assert result.exit_code == 0
    assert result.output.strip() == __version__


def test_python_dash_m_entry_point_works() -> None:
    """`python -m concalliq` is how the service will be started, so check that wiring for real."""
    result = subprocess.run(
        [sys.executable, "-m", "concalliq", "version"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == __version__


# ---------------------------------------------------------------------- backfill / watch

INFY_WATCHLIST = """
companies:
  - name: Infosys Ltd
    nse_symbol: INFY
    bse_scrip_code: "500209"
    isin: INE009A01021
    sector: IT Services
"""


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point the CLI's settings at a temp data dir / watchlist, with no rate-limit delays."""
    watchlist = tmp_path / "watchlist.yaml"
    watchlist.write_text(INFY_WATCHLIST)
    monkeypatch.chdir(tmp_path)  # so no real .env is read
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WATCHLIST_PATH", str(watchlist))
    monkeypatch.setenv("NSE_REQUESTS_PER_MINUTE", "600000")
    monkeypatch.setenv("BSE_REQUESTS_PER_MINUTE", "600000")
    get_settings.cache_clear()
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    yield tmp_path
    get_settings.cache_clear()
    root.handlers, root.level = saved_handlers, saved_level
    structlog.reset_defaults()


def mock_exchanges(transcript_pdf: bytes) -> respx.Route:
    """NSE and BSE answer with real saved responses; NSE's transcript link gives `pdf`."""
    nse_records = load_fixture("nse_announcements_INFY.json")
    respx.get(host="www.nseindia.in", path="/api/corporate-announcements").mock(
        return_value=httpx.Response(200, json=nse_records)
    )
    respx.get(host="api.bseindia.com").mock(
        return_value=httpx.Response(200, json=load_fixture("bse_announcements_500209.json"))
    )
    nse_pdf = next(r["attchmntFile"] for r in nse_records if "Transcript" in r["attchmntText"])
    return respx.get(nse_pdf).mock(return_value=httpx.Response(200, content=transcript_pdf))


@respx.mock
def test_backfill_runs_the_whole_pipeline_with_mocked_exchanges(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No GEMINI_API_KEY: downloads and extraction still happen, the summary waits."""
    # The fixtures are from Oct-Nov 2026; pin "today" so the window always covers them.
    monkeypatch.setattr("concalliq.__main__.ist_today", lambda: date(2026, 11, 26))
    pdf_route = mock_exchanges((TRANSCRIPTS / "infosys_q2fy27_trimmed.pdf").read_bytes())

    result = runner.invoke(app, ["backfill", "--days", "60", "--company", "infy"])

    assert result.exit_code == 0, result.output
    assert "Infosys Ltd (INFY / 500209)" in result.output
    assert "EXTRACTED   Earnings Call Transcript" in result.output
    assert "summary postponed, will retry" in result.output and "GEMINI_API_KEY" in result.output
    assert "duplicate, canonical #" in result.output  # BSE copy, caught by metadata
    assert pdf_route.call_count == 1  # ... so it was never downloaded
    assert (cli_env / "data" / "text" / "INFY" / "FY27-Q2.txt").exists()

    again = runner.invoke(app, ["backfill", "--days", "60", "--company", "INFY"])
    assert again.exit_code == 0
    assert "0 new" in again.output  # idempotent


@pytest.mark.parametrize(
    "args",
    [
        ["backfill", "--days", "5"],  # which companies?
        ["backfill", "--all", "--company", "INFY", "--days", "5"],
        ["backfill", "--all"],  # how far back?
        ["backfill", "--all", "--days", "5", "--quarters", "1"],
    ],
)
def test_backfill_needs_exactly_one_target_and_one_window(cli_env: Path, args: list[str]) -> None:
    assert runner.invoke(app, args).exit_code == 2


def test_backfill_rejects_unknown_company(cli_env: Path) -> None:
    result = runner.invoke(app, ["backfill", "--company", "NOPE", "--days", "5"])
    assert result.exit_code == 2
    assert "not in the watchlist" in result.output


def test_watch_is_listed_in_help() -> None:
    result = runner.invoke(app, ["--help"])
    assert "watch" in result.output and "backfill" in result.output
    assert "ingest" not in result.output  # replaced by watch / backfill


# ---------------------------------------------------------------------- extract (temporary command)

TRANSCRIPTS = Path(__file__).parent / "fixtures" / "transcripts"


def test_extract_command_on_a_pdf_path_prints_metadata_and_turns(cli_env: Path) -> None:
    result = runner.invoke(
        app, ["extract", str(TRANSCRIPTS / "hdfcbank_q2fy27_trimmed.pdf"), "--turns", "2"]
    )

    assert result.exit_code == 0, result.output
    assert "quarter:     Q2 FY27 (from text)" in result.output
    assert "call date:   2026-10-17 (from text)" in result.output
    assert "[moderator] Moderator: Ladies and gentlemen" in result.output


def test_extract_command_needs_a_target(cli_env: Path) -> None:
    result = runner.invoke(app, ["extract"])
    assert result.exit_code == 2


def test_extract_command_reports_missing_file(cli_env: Path) -> None:
    result = runner.invoke(app, ["extract", "nope.pdf"])
    assert result.exit_code == 1
    assert "error" in result.output


@respx.mock
def test_extract_command_by_filing_id_shows_and_redoes_the_extraction(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("concalliq.__main__.ist_today", lambda: date(2026, 11, 26))
    mock_exchanges((TRANSCRIPTS / "infosys_q2fy27_trimmed.pdf").read_bytes())
    listing = runner.invoke(app, ["backfill", "--days", "60", "--company", "INFY"]).output
    filing_id = next(
        line.split()[0].lstrip("#")
        for line in listing.splitlines()
        if line.strip().startswith("#") and "EXTRACTED" in line  # filing rows, not log lines
    )

    shown = runner.invoke(app, ["extract", filing_id, "--turns", "1"])
    assert shown.exit_code == 0, shown.output
    assert "showing the stored result" in shown.output
    assert "DATA_DIR/text/INFY/FY27-Q2.txt" in shown.output

    redone = runner.invoke(app, ["extract", filing_id, "--again"])
    assert redone.exit_code == 0 and "failure" not in redone.output
    assert runner.invoke(app, ["extract", "--pending"]).exit_code == 0  # nothing left: fine


# ------------------------------------------------------------------ summarize (temporary command)


def test_summarize_without_api_key_stops_with_a_clear_message(cli_env: Path) -> None:
    result = runner.invoke(app, ["summarize", "--pending"])
    assert result.exit_code == 2
    assert "GEMINI_API_KEY is not set" in result.output


def test_summarize_needs_a_target(cli_env: Path) -> None:
    assert runner.invoke(app, ["summarize"]).exit_code == 2


@respx.mock
def test_summarize_plan_shows_budget_and_models_without_an_api_key(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("concalliq.__main__.ist_today", lambda: date(2026, 11, 26))
    mock_exchanges((TRANSCRIPTS / "infosys_q2fy27_trimmed.pdf").read_bytes())
    runner.invoke(app, ["backfill", "--days", "60", "--company", "INFY"])  # leaves it EXTRACTED

    result = runner.invoke(app, ["summarize", "--pending", "--plan"])

    assert result.exit_code == 0, result.output
    [primary] = [
        line for line in result.output.splitlines() if "gemini-3.8-flash" in line and "used" in line
    ]
    assert "0/20 used (0 failed), 18 plannable" in primary
    assert "New summaries (1):" in result.output and "-> gemini-3.8-flash" in result.output
    assert "(no API call was made)" in result.output


def test_run_is_listed_in_help() -> None:
    result = runner.invoke(app, ["--help"])
    assert "run " in result.output and "one process" in result.output


def test_plan_takes_upgrades_earliest_due_first() -> None:
    """--plan simulates the queue as `watch` runs it, so a deferred upgrade comes last."""
    now = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
    queued = {
        73: SummaryUpgrade(filing_id=73, due_at=now + timedelta(hours=22), reason="deferred"),
        130: SummaryUpgrade(filing_id=130, due_at=now + timedelta(hours=1), reason="503"),
        14: SummaryUpgrade(filing_id=14, due_at=now + timedelta(hours=1), reason="503"),
    }
    assert upgrade_order([73, 130, 14, 5, 14], queued, now) == [5, 14, 130, 73]
