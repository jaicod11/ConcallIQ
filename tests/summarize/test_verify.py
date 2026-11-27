from decimal import Decimal

import pytest

from concalliq.config import DEFAULT_KEY_TERMS
from concalliq.models import (
    Evidence,
    KeyMetric,
    NotableQA,
    SegmentNote,
    SpeakerRole,
    SummaryPoint,
    TldrLine,
    Turn,
)
from concalliq.summarize.verify import _Term, numbers_in, verify_summary
from tests.factories import make_summary, make_transcript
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


def test_metric_number_from_elsewhere_in_the_call_is_dropped() -> None:
    """18.5% is in the call (the EBITDA margin), but not in this item's quote: the number is
    attached to the wrong thing."""
    summary, stats = run(
        key_metrics=[metric("18.5%", "Revenue for the quarter grew 8% year-on-year")]
    )
    assert summary.key_metrics == []
    assert stats.dropped_items[0].reason == (
        "number(s) 18.5 not in its evidence quotes (only elsewhere in the call)"
    )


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
        ("over 200 million 5G users, 4G too", {Decimal("200")}),  # 5G is a name (Airtel)
        ("100MW plant, 15G", {Decimal("100")}),
        ("as of Mar ’27", {Decimal("2027")}),
        ("FY'27 and Q2'27 stay labels", {Decimal("27")}),  # not months: left alone
        ("sales were at INR1,61,000 million", {Decimal("161000")}),  # Sun Pharma's style
        ("USD455 million and INR19,885 million", {Decimal("455"), Decimal("19885")}),
        ("INR2.6 lakh crores, an INR26 dividend", {Decimal("2.6"), Decimal("26")}),
        ("FINR1 and Q2FY27", set()),  # no currency code inside a word; labels stay labels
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


# ---------------------------------------------------------------------- paraphrase vs quotes
# Real sentences from the HDFC Bank Q2 FY27 call, and paraphrases a model actually wrote.

KUNAL_MARGINS = "So, firstly, with respect to margins, again, margins are down to 3.32."
KUNAL_Q = (
    "So, what is ideally leading to this? And the related question is on interest expense "
    "side, particularly this time, there is a sequential uptick in the absolute term."
)
SRINI_A = (
    "So if you look at the deposit growth that we have had, 1.57 trillion, almost 1.3 trillion "
    "is the growth in time deposit. So, that outweighs from an overall cost mix point of view"
)
PARAG_Q = (
    "So, my basic question was, one is definitely that because of the rate cycle itself, I "
    "think for almost all banks, I think Q2 should be the bottom of the margins, right?"
)
SASHI_A = "The trajectory will be upward from the next quarter onwards."
EX_AGRI = (
    "This is also reflected in the rising growth trend in EOP loan book, especially for retail "
    "assets ex agri, September'26 annual growth is about 11.2% compared to 9.1% as of June'26 "
    "and 7.4% as of March'26."
)
PSL = "See, our PSL achievement is at aggregate level, about 50% or so."
GNPA = (
    "Our asset quality remains pristine, with GNPA at 1.11%, 13 basis points lower than "
    "year-on-year."
)

HDFC_TURNS = [
    Turn(
        speaker="Kunal Shah",
        role=SpeakerRole.ANALYST,
        organization="Citi",
        text=f"{KUNAL_MARGINS} {KUNAL_Q}",
    ),
    Turn(speaker="Srinivasan Vaidyanathan", role=SpeakerRole.MANAGEMENT, text=SRINI_A),
    Turn(speaker="Parag Thakkar", role=SpeakerRole.ANALYST, organization="Fort", text=PARAG_Q),
    Turn(speaker="Sashidhar Jagdishan", role=SpeakerRole.MANAGEMENT, text=SASHI_A),
    Turn(speaker="Sashidhar Jagdishan", role=SpeakerRole.MANAGEMENT, text=f"{EX_AGRI} {GNPA}"),
    Turn(speaker="Srinivasan Vaidyanathan", role=SpeakerRole.MANAGEMENT, text=PSL),
]
HDFC = make_transcript(
    1, turns=HDFC_TURNS, text="\n\n".join(f"{t.speaker}: {t.text}" for t in HDFC_TURNS)
)


def run_hdfc(**sections: list) -> tuple:  # noqa: ANN003 - the summary's sections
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
        make_summary(**base),
        transcript_text=HDFC.text,
        turns=HDFC.turns,
        key_terms=DEFAULT_KEY_TERMS,
    )


def qa(question: str, answer: str, *quotes: tuple[str, str]) -> NotableQA:
    return NotableQA(
        id="qa1",
        question=question,
        answer=answer,
        asked_by="Kunal Shah (Citi)",
        evidence=[Evidence(quote=q, speaker=s) for q, s in quotes],
    )


def test_question_paraphrase_with_a_term_its_quote_lacks_is_flagged() -> None:
    """The question says "NIM decline"; Kunal Shah's quote never mentions NIM."""
    item = qa(
        "Kunal Shah asked why the NIM decline is similar to other players and what is driving "
        "the interest expense uptick.",
        "Management explained the deposit mix.",
        (KUNAL_Q, "Kunal Shah"),
        (SRINI_A, "Srinivasan Vaidyanathan"),
    )
    summary, stats = run_hdfc(notable_qa=[item])
    [kept] = summary.notable_qa  # kept, but marked
    assert kept.flags == ["term(s) NIM not in its evidence"]
    assert stats.flagged == 1


def test_answer_paraphrase_adding_a_cause_is_flagged() -> None:
    """ "retail back book repricing accounts for the margin trend" is not in the quoted answer."""
    item = qa(
        "Kunal Shah asked what is driving the interest expense uptick.",
        "Management explained that the mix of time deposits outweighs the cost mix, and that "
        "retail back book repricing accounts for the margin trend.",
        (KUNAL_Q, "Kunal Shah"),
        (SRINI_A, "Srinivasan Vaidyanathan"),
    )
    summary, _ = run_hdfc(notable_qa=[item])
    assert summary.notable_qa[0].flags == [
        "term(s) repricing, back book, margin not in its evidence"
    ]


def test_answer_paraphrase_adding_terms_is_flagged() -> None:
    """Parag Thakkar's answer: "rate hikes are a tailwind for the floating book" isn't quoted."""
    item = qa(
        "Parag Thakkar asked if Q2 is the bottom of the margins for banks.",
        "Management confirmed that rate hikes are a tailwind for the floating book and the "
        "trajectory will be upward from the next quarter onwards.",
        (PARAG_Q, "Parag Thakkar"),
        (SASHI_A, "Sashidhar Jagdishan"),
    )
    summary, _ = run_hdfc(notable_qa=[item])
    assert summary.notable_qa[0].flags == [
        "term(s) floating, rate hike, tailwind not in its evidence"
    ]


def test_faithful_paraphrase_is_not_flagged() -> None:
    item = qa(
        "Parag Thakkar asked if Q2 is the bottom of the margins for banks.",
        "Management said the trajectory will be upward from the next quarter onwards.",
        (PARAG_Q, "Parag Thakkar"),
        (SASHI_A, "Sashidhar Jagdishan"),
    )
    summary, stats = run_hdfc(notable_qa=[item])
    assert summary.notable_qa[0].flags == [] and stats.flagged == 0


def test_number_in_a_question_must_be_in_its_quotes() -> None:
    item = qa(
        "Kunal Shah asked about the 3.32% margin.",  # 3.32 is nowhere in these quotes
        "Management explained the deposit mix.",
        (KUNAL_Q, "Kunal Shah"),
        (SRINI_A, "Srinivasan Vaidyanathan"),
    )
    summary, stats = run_hdfc(notable_qa=[item])
    assert summary.notable_qa == []
    assert "3.32 not in its evidence quotes" in stats.dropped_items[0].reason


def hdfc_metric(
    name: str, value: str, *quotes: str, speaker: str = "Sashidhar Jagdishan"
) -> KeyMetric:
    return KeyMetric(
        id="km1",
        metric=name,
        value=value,
        evidence=[Evidence(quote=q, speaker=speaker) for q in quotes],
    )


def test_metric_name_must_come_from_its_evidence() -> None:
    """The sentence with 11.2% doesn't say what grew; the words before it do."""
    number_only = "September'26 annual growth is about 11.2% compared to 9.1% as of June'26"
    summary, _ = run_hdfc(
        key_metrics=[hdfc_metric("Retail assets ex agri loan growth", "11.2%", number_only)]
    )
    assert summary.key_metrics[0].flags == [
        "metric name 'Retail assets ex agri loan growth' not backed by its evidence "
        "(retail, assets, ex, agri, loan)"
    ]

    with_context = "rising growth trend in EOP loan book, especially for retail assets ex agri"
    summary, stats = run_hdfc(
        key_metrics=[
            hdfc_metric("Retail assets ex agri loan growth", "11.2%", with_context, number_only)
        ]
    )
    assert summary.key_metrics[0].flags == [] and stats.flagged == 0


def test_metric_name_must_be_the_speakers_own_term() -> None:
    """The model wrote "PSH"; the speaker said PSL."""
    srini = "Srinivasan Vaidyanathan"
    summary, _ = run_hdfc(key_metrics=[hdfc_metric("PSH achievement", "50%", PSL, speaker=srini)])
    assert summary.key_metrics[0].flags == [
        "metric name 'PSH achievement' not backed by its evidence (psh)"
    ]
    summary, _ = run_hdfc(key_metrics=[hdfc_metric("PSL achievement", "50%", PSL, speaker=srini)])
    assert summary.key_metrics[0].flags == []


def test_metric_name_may_use_a_synonym_from_the_key_terms() -> None:
    summary, _ = run_hdfc(key_metrics=[hdfc_metric("Gross NPA", "1.11%", GNPA)])
    assert summary.key_metrics[0].flags == []


def test_segment_name_must_come_from_its_evidence() -> None:
    number_only = "September'26 annual growth is about 11.2% compared to 9.1% as of June'26"
    segment = SegmentNote(
        id="seg1",
        segment="Retail assets ex agri",
        notes="Annual growth of about 11.2%.",
        evidence=[Evidence(quote=number_only, speaker="Sashidhar Jagdishan")],
    )
    summary, _ = run_hdfc(segment_performance=[segment])
    assert summary.segment_performance[0].flags == [
        "segment name 'Retail assets ex agri' not backed by its evidence (retail, assets, ex, agri)"
    ]


@pytest.mark.parametrize(
    ("text", "used"),
    [("margins fell", True), ("the margin", True), ("a marginal decrease", False)],
)
def test_key_terms_match_whole_words_and_plurals(text: str, used: bool) -> None:
    assert _Term.parse("margin").used_in(text) is used


def test_a_figure_only_an_analyst_stated_is_not_a_fact() -> None:
    """HDFC Bank, 27 Nov 2026: "margins 3.32" came only from analyst Kunal Shah's question;
    management never stated NIM. Not a key metric, not a TL;DR fact; his question stays."""
    margins = hdfc_metric("margins", "3.32", KUNAL_MARGINS, speaker="Kunal Shah")
    gnpa = hdfc_metric("GNPA", "1.11%", GNPA).model_copy(update={"id": "km2"})
    question = qa(
        "What led to the NIM decline to 3.32%?",
        "Management explained the deposit mix.",
        (KUNAL_MARGINS, "Kunal Shah"),
        (SRINI_A, "Srinivasan Vaidyanathan"),
    )
    nim_line = "Net interest margins were 3.32% in Q2 FY27."
    tldr = [
        TldrLine(text=nim_line, based_on=["km1", "qa1"]),
        TldrLine(text="GNPA was 1.11%.", based_on=["km2"]),
    ]

    summary, stats = run_hdfc(key_metrics=[margins, gnpa], notable_qa=[question], tldr=tldr)

    assert [m.metric for m in summary.key_metrics] == ["GNPA"]
    assert [q.id for q in summary.notable_qa] == ["qa1"]  # as a question it may stay
    assert [line.text for line in summary.tldr] == ["GNPA was 1.11%."]
    reasons = {issue.item: issue.reason for issue in stats.dropped_items}
    assert reasons["margins"] == "only said by a questioner (Kunal Shah), not by the company"
    assert reasons[nim_line] == "TL;DR number(s) 3.32 not in the items it cites"


def test_a_fact_backed_by_management_too_is_kept() -> None:
    """The analyst's question and management's answer together: the answer backs it."""
    point = SummaryPoint(
        id="mc1",
        text="Time deposits made up almost 1.3 trillion of the 1.57 trillion deposit growth.",
        evidence=[
            Evidence(quote=KUNAL_Q, speaker="Kunal Shah"),
            Evidence(quote=SRINI_A, speaker="Srinivasan Vaidyanathan"),
        ],
    )
    summary, stats = run_hdfc(management_commentary=[point])
    assert len(summary.management_commentary) == 1 and stats.dropped == 0
