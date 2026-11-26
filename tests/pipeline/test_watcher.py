"""Watcher details: date slices for long windows, jittered waits, the heartbeat log."""

from datetime import date

import respx
from structlog.testing import capture_logs

from concalliq.config import Settings
from concalliq.models import Company, utcnow
from concalliq.pipeline.watcher import Watcher, date_slices
from concalliq.storage import Repository
from concalliq.summarize.llm import FakeLLMClient
from tests.pipeline.helpers import FakeExchanges, grounded_answer, make_pipeline
from tests.summarize.gemini_stub import Clock


def test_long_windows_are_split_into_slices() -> None:
    assert date_slices(date(2026, 1, 1), date(2026, 1, 3), 60) == [
        (date(2026, 1, 1), date(2026, 1, 3))
    ]
    slices = date_slices(date(2026, 7, 1), date(2026, 11, 26), 60)
    assert slices[0] == (date(2026, 7, 1), date(2026, 8, 29))
    assert slices[-1][1] == date(2026, 11, 26)
    assert all((end - start).days < 60 for start, end in slices)
    # Consecutive: each slice starts the day after the previous one ends.
    for previous, following in zip(slices, slices[1:], strict=False):
        assert (following[0] - previous[1]).days == 1


def test_waits_are_jittered_around_the_interval() -> None:
    watcher = Watcher(
        None, None, None, [], interval_seconds=120, jitter_fraction=0.1, uniform=lambda a, b: b
    )  # type: ignore[arg-type]
    assert watcher.next_wait() == 132.0
    watcher = Watcher(
        None, None, None, [], interval_seconds=120, jitter_fraction=0.1, uniform=lambda a, b: a
    )  # type: ignore[arg-type]
    assert watcher.next_wait() == 108.0


@respx.mock
async def test_every_poll_logs_a_heartbeat(
    settings: Settings, repo: Repository, company: Company
) -> None:
    exchanges = FakeExchanges(respx.mock)
    exchanges.bse_status = 500
    pipeline = make_pipeline(
        settings, repo, company, FakeLLMClient(grounded_answer), clock=Clock(utcnow())
    )
    with capture_logs() as logs:
        await pipeline.watcher.poll_once()
    [beat] = [entry for entry in logs if entry["event"] == "poll_cycle"]
    assert (beat["seen"], beat["new"], beat["errors"]) == (0, 0, 1)
    assert beat["window"] == "2026-10-27..2026-10-30"  # 3-day lookback, IST
