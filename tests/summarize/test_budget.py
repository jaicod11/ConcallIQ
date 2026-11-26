"""The free-tier request budget: counting per model and quota day, the cap, and planning."""

from datetime import UTC, datetime, timedelta

import pytest

from concalliq.storage import Repository
from concalliq.summarize.budget import CallBudget, choose_model, estimate_calls
from tests.summarize.gemini_stub import (
    LITE,
    PRIMARY,
    REQUEST,
    Clock,
    ModelsByName,
    gemini_client,
    overloaded,
    quota_error,
    response,
)

# 19:00 IST on 26 Nov 2026; the quota day ends at midnight US Pacific = 13:30 IST on 27 Nov.
NOW = datetime(2026, 11, 26, 13, 30, tzinfo=UTC)
RESET = datetime(2026, 11, 27, 8, 0, tzinfo=UTC)


def budget(repo: Repository, clock: Clock, **options: object) -> CallBudget:
    return CallBudget(repo, now=clock, **options)  # type: ignore[arg-type]


async def test_successful_and_failed_calls_both_count(repo: Repository) -> None:
    clock = Clock(NOW)
    calls = budget(repo, clock, daily_limit=20, reserve=2)
    await calls.record(PRIMARY, ok=True)
    await calls.record(PRIMARY, ok=False)
    await calls.record(LITE, ok=True)

    primary, lite = await calls.status([PRIMARY, LITE])
    assert (primary.used, primary.failed, primary.remaining, primary.plannable) == (2, 1, 18, 16)
    assert (lite.used, lite.remaining) == (1, 19)
    assert primary.resets_at == RESET


async def test_the_budget_resets_at_midnight_us_pacific(repo: Repository) -> None:
    clock = Clock(NOW)
    calls = budget(repo, clock, daily_limit=3)
    for _ in range(3):
        await calls.record(PRIMARY, ok=True)
    assert await calls.remaining(PRIMARY) == 0

    clock.now = RESET - timedelta(seconds=1)  # 13:29:59 IST: still the same quota day
    assert await calls.remaining(PRIMARY) == 0
    clock.now = RESET  # 13:30 IST
    assert await calls.remaining(PRIMARY) == 3


async def test_gemini_saying_the_quota_is_spent_beats_our_count(repo: Repository) -> None:
    calls = budget(repo, Clock(NOW), daily_limit=20)
    await calls.mark_exhausted(PRIMARY)  # e.g. requests made from another machine on the key
    [status] = await calls.status([PRIMARY])
    assert (status.used, status.remaining, status.plannable) == (20, 0, 0)


async def test_per_model_limits(repo: Repository) -> None:
    calls = budget(repo, Clock(NOW), daily_limit=20, limits={LITE: 500})
    assert (calls.limit(PRIMARY), calls.limit(LITE)) == (20, 500)


@pytest.mark.parametrize(
    ("estimate", "plannable", "chosen"),
    [
        (3, {PRIMARY: 18, LITE: 18}, PRIMARY),
        (3, {PRIMARY: 2, LITE: 18}, LITE),  # the primary can't fit the whole summary
        (3, {PRIMARY: 2, LITE: 2}, None),  # nobody can: wait for the reset
        (3, {PRIMARY: 3}, PRIMARY),
    ],
)
def test_choose_model_takes_the_first_with_room(
    estimate: int, plannable: dict[str, int], chosen: str | None
) -> None:
    assert choose_model(estimate, [PRIMARY, LITE], plannable) == chosen


def test_a_summary_needs_one_call_per_chunk_plus_the_reduce() -> None:
    assert (estimate_calls(1), estimate_calls(4)) == (2, 5)


# ---------------------------------------------------------------------- with the Gemini client


async def test_every_request_is_counted_including_failed_retries(repo: Repository) -> None:
    clock = Clock(NOW)
    calls = budget(repo, clock)
    sdk = ModelsByName({PRIMARY: overloaded(), LITE: lambda config: response()})
    llm = gemini_client(sdk, fallbacks=[LITE], max_attempts=3, clock=clock, budget=calls)

    await llm.generate(REQUEST)

    primary, lite = await calls.status([PRIMARY, LITE])
    assert (primary.used, primary.failed) == (3, 3)  # three 503s, all counted
    assert (lite.used, lite.failed) == (1, 0)


async def test_a_model_at_its_cap_is_skipped_without_a_request(repo: Repository) -> None:
    clock = Clock(NOW)
    calls = budget(repo, clock, daily_limit=2, reserve=0)
    for _ in range(2):
        await calls.record(PRIMARY, ok=True)
    sdk = ModelsByName({PRIMARY: lambda config: response(), LITE: lambda config: response()})
    llm = gemini_client(sdk, fallbacks=[LITE], clock=clock, budget=calls)

    result = await llm.generate(REQUEST)

    assert sdk.models_called() == [LITE]
    assert result.model == LITE
    assert "daily budget of 2 requests used up until 13:30 IST on 27 Nov 2026" in (
        result.fallback_reason
    )


async def test_a_spent_quota_is_remembered_in_the_database(repo: Repository) -> None:
    """After a restart (a new client), the spent model is not asked again until the reset."""
    clock = Clock(NOW)
    sdk = ModelsByName({PRIMARY: quota_error("65256s"), LITE: lambda config: response()})
    first = gemini_client(sdk, fallbacks=[LITE], clock=clock, budget=budget(repo, clock))
    await first.generate(REQUEST)

    restarted = gemini_client(sdk, fallbacks=[LITE], clock=clock, budget=budget(repo, clock))
    await restarted.generate(REQUEST)

    assert sdk.models_called() == [PRIMARY, LITE, LITE]  # the restarted one skipped PRIMARY
