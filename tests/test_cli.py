import subprocess
import sys

from typer.testing import CliRunner

from concalliq import __version__
from concalliq.__main__ import app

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
