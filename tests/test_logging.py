import json
import logging
from collections.abc import Iterator

import pytest
import structlog

from concalliq.logging import configure_logging, get_logger


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """configure_logging changes global state; put the root logger back after each test."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    yield
    root.handlers, root.level = saved_handlers, saved_level
    structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()


def json_lines(captured: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in captured.splitlines() if line.strip()]


def test_json_format_emits_one_object_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")

    get_logger("concalliq.test").info("filing_discovered", filing_id=7, exchange="NSE")

    [event] = json_lines(capsys.readouterr().err)
    assert event["event"] == "filing_discovered"
    assert event["filing_id"] == 7
    assert event["level"] == "info"
    assert event["logger"] == "concalliq.test"
    assert "timestamp" in event


def test_bound_context_is_included(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")
    structlog.contextvars.bind_contextvars(filing_id=3)

    get_logger("t").info("stage_started")

    [event] = json_lines(capsys.readouterr().err)
    assert event["filing_id"] == 3


def test_stdlib_loggers_use_the_same_format(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")

    logging.getLogger("uvicorn.error").warning("plain stdlib message")

    [event] = json_lines(capsys.readouterr().err)
    assert event["event"] == "plain stdlib message"
    assert event["level"] == "warning"


def test_level_filters_lower_events(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("WARNING", "json")
    log = get_logger("t")

    log.info("hidden")
    log.warning("shown")

    assert [e["event"] for e in json_lines(capsys.readouterr().err)] == ["shown"]


def test_noisy_libraries_are_quietened(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG", "json")

    logging.getLogger("httpx").info("HTTP Request: GET https://example.invalid 200")

    assert capsys.readouterr().err == ""


def test_exceptions_are_rendered_in_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")

    try:
        raise RuntimeError("pdf exploded")
    except RuntimeError:
        get_logger("t").exception("extract_failed")

    [event] = json_lines(capsys.readouterr().err)
    assert "RuntimeError: pdf exploded" in str(event["exception"])


def test_reconfiguring_does_not_duplicate_output(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")
    configure_logging("INFO", "json")

    get_logger("t").info("once")

    assert len(json_lines(capsys.readouterr().err)) == 1


def test_console_format_is_human_readable(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "console")

    get_logger("t").info("poll_finished", new_filings=2)

    err = capsys.readouterr().err
    assert "poll_finished" in err
    assert "new_filings=2" in err
