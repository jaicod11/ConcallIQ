from decimal import Decimal

import pytest

from concalliq.models import Evidence, KeyMetric, SummaryPoint, TldrLine
from concalliq.summarize.verify import numbers_in, verify_summary
from tests.factories import make_summary
from tests.summarize.sample_call import call_transcript

TRANSCRIPT = call_transcript(1)


def run(**sections: list) -> tuple:  # noqa: ANN003 - the summary's sections
    base = {
        name: []
        for name in (
            "management_commentary",
            "guidance",
            "segment_performance",
            "key_metrics",
            "notable_qa",
            "risks",
            "tldr",
        )
    }
    base.update(sections)
    return verify_summary(
        make_summary(**base), transcript_text=TRANSCRIPT.text, turns=TRANSCRIPT.turns
    )


def point(text: str, quote: str, speaker: str = "Ravi Kumar", item_id: str = "mc1") -> SummaryPoint:
    return SummaryPoint(id=item_id, text=text, evidence=[Evidence(quote=quote, speaker=speaker)])


def metric(value: str, quote: str, item_id: str = "km1") -> KeyMetric:
    return KeyMetric(
        id=item_id,
        metric="Revenue",
        value=value,
        evidence=[Evidence(quote=quote, speaker="Ravi Kumar")],
    )


def test_exact_quote_is_kept() -> None:
    summary, stats = run(
        management_commentary=[
            point("Demand strong.", "We expect demand to stay strong in the second half")
        ]
    )
    assert len(summary.management_commentary) == 1
    assert (stats.kept, stats.dropped, stats.flagged) == (1, 0, 0)


def test_invented_quote_is_dropped() -> None:
    summary, stats = run(
        management_commentary=[
            point("Record order book.", "Our order book reached an all-time record this quarter")
        ]
    )
    assert summary.management_commentary == []
    assert stats.dropped == 1
    assert "quote not found" in stats.dropped_items[0].reason


def test_quote_normalisation_smart_quotes_case_and_spacing() -> None:
    quote = "WE EXPECT   demand to stay strong in the second half"
    summary, stats = run(management_commentary=[point("Demand strong.", quote)])
    assert len(summary.management_commentary) == 1 and stats.flagged == 0


def test_small_wording_slip_is_kept_but_flagged() -> None:
    quote = "We expect the demand to stay strong in the second half"  # one extra word
    summary, stats = run(management_commentary=[point("Demand strong.", quote)])
    assert len(summary.management_commentary) == 1
    assert "fuzzy quote match" in stats.flagged_items[0].reason


def test_fuzzy_match_never_forgives_a_changed_number() -> None:
    """Seen when tampering with a real HDFC Bank summary: changing 18.8% to 21.8% in both the
    value and the quote still matched 99%, and 21.8 then counted as "in its quote"."""
    quote = "Revenue for the quarter grew 9% year-on-year to ₹1,234 crore"  # the call said 8%
    summary, stats = run(key_metrics=[metric("9%", quote)])
    assert summary.key_metrics == []
    assert "quote has number(s) 9 that the transcript passage doesn't" in (
        stats.dropped_items[0].reason
    )


def test_fuzzy_match_with_the_right_numbers_is_kept() -> None:
    quote = "Revenue for the quarter grew 8% year on year to ₹1,234 crore!"  # punctuation slips
    summary, stats = run(key_metrics=[metric("₹1,234 crore", quote)])
    assert len(summary.key_metrics) == 1 and stats.dropped == 0


def test_ellipsis_quotes_are_checked_part_by_part() -> None:
    quote = "Revenue for the quarter grew 8% ... EBITDA margin improved by 40 bps"
    summary, _ = run(management_commentary=[point("Growth and margins.", quote)])
    assert len(summary.management_commentary) == 1


@pytest.mark.parametrize("quote", ["Yes.", "8%", ""])
def test_too_short_quotes_are_dropped(quote: str) -> None:
    summary, stats = run(management_commentary=[point("Something.", quote)])
    assert summary.management_commentary == [] and "too short" in stats.dropped_items[0].reason


def test_item_without_evidence_is_dropped() -> None:
    summary, stats = run(risks=[SummaryPoint(id="r1", text="Some risk.", evidence=[])])
    assert summary.risks == [] and stats.dropped_items[0].reason == "no evidence quote"


def test_speaker_mismatch_is_flagged() -> None:
    summary, stats = run(
        management_commentary=[
            point(
                "Demand strong.",
                "We expect demand to stay strong in the second half",
                speaker="Priya Shah",
            )
        ]
    )
    assert len(summary.management_commentary) == 1
    assert "spoken by 'Ravi Kumar'" in stats.flagged_items[0].reason


def test_metric_number_not_in_transcript_is_dropped() -> None:
    quote = "Revenue for the quarter grew 8% year-on-year to ₹1,234 crore"
    summary, stats = run(key_metrics=[metric("₹1,500 crore", quote)])
    assert summary.key_metrics == []
    assert "1500" in stats.dropped_items[0].reason


def test_metric_number_elsewhere_in_transcript_is_flagged() -> None:
    summary, stats = run(
        key_metrics=[metric("18.5%", "Revenue for the quarter grew 8% year-on-year")]
    )
    assert len(summary.key_metrics) == 1
    assert "not in its quote" in stats.flagged_items[0].reason


@pytest.mark.parametrize(
    "value",
    ["₹1,234 crore", "Rs. 1234 crore", "INR 1,234.0 cr", "1234"],
)
def test_number_format_variants_match(value: str) -> None:
    quote = "Revenue for the quarter grew 8% year-on-year to ₹1,234 crore"
    summary, stats = run(key_metrics=[metric(value, quote)])
    assert len(summary.key_metrics) == 1 and stats.dropped == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("₹1,23,456 crore", {Decimal("123456")}),
        ("12.50% and 12.5%", {Decimal("12.5")}),
        ("40 bps", {Decimal("40")}),
        ("1.2 lakh crore", {Decimal("1.2")}),
        ("Q2 FY27 and H1", set()),  # labels, not numbers
        ("$5.2 bn, 1.5x", {Decimal("5.2"), Decimal("1.5")}),
        ("September'26 EOP loan growth", {Decimal("2026")}),
        ("Rs.60,900 Crores and Rs.271", {Decimal("60900"), Decimal("271")}),  # Airtel's style
        ("as of Mar ’27", {Decimal("2027")}),
        ("FY'27 and Q2'27 stay labels", {Decimal("27")}),  # not months: left alone
    ],
)
def test_numbers_in(text: str, expected: set) -> None:
    assert numbers_in(text) == expected


def test_numbers_in_text_items_are_checked_too() -> None:
    summary, stats = run(
        guidance=[
            point(
                "FY27 growth guidance raised to 15%.",
                "we are maintaining our guidance of 10% to 12% revenue growth for FY27",
                item_id="g1",
            )
        ]
    )
    assert summary.guidance == [] and "15" in stats.dropped_items[0].reason


def test_tldr_must_trace_to_kept_items() -> None:
    good = metric("₹1,234 crore", "Revenue for the quarter grew 8% year-on-year to ₹1,234 crore")
    bad = metric("₹9,999 crore", "Revenue for the quarter grew 8% year-on-year", item_id="km2")
    summary, stats = run(
        key_metrics=[good, bad],
        tldr=[
            TldrLine(text="Revenue was ₹1,234 crore.", based_on=["km1"]),
            TldrLine(text="Revenue was ₹9,999 crore.", based_on=["km2"]),  # its item is dropped
            TldrLine(text="Margins rose to 25%.", based_on=["km1"]),  # number not in km1
            TldrLine(text="Strong quarter.", based_on=[]),
            TldrLine(text="Revenue of ₹1,234 crore.", based_on=["km1", "km2"]),  # partly
        ],
    )
    assert [line.text for line in summary.tldr] == [
        "Revenue was ₹1,234 crore.",
        "Revenue of ₹1,234 crore.",
    ]
    reasons = [i.reason for i in stats.dropped_items if i.section == "tldr"]
    assert any("not traced" in r for r in reasons) and any("25" in r for r in reasons)
    assert any(
        i.section == "tldr" and "some items that were dropped" in i.reason
        for i in stats.flagged_items
    )


def test_stats_count_everything() -> None:
    good = point("Demand strong.", "We expect demand to stay strong in the second half")
    bad = point("Invented.", "Completely made up sentence about nothing", item_id="mc2")
    _, stats = run(
        management_commentary=[good, bad], tldr=[TldrLine(text="Demand strong.", based_on=["mc1"])]
    )
    assert (stats.kept, stats.dropped) == (2, 1)
