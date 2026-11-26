"""India-time helpers for business logic.

Rule: timestamps are *stored* in UTC, but anything date-based (call date, fiscal quarter/year,
the "within N days" dedup window) is computed on the Asia/Kolkata calendar. Example: a filing at
00:30 IST on 1 October is still 30 September in UTC. Using the UTC date would put it in the wrong
quarter and could make two same-day filings look a day apart.
"""

from datetime import date, datetime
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
