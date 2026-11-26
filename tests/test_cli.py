import logging
import subprocess
import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx
import structlog
from typer.testing import CliRunner

from concalliq import __version__
from concalliq.__main__ import app
from concalliq.config import get_settings
from tests.factories import load_fixture, pdf_bytes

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


# ---------------------------------------------------------------------- ingest (temporary command)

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


@respx.mock
def test_ingest_command_end_to_end_with_mocked_exchanges(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fixtures are from Oct-Nov 2026; pin "today" so the 60-day window always covers them.
    monkeypatch.setattr("concalliq.__main__.ist_today", lambda: date(2026, 11, 26))
    nse_records = load_fixture("nse_announcements_INFY.json")
    bse_page = load_fixture("bse_announcements_500209.json")
    respx.get(host="www.nseindia.in", path="/api/corporate-announcements").mock(
        return_value=httpx.Response(200, json=nse_records)
    )
    respx.get(host="api.bseindia.com").mock(return_value=httpx.Response(200, json=bse_page))
    nse_pdf = next(r["attchmntFile"] for r in nse_records if "Transcript" in r["attchmntText"])
    pdf_route = respx.get(nse_pdf).mock(return_value=httpx.Response(200, content=pdf_bytes("infy")))

    result = runner.invoke(app, ["ingest", "--days", "60", "--company", "infy"])

    assert result.exit_code == 0, result.output
    assert "Infosys Ltd (INFY / 500209)" in result.output
    assert "DOWNLOADED  Earnings Call Transcript" in result.output
    assert "DUPLICATE" in result.output and "duplicate, canonical #" in result.output
    assert "duplicates: 1" in result.output
    assert pdf_route.call_count == 1  # BSE copy caught by metadata, never downloaded
    assert list((cli_env / "data" / "raw" / "NSE" / "INFY").glob("*.pdf"))

    again = runner.invoke(app, ["ingest", "--days", "60", "--company", "INFY"])
    assert again.exit_code == 0
    assert "new: 0" in again.output  # idempotent


def test_ingest_rejects_unknown_company(cli_env: Path) -> None:
    result = runner.invoke(app, ["ingest", "--company", "NOPE"])
    assert result.exit_code == 2
    assert "not in the watchlist" in result.output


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
def test_extract_command_by_filing_id_updates_the_database(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ingest (mocked exchanges, real transcript bytes) then `extract <id>` and `--pending`."""
    monkeypatch.setattr("concalliq.__main__.ist_today", lambda: date(2026, 11, 26))
    nse_records = load_fixture("nse_announcements_INFY.json")
    respx.get(host="www.nseindia.in", path="/api/corporate-announcements").mock(
        return_value=httpx.Response(200, json=nse_records)
    )
    respx.get(host="api.bseindia.com").mock(
        return_value=httpx.Response(200, json={"Table": [], "Table1": [{"ROWCNT": 0}]})
    )
    nse_pdf = next(r["attchmntFile"] for r in nse_records if "Transcript" in r["attchmntText"])
    respx.get(nse_pdf).mock(
        return_value=httpx.Response(
            200, content=(TRANSCRIPTS / "infosys_q2fy27_trimmed.pdf").read_bytes()
        )
    )
    assert runner.invoke(app, ["ingest", "--days", "60", "--company", "INFY"]).exit_code == 0

    listing = runner.invoke(app, ["ingest", "--days", "60", "--company", "INFY"]).output
    filing_id = next(
        line.split()[0].lstrip("#") for line in listing.splitlines() if "DOWNLOADED" in line
    )
    result = runner.invoke(app, ["extract", filing_id, "--turns", "1"])

    assert result.exit_code == 0, result.output
    assert "status:      EXTRACTED" in result.output
    assert "DATA_DIR/text/INFY/FY27-Q2.txt" in result.output
    assert (cli_env / "data" / "text" / "INFY" / "FY27-Q2.txt").exists()

    again = runner.invoke(app, ["extract", filing_id])  # already done: shows stored result
    assert "showing the stored result" in again.output
    assert runner.invoke(app, ["extract", "--pending"]).exit_code == 0  # nothing left: fine


# ------------------------------------------------------------------ summarize (temporary command)


def test_summarize_without_api_key_stops_with_a_clear_message(cli_env: Path) -> None:
    result = runner.invoke(app, ["summarize", "--pending"])
    assert result.exit_code == 2
    assert "GEMINI_API_KEY is not set" in result.output


def test_summarize_needs_a_target(cli_env: Path) -> None:
    assert runner.invoke(app, ["summarize"]).exit_code == 2
