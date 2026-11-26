from datetime import date, datetime

import pytest

from concalliq.extract.metadata import extract_metadata, find_call_date, find_stated_quarter
from concalliq.models import CallDateSource, QuarterSource
from concalliq.timeutils import IST

FILED = datetime(2026, 10, 23, 22, 50, tzinfo=IST)
COVER = "Dear Sir/Madam,\nSub: Transcript of Earnings Call\nOctober 23, 2026\n"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("HDFC Bank Limited Q2 FY27 Earnings Conference Call", (2027, 2)),
        ("performance in Q2FY27 was strong", (2027, 2)),
        ("Analyst Presentation - Q2 / H1 FY27", (2027, 2)),
        ("Net interest income grew in Q2-2027", (2027, 2)),  # ICICI Bank style
        ("Q3 FY'27 results", (2027, 3)),
        ("the second quarter of FY 2027 that ended", (2027, 2)),
        ("the fourth quarter of fiscal 2026", (2026, 4)),
        ("third quarter of financial year 2026-27", (2027, 3)),
        ("results for the quarter and half-year ended September 30, 2026", (2027, 2)),
        ("for the quarter ended on 31st December 2026", (2027, 3)),
        ("quarter ended March 31, 2027", (2027, 4)),
        ("no quarter mentioned here", None),
    ],
)
def test_find_stated_quarter(text: str, expected: tuple[int, int] | None) -> None:
    assert find_stated_quarter(text) == expected


def test_earliest_quarter_mention_wins() -> None:
    assert find_stated_quarter("Q2 FY27 call. Compared to Q1 FY27 and Q2 FY26 ...") == (2027, 2)


def test_call_date_from_title_page_not_cover_letter() -> None:
    title = "HDFC Bank Limited\nQ2 FY27 Earnings Conference Call\nOctober 17, 2026"
    assert find_call_date([COVER, title], date(2026, 10, 23)) == date(2026, 10, 17)


def test_call_date_from_held_on_phrase() -> None:
    cover = (
        "Subject: Transcript of investors' call\n"
        "The transcript of investors' call held on 27th October 2026 on the results"
    )
    assert find_call_date([cover], date(2026, 11, 2)) == date(2026, 10, 27)


def test_held_on_with_weekday_and_no_space_after_comma() -> None:
    letter = "we have uploaded the transcript of the Earnings Call held on Tuesday, October 27,2026"
    assert find_call_date([letter], date(2026, 11, 2)) == date(2026, 10, 27)


def test_period_end_dates_are_not_call_dates() -> None:
    title = "Results for the quarter ended September 30, 2026\nCall held at 6 pm"
    assert find_call_date([title], date(2026, 10, 23)) is None


def test_implausible_call_date_is_ignored() -> None:
    title = "Earnings Call\nOctober 17, 2024"  # two years before the filing: a typo or old date
    assert find_call_date([title], date(2026, 10, 23)) is None


def test_metadata_from_text_records_sources() -> None:
    title = "HDFC Bank Limited\nQ2 FY27 Earnings Conference Call\nOctober 17, 2026"
    meta, warnings = extract_metadata(
        [COVER, title], company_name="HDFC Bank Ltd", announced_at=FILED
    )

    assert (meta.call_date, meta.call_date_source) == (date(2026, 10, 17), CallDateSource.TEXT)
    assert (meta.quarter_label, meta.quarter_source) == ("Q2 FY27", QuarterSource.TEXT)
    assert meta.company_name == "HDFC Bank Ltd"
    assert warnings == []


def test_fiscal_year_boundary_call_on_25_january_is_q3() -> None:
    """No quarter in the text: a call on 25 Jan 2027 discusses Oct-Dec 2026 = Q3 FY27."""
    title = "Acme Industries Earnings Call\nJanuary 25, 2027"
    meta, _ = extract_metadata(
        [title], company_name=None, announced_at=datetime(2027, 1, 27, 18, 0, tzinfo=IST)
    )
    assert meta.call_date == date(2027, 1, 25)
    assert (meta.fiscal_year, meta.fiscal_quarter) == (2027, 3)
    assert meta.quarter_label == "Q3 FY27"
    assert meta.quarter_source is QuarterSource.CALL_DATE


def test_falls_back_to_filing_date_and_says_so() -> None:
    meta, warnings = extract_metadata(["nothing useful"], company_name=None, announced_at=FILED)
    assert (meta.call_date, meta.call_date_source) == (
        date(2026, 10, 23),
        CallDateSource.ANNOUNCEMENT_DATE,
    )
    assert (meta.quarter_label, meta.quarter_source) == ("Q2 FY27", QuarterSource.ANNOUNCEMENT_DATE)
    assert "filing date" in warnings[0]


def test_filing_just_after_midnight_ist_uses_the_indian_date() -> None:
    """00:30 IST on 1 Oct is 30 Sep in UTC; the fallback must use 1 Oct (-> Q2, not Q1)."""
    meta, _ = extract_metadata(
        ["nothing"], company_name=None, announced_at=datetime(2026, 10, 1, 0, 30, tzinfo=IST)
    )
    assert meta.call_date == date(2026, 10, 1)
    assert meta.quarter_label == "Q2 FY27"


def test_stated_quarter_that_contradicts_the_call_date_is_rejected() -> None:
    title = "Q4 FY27 Earnings Call\nOctober 17, 2026"  # Q4 FY27 ends March 2027: not over yet
    meta, warnings = extract_metadata([title], company_name=None, announced_at=FILED)
    assert meta.quarter_label == "Q2 FY27"
    assert meta.quarter_source is QuarterSource.CALL_DATE
    assert "doesn't fit" in warnings[0]


def test_no_dates_at_all() -> None:
    meta, _ = extract_metadata(["no dates"], company_name=None, announced_at=None)
    assert meta.call_date is None and meta.quarter_label is None
