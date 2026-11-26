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
    respx.get(host="www.nseindia.com", path="/api/corporate-announcements").mock(
        return_value=httpx.Response(200, json=nse_records)
    )
    respx.get(host="api.bseindia.com").mock(return_value=httpx.Response(200, json=bse_page))
    nse_pdf = next(r["attchmntFile"] for r in nse_records if "Transcript" in r["attchmntText"])
    pdf_route = respx.get(nse_pdf).mock(return_value=httpx.Response(200, content=pdf_bytes("infy")))

    result = runner.invoke(app, ["ingest", "--days", "60", "--company", "infy"])

    assert result.exit_code == 0, result.output
    assert "Infosys Ltd (INFY / 500209)" in result.output
    assert "DOWNLOADED  Earnings Call Transcript" in result.output
    assert "DUPLICATE" in result.output and "duplicate of #" in result.output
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
