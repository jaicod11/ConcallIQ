"""Call date, fiscal quarter and fiscal year of a transcript, with where each came from.

Read from the *raw* first pages (before header removal): headers and title pages carry the
title ("Q2 FY27 Earnings Conference Call") and the call date. All dates are Indian calendar
dates; fiscal years follow India (FY2027 = 1 Apr 2026 - 31 Mar 2027).

Call date, in order:
  1. a date after "held on" / "conducted on" ("investors' call held on 27th October 2026");
  2. the first date on the first non-cover page (the title page), ignoring period-end dates
     ("quarter ended September 30, 2026");
  3. otherwise the exchange filing date.
  Text dates are only trusted if they fall within 120 days before the filing (+1 day).
Quarter, in order:
  1. stated in the text: "Q2 FY27", "Q2FY27", "Q2 / H1 FY27", "Q2-2027", "second quarter of
     FY 2027", or "quarter (and half year) ended September 30, 2026";
  2. otherwise the last fiscal quarter that ended before the call date (calls discuss a
     quarter 1-2 months after it ends), or before the filing date if no call date was found.
  A stated quarter that contradicts the call date (quarter not yet over, or ended more than
  ~5 months before the call) is rejected with a warning and the date-based rule is used.
"""

import re
from datetime import date, datetime, timedelta

from concalliq.models import CallDateSource, QuarterSource, TranscriptMetadata
from concalliq.timeutils import (
    fiscal_quarter,
    fiscal_quarter_end,
    fiscal_year,
    ist_date,
    last_completed_quarter,
)

# How far apart the call and the filing date can plausibly be.
_MAX_CALL_BEFORE_FILING = timedelta(days=120)
# A stated quarter must have ended before the call, and at most this long before it.
_MAX_QUARTER_END_BEFORE_CALL = timedelta(days=150)

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}  # fmt: skip
_MONTH = (
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DAY = r"(?P<day>\d{1,2})(?:st|nd|rd|th)?"
_YEAR = r"(?P<year>20\d{2})"
_DATE_PATTERNS = [
    re.compile(
        rf"\b{_DAY}(?:\s+of)?[\s\-/]+{_MONTH}\.?[\s,\-/]+{_YEAR}\b", re.I
    ),  # 27th October 2026
    # "October 17, 2026" and L&T's "October 27,2026" (no space after the comma)
    re.compile(rf"\b{_MONTH}\.?\s+{_DAY}(?:,\s*|\s+){_YEAR}\b", re.I),
]
_HELD_ON = re.compile(r"\b(?:held|conducted|hosted|scheduled)\s+on\s+(?:\w+day,?\s+)?", re.I)
_PERIOD_END_BEFORE = re.compile(r"(?:ended|ending|as on|as at|as of)\s*(?:on\s*)?$", re.I)
# Cover letters to the exchanges: their date is the filing date, not the call date. Sun Pharma's
# has no "Dear Sir" or "Sub:", so the regulatory boilerplate is matched too.
_COVER_LETTER = re.compile(
    r"dear\s+(?:sir|madam)|\bsub(?:ject)?\s*[:.]|pursuant\s+to\s+regulation|listing\s+obligations"
    r"|\bscrip\s+code\b|for\s+your\s+(?:information|kind\s+information)\s+and\s+record",
    re.I,
)

_ORDINALS = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
}
_FY = r"(?P<fy>20\d{2}|\d{2})(?:\s*[-–/]\s*(?P<fy_end>20\d{2}|\d{2}))?"
_QUARTER_PATTERNS = [
    re.compile(rf"\bQ(?P<q>[1-4])\s*(?:/\s*H[12]\s*)?['’\-]?\s*FY\s*['’]?\s*{_FY}\b", re.I),
    re.compile(r"\bQ(?P<q>[1-4])\s*-\s*(?P<fy>20\d{2})\b"),  # ICICI Bank style: "Q2-2027"
    re.compile(
        rf"\b(?P<ordinal>first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter\s+(?:of\s+)?"
        rf"(?:the\s+)?(?:fiscal(?:\s+year)?|financial\s+year|FY)\s*['’]?\s*{_FY}\b",
        re.I,
    ),
]
_QUARTER_ENDED = re.compile(r"\bquarter\b[\w\s,\-]{0,40}?\bend(?:ed|ing)\s+(?:on\s+)?", re.I)


def extract_metadata(
    head_pages: list[str],
    *,
    company_name: str | None,
    announced_at: datetime | None,
) -> tuple[TranscriptMetadata, list[str]]:
    """Metadata from the raw text of the first few pages. Returns (metadata, warnings)."""
    warnings: list[str] = []
    filing_date = ist_date(announced_at) if announced_at else None

    call_date = find_call_date(head_pages, filing_date)
    call_date_source = CallDateSource.TEXT if call_date else None
    if call_date is None and filing_date is not None:
        call_date, call_date_source = filing_date, CallDateSource.ANNOUNCEMENT_DATE
        warnings.append("call date not found in the text; using the filing date")

    fiscal = find_stated_quarter("\n".join(head_pages))
    quarter_source: QuarterSource | None = QuarterSource.TEXT if fiscal else None
    if fiscal and call_date and not quarter_fits_call(fiscal, call_date):
        warnings.append(
            f"text says Q{fiscal[1]} FY{fiscal[0] % 100:02d}, which doesn't fit a call on "
            f"{call_date:%d %b %Y}; inferring the quarter from the date instead"
        )
        fiscal, quarter_source = None, None
    if fiscal is None and call_date is not None:
        fiscal = last_completed_quarter(call_date)
        quarter_source = (
            QuarterSource.CALL_DATE
            if call_date_source is CallDateSource.TEXT
            else QuarterSource.ANNOUNCEMENT_DATE
        )

    metadata = TranscriptMetadata(
        company_name=company_name,
        call_date=call_date,
        call_date_source=call_date_source,
        fiscal_year=fiscal[0] if fiscal else None,
        fiscal_quarter=fiscal[1] if fiscal else None,
        quarter_source=quarter_source,
    )
    return metadata, warnings


def find_call_date(head_pages: list[str], filing_date: date | None) -> date | None:
    def plausible(day: date) -> bool:
        if filing_date is None:
            return True
        return filing_date - _MAX_CALL_BEFORE_FILING <= day <= filing_date + timedelta(days=1)

    # 1. "held on <date>" anywhere in the first pages (cover letters often say this).
    for page in head_pages:
        for match in _HELD_ON.finditer(page):
            found = _date_at(page, match.end())
            if found and plausible(found):
                return found
    # 2. The first date on the title page, i.e. the first page that isn't a cover letter.
    for page in head_pages:
        if _COVER_LETTER.search(page):
            continue
        for found, start in find_dates(page):
            if not _PERIOD_END_BEFORE.search(page[max(0, start - 20) : start]) and plausible(found):
                return found
        break  # only the title page; later pages are speech
    return None


def find_dates(text: str) -> list[tuple[date, int]]:
    """All parseable dates in `text`, as (date, start offset), in order of appearance."""
    found: list[tuple[date, int]] = []
    for pattern in _DATE_PATTERNS:
        for match in pattern.finditer(text):
            parsed = _to_date(match)
            if parsed:
                found.append((parsed, match.start()))
    return sorted(found, key=lambda item: item[1])


def _date_at(text: str, offset: int) -> date | None:
    for pattern in _DATE_PATTERNS:
        match = pattern.match(text, offset)
        if match:
            return _to_date(match)
    return None


def _to_date(match: re.Match[str]) -> date | None:
    month = _MONTHS[match["month"][:3].lower()]  # first three letters identify the month
    try:
        return date(int(match["year"]), month, int(match["day"]))
    except ValueError:  # "31 September"
        return None


def find_stated_quarter(text: str) -> tuple[int, int] | None:
    """(fiscal year, quarter) stated in the text; the earliest mention wins."""
    mentions: list[tuple[int, tuple[int, int]]] = []
    for pattern in _QUARTER_PATTERNS:
        for match in pattern.finditer(text):
            groups = match.groupdict()
            if groups.get("q"):
                quarter = int(groups["q"])
            else:
                quarter = _ORDINALS[groups["ordinal"].lower()]
            mentions.append((match.start(), (_full_year(match), quarter)))
    for match in _QUARTER_ENDED.finditer(text):
        period_end = _date_at(text, match.end())
        if period_end:
            mentions.append((match.start(), (fiscal_year(period_end), fiscal_quarter(period_end))))
    if not mentions:
        return None
    return min(mentions)[1]


def _full_year(match: re.Match[str]) -> int:
    """'27' -> 2027, '2027' -> 2027, '2026-27' -> 2027 (a range names the year it ends in)."""
    groups = match.groupdict()
    year = groups.get("fy_end") or groups["fy"]
    value = int(year)
    return value + 2000 if value < 100 else value


def quarter_fits_call(fiscal: tuple[int, int], call_date: date) -> bool:
    """A call discusses a quarter that has ended, and not one from long ago."""
    quarter_end = fiscal_quarter_end(*fiscal)
    return quarter_end < call_date <= quarter_end + _MAX_QUARTER_END_BEFORE_CALL
