from datetime import UTC, date, datetime

import pytest

from concalliq.timeutils import (
    IST,
    as_ist,
    fiscal_quarter,
    fiscal_quarter_end,
    fiscal_year,
    format_ist,
    ist_date,
    ist_days_apart,
    last_completed_quarter,
    next_quota_reset,
    quota_day,
    results_season_start,
    to_ist,
)

# 00:30 IST on 1 Oct 2026 is 19:00 UTC on 30 Sep 2026.
JUST_AFTER_MIDNIGHT_IST = datetime(2026, 10, 1, 0, 30, tzinfo=IST)


def test_just_after_midnight_ist_is_the_next_day_even_though_utc_says_otherwise() -> None:
    as_utc = JUST_AFTER_MIDNIGHT_IST.astimezone(UTC)
    assert as_utc.date() == date(2026, 9, 30)  # the trap

    assert ist_date(as_utc) == date(2026, 10, 1)  # business logic sees 1 October
    assert fiscal_quarter(ist_date(as_utc)) == 3  # Q3 (Oct-Dec), not Q2
    assert fiscal_year(ist_date(as_utc)) == 2027


def test_days_apart_uses_ist_calendar() -> None:
    late_30_sep_ist = datetime(2026, 9, 30, 23, 0, tzinfo=IST)
    # 1.5 hours apart, but on different Indian dates.
    assert ist_days_apart(late_30_sep_ist, JUST_AFTER_MIDNIGHT_IST) == 1
    # Same instant expressed in UTC gives the same answer.
    assert ist_days_apart(late_30_sep_ist.astimezone(UTC), JUST_AFTER_MIDNIGHT_IST) == 1
    assert ist_days_apart(JUST_AFTER_MIDNIGHT_IST, datetime(2026, 10, 1, 23, 59, tzinfo=IST)) == 0


@pytest.mark.parametrize(
    ("day", "fy", "quarter"),
    [
        (date(2026, 4, 1), 2027, 1),
        (date(2026, 6, 30), 2027, 1),
        (date(2026, 7, 1), 2027, 2),
        (date(2026, 9, 30), 2027, 2),
        (date(2026, 10, 1), 2027, 3),
        (date(2026, 12, 31), 2027, 3),
        (date(2027, 1, 1), 2027, 4),
        (date(2027, 3, 31), 2027, 4),
    ],
)
def test_indian_fiscal_calendar(day: date, fy: int, quarter: int) -> None:
    assert fiscal_year(day) == fy
    assert fiscal_quarter(day) == quarter


def test_as_ist_attaches_india_time_to_exchange_wall_clock() -> None:
    moment = as_ist(datetime(2026, 10, 28, 17, 38, 42))
    assert moment.astimezone(UTC) == datetime(2026, 10, 28, 12, 8, 42, tzinfo=UTC)


def test_naive_and_aware_inputs_are_checked() -> None:
    with pytest.raises(ValueError, match="naive"):
        to_ist(datetime(2026, 1, 1))
    with pytest.raises(ValueError, match="naive"):
        as_ist(datetime(2026, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize(
    ("fy", "quarter", "end"),
    [
        (2027, 1, date(2026, 6, 30)),
        (2027, 2, date(2026, 9, 30)),
        (2027, 3, date(2026, 12, 31)),
        (2027, 4, date(2027, 3, 31)),
    ],
)
def test_fiscal_quarter_end(fy: int, quarter: int, end: date) -> None:
    assert fiscal_quarter_end(fy, quarter) == end


def test_fiscal_quarter_end_rejects_bad_quarter() -> None:
    with pytest.raises(ValueError):
        fiscal_quarter_end(2027, 5)


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (date(2027, 1, 25), (2027, 3)),  # fiscal-year boundary: Jan call -> Oct-Dec quarter
        (date(2026, 10, 16), (2027, 2)),
        (date(2026, 7, 20), (2027, 1)),
        (date(2026, 4, 18), (2026, 4)),  # April call -> Q4 of the fiscal year just ended
        (date(2026, 10, 1), (2027, 2)),
    ],
)
def test_last_completed_quarter(call: date, expected: tuple[int, int]) -> None:
    assert last_completed_quarter(call) == expected


@pytest.mark.parametrize(
    ("day", "quarters", "start"),
    [
        (date(2026, 11, 26), 1, date(2026, 10, 1)),  # Q2 FY27 results season
        (date(2026, 11, 26), 4, date(2026, 1, 1)),  # Q3 FY26 .. Q2 FY27 calls
        (date(2026, 2, 10), 2, date(2025, 10, 1)),  # across a calendar year
        (date(2026, 10, 1), 1, date(2026, 10, 1)),
    ],
)
def test_results_season_start(day: date, quarters: int, start: date) -> None:
    assert results_season_start(day, quarters) == start


def test_quota_day_follows_us_pacific_midnight() -> None:
    # 13:29 IST on 27 Nov is 23:59 PST on 26 Nov: still the 26 Nov quota day.
    assert quota_day(datetime(2026, 11, 27, 7, 59, tzinfo=UTC)) == date(2026, 11, 26)
    assert quota_day(datetime(2026, 11, 27, 8, 0, tzinfo=UTC)) == date(2026, 11, 27)


def test_next_quota_reset_is_1330_ist_in_winter_and_1230_ist_in_summer() -> None:
    winter = next_quota_reset(datetime(2026, 11, 27, 5, 0, tzinfo=UTC))
    assert format_ist(winter) == "13:30 IST on 27 Nov 2026"
    summer = next_quota_reset(datetime(2026, 7, 1, 5, 0, tzinfo=UTC))
    assert format_ist(summer) == "12:30 IST on 01 Jul 2026"
    assert next_quota_reset(winter) == datetime(2026, 11, 28, 8, 0, tzinfo=UTC)  # a day later
