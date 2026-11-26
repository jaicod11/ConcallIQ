"""Classifier table tests. Most subjects are copied verbatim from live NSE/BSE data (Oct-Nov 2026);
the "invented" ones cover tricky wording we haven't seen yet but should handle."""

import pytest

from concalliq.ingest import bse, nse
from concalliq.ingest.classifier import classify
from concalliq.models import Classification, Exchange
from tests.factories import load_fixture, make_company, make_raw_announcement

T = Classification.TRANSCRIPT
A = Classification.AUDIO_ONLY
N = Classification.NOT_RELEVANT

CASES = [
    # --- NSE (subject as extracted from attchmntText) ---
    ("Earnings Call Transcript", None, None, T),  # Infosys, category "Updates"
    ("Transcript", None, None, T),  # HDFC Bank / TCS / Maruti / Sun Pharma / L&T
    (
        "transcript of the call with media and of earnings call with analysts and investors on "
        "the financial results for the quarter and six months ended September 30, 2026",
        None,
        None,
        T,
    ),  # ICICI Bank
    ("Link of Recording", None, None, A),
    (
        "link of audio recording of the call with media and of earnings call with analysts and "
        "investors on the financial results",
        None,
        None,
        A,
    ),
    ("Audio Recording of the investors' call held on 27th October 2026", None, None, A),  # Maruti
    ("Schedule of meet", None, None, N),
    ("Presentation", None, None, N),
    ("Investor Presentation", None, None, N),
    (
        "Earnings call on financial results for the quarter and six months ended "
        "September 30, 2026",
        None,
        None,
        N,
    ),  # ICICI: an intimation that never says "intimation"
    ("Analyst Presentation.- Q2 / H1 FY27", None, None, N),  # L&T
    ("Investor Conference", None, None, N),  # Infosys
    ("Copy of Newspaper Publication", None, None, N),
    # --- BSE (NEWSSUB, HEADLINE-as-description, SUBCATNAME) ---
    (
        "Announcement under Regulation 30 (LODR)-Earnings Call Transcript",
        None,
        "Earnings Call Transcript",
        T,
    ),
    (
        "Announcement under Regulation 30 (LODR)-Analyst / Investor Meet - Outcome",
        "Transcript of Earnings Call in relation to the unaudited standalone and consolidated "
        "financial results of the HDFC Bank Limited for the quarter and half-year ended "
        "September 30, 2026",
        "Analyst / Investor Meet",
        T,
    ),  # HDFC Bank: same generic subject as the recording below, the headline decides
    (
        "Announcement under Regulation 30 (LODR)-Analyst / Investor Meet - Outcome",
        "Audio Recording of Earnings Call in relation to the unaudited standalone and "
        "consolidated financial results of the HDFC Bank Limited",
        "Analyst / Investor Meet",
        A,
    ),
    (
        "Transcripts Of The Call With Media And Of Earnings Call With Analysts And Investors",
        None,
        "General",
        T,
    ),  # ICICI Bank files it under "General"
    (
        "Audio Recording Of Earnings Conference Call For The Quarter And Six-Month Period Ended "
        "September 30, 2026",
        None,
        "General",
        A,
    ),  # TCS
    ("Audio Recording", None, "General", A),  # Maruti: no other context at all
    ("Q2FY27 -Investor Call Audio Recording", None, "General", A),  # Sun Pharma
    (
        "Announcement under Regulation 30 (LODR)-Analyst / Investor Meet - Intimation",
        None,
        "Analyst / Investor Meet",
        N,
    ),
    (
        "Board Meeting Outcome for Financial Results For The Quarter And Six-Month Period Ended "
        "September 30, 2026",
        None,
        "Outcome of Board Meeting",
        N,
    ),
    (
        "Call With Media On Financial Results For The Quarter And Six Months Ended "
        "September 30, 2026",
        None,
        "General",
        N,
    ),
    ("Unaudited Financial Results - Media Statement And Presentation", None, "General", N),
    ("Shareholder Meeting / Postal Ballot-Outcome of Postal_Ballot", None, "Postal Ballot", N),
    # --- invented tricky cases ---
    ("Intimation of Earnings Call", None, None, N),
    ("Transcript of Earnings Call", None, None, T),
    (
        "Intimation - Transcript of the Earnings Conference Call held on October 20, 2026",
        None,
        None,
        T,
    ),
    (
        "Intimation of earnings call on 20 October; the transcript will be made available on the "
        "website",
        None,
        None,
        N,
    ),
    ("Audio recording and transcript of the Q2 FY27 earnings call", None, None, T),
    ("Transcript of the 41st Annual General Meeting", None, None, N),
    ("Concall transcript - Q2 FY27", None, None, T),
    ("Press Release - Q2 FY27 results", None, None, N),
    ("Outcome of Board Meeting", None, None, N),
    ("Webcast link of the analyst call", None, None, A),
]


@pytest.mark.parametrize(("subject", "description", "subcategory", "expected"), CASES)
def test_classification_table(
    subject: str, description: str | None, subcategory: str | None, expected: Classification
) -> None:
    announcement = make_raw_announcement(
        company_id=1, subject=subject, description=description, subcategory=subcategory
    )
    result = classify(announcement)
    assert result.label is expected, result.reason
    assert result.reason  # always explains itself


def test_table_has_enough_realistic_cases() -> None:
    assert len(CASES) >= 15


def test_reasons_name_the_evidence() -> None:
    transcript = classify(make_raw_announcement(1, subject="Transcript of Earnings Call"))
    assert "'transcript'" in transcript.reason
    assert "transcript of earnings call" in transcript.reason
    subcat = classify(make_raw_announcement(1, subject="x", subcategory="Earnings Call Transcript"))
    assert "BSE subcategory" in subcat.reason
    intimation = classify(make_raw_announcement(1, subject="Intimation of Earnings Call"))
    assert "upcoming" in intimation.reason


def test_category_is_ignored() -> None:
    """NSE's category alone must not make something a transcript (it covers schedules too)."""
    result = classify(
        make_raw_announcement(
            1,
            subject="Schedule of meet",
            category="Analysts/Institutional Investor Meet/Con. Call Updates",
        )
    )
    assert result.label is N


def test_real_fixture_files_classify_as_expected() -> None:
    """End-to-end over the saved live responses: parser output straight into the classifier."""
    infy = make_company(id=1)
    hdfc = make_company(id=2, nse_symbol="HDFCBANK", bse_scrip_code="500180", isin="INE040A01018")
    icici = make_company(id=3, nse_symbol="ICICIBANK", bse_scrip_code="532174", isin="INE090A01013")
    tcs = make_company(id=4, nse_symbol="TCS", bse_scrip_code="532540", isin="INE467B01029")

    announcements = [
        *nse.parse_announcements(load_fixture("nse_announcements_INFY.json"), infy),
        *nse.parse_announcements(load_fixture("nse_announcements_HDFCBANK.json"), hdfc),
        *nse.parse_announcements(load_fixture("nse_announcements_ICICIBANK.json"), icici),
        *bse.parse_page(load_fixture("bse_announcements_500209.json"), infy).announcements,
        *bse.parse_page(load_fixture("bse_announcements_500180.json"), hdfc).announcements,
        *bse.parse_page(load_fixture("bse_announcements_532540.json"), tcs).announcements,
    ]
    counts: dict[tuple[Exchange, Classification], int] = {}
    for announcement in announcements:
        key = (announcement.exchange, classify(announcement).label)
        counts[key] = counts.get(key, 0) + 1

    # NSE: one transcript each for INFY/HDFC/ICICI; recordings for HDFC/ICICI.
    # BSE: transcripts for INFY/HDFC/TCS; recordings for HDFC/TCS.
    assert counts[(Exchange.NSE, T)] == 3
    assert counts[(Exchange.NSE, A)] == 2
    assert counts[(Exchange.BSE, T)] == 3
    assert counts[(Exchange.BSE, A)] == 2
