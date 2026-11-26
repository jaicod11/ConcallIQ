"""India-time helpers for business logic.

Rule: timestamps are *stored* in UTC, but anything date-based (call date, fiscal quarter/year,
the "within N days" dedup window) is computed on the Asia/Kolkata calendar. Example: a filing at
00:30 IST on 1 October is still 30 September in UTC. Using the UTC date would put it in the wrong
quarter and could make two same-day filings look a day apart.
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def to_ist(moment: datetime) -> datetime:
    """Convert a timezone-aware datetime to IST. Naive datetimes are rejected (ambiguous)."""
    if moment.tzinfo is None:
        raise ValueError("naive datetime; pass a timezone-aware value")
    return moment.astimezone(IST)


def ist_date(moment: datetime) -> date:
    """The calendar date in India at that instant."""
    return to_ist(moment).date()


def ist_today() -> date:
    return datetime.now(IST).date()


def ist_days_apart(first: datetime, second: datetime) -> int:
    """Number of IST calendar days between two instants (0 = same Indian date)."""
    return abs((ist_date(first) - ist_date(second)).days)


def as_ist(naive: datetime) -> datetime:
    """Attach IST to a naive wall-clock time read from an exchange (they publish IST, no offset)."""
    if naive.tzinfo is not None:
        raise ValueError("expected a naive datetime")
    return naive.replace(tzinfo=IST)


def fiscal_year(day: date) -> int:
    """Indian fiscal year, named by the year it ends in: 1 Apr 2026 - 31 Mar 2027 is FY2027."""
    return day.year + 1 if day.month >= 4 else day.year


def fiscal_quarter(day: date) -> int:
    """Quarter within the Indian fiscal year: Apr-Jun=1, Jul-Sep=2, Oct-Dec=3, Jan-Mar=4."""
    return (day.month - 4) % 12 // 3 + 1


def fiscal_quarter_end(fiscal_year_: int, quarter: int) -> date:
    """Last day of a fiscal quarter: Q2 FY2027 ends 30 Sep 2026, Q4 FY2027 ends 31 Mar 2027."""
    if quarter not in (1, 2, 3, 4):
        raise ValueError(f"quarter must be 1-4, got {quarter}")
    month, day = {1: (6, 30), 2: (9, 30), 3: (12, 31), 4: (3, 31)}[quarter]
    calendar_year = fiscal_year_ if quarter == 4 else fiscal_year_ - 1
    return date(calendar_year, month, day)


def last_completed_quarter(day: date) -> tuple[int, int]:
    """(fiscal year, quarter) of the most recent fiscal quarter that ended before `day`.

    Earnings calls discuss a quarter 1-2 months after it ends, so a call on 25 Jan 2027 is
    about Q3 FY2027 (Oct-Dec 2026). Indian fiscal quarters line up with calendar quarters,
    so this is the calendar quarter before the one `day` is in.
    """
    first_month_of_quarter = (day.month - 1) // 3 * 3 + 1
    previous_quarter_end = date(day.year, first_month_of_quarter, 1) - timedelta(days=1)
    return fiscal_year(previous_quarter_end), fiscal_quarter(previous_quarter_end)
