"""End-to-end extraction on trimmed copies of real NSE/BSE transcripts (see fixtures README)."""

from datetime import date, datetime
from pathlib import Path

from concalliq.extract import extract_pdf, render_text_file
from concalliq.models import CallDateSource, ExtractionMethod, QuarterSource, SpeakerRole
from concalliq.timeutils import IST

FIXTURES = Path(__file__).parents[1] / "fixtures" / "transcripts"


def test_hdfc_bank_labels_headers_and_metadata() -> None:
    transcript = extract_pdf(
        FIXTURES / "hdfcbank_q2fy27_trimmed.pdf",
        filing_id=7,
        company_name="HDFC Bank Ltd",
        announced_at=datetime(2026, 10, 23, 22, 50, tzinfo=IST),  # filing date: 23 Oct
    )
    meta = transcript.metadata

    assert meta.call_date == date(2026, 10, 17)  # from the title page, not the cover letter
    assert meta.call_date_source is CallDateSource.TEXT
    assert (meta.quarter_label, meta.quarter_source) == ("Q2 FY27", QuarterSource.TEXT)
    assert transcript.method is ExtractionMethod.TEXT_LAYER
    assert transcript.page_count == 6

    first = transcript.turns[0]
    assert (first.speaker, first.role) == ("Moderator", SpeakerRole.MODERATOR)
    assert first.text.startswith("Ladies and gentlemen, good day, and welcome to HDFC Bank")
    roles = {t.speaker: t.role for t in transcript.turns}
    assert roles["Srinivasan Vaidyanathan"] is SpeakerRole.MANAGEMENT  # from the CAPS list
    assert roles["Sashidhar Jagdishan"] is SpeakerRole.MANAGEMENT

    # Repeated headers ("Page 2 of 16", the date header) are gone from the body.
    assert "Page 2 of 16" not in transcript.text
    assert "Sub: Transcript of Earnings Call" in transcript.front_matter  # cover letter kept
    assert transcript.char_count == len(transcript.text)


def test_infosys_names_alone_on_a_line() -> None:
    transcript = extract_pdf(FIXTURES / "infosys_q2fy27_trimmed.pdf", company_name="Infosys Ltd")

    speakers = [(t.speaker, t.role, t.organization) for t in transcript.turns]
    assert speakers[0] == ("Rishi Basu", SpeakerRole.MANAGEMENT, None)
    assert ("Salil Parekh", SpeakerRole.MANAGEMENT, None) in speakers
    assert ("Meghna Sen", SpeakerRole.ANALYST, "CNBC-TV18") in speakers  # journalist on media call
    assert "External Document" not in transcript.text  # repeated footer removed
    assert "CORPORATE PARTICIPANTS" in transcript.front_matter


def test_tcs_ligatures_and_no_participants_list() -> None:
    transcript = extract_pdf(
        FIXTURES / "tcs_q2fy27_trimmed.pdf",
        company_name="Tata Consultancy Services Ltd",
        announced_at=datetime(2026, 10, 14, 15, 55, tzinfo=IST),
    )

    assert transcript.metadata.call_date == date(2026, 10, 8)
    assert transcript.metadata.quarter_label == "Q2 FY27"
    assert "Chief HR Officer" in transcript.text and "Ư" not in transcript.text
    assert "ﬁ" not in transcript.text and "specific" in transcript.text
    speakers = {t.speaker for t in transcript.turns}
    assert {"Moderator", "Nehal Shah", "K Krithivasan"} <= speakers
    assert not any("Page" in t.text and " of 28" in t.text for t in transcript.turns)


def test_text_file_rendering_separates_front_matter() -> None:
    transcript = extract_pdf(FIXTURES / "hdfcbank_q2fy27_trimmed.pdf", company_name="HDFC Bank Ltd")
    rendered = render_text_file(transcript)

    assert rendered.startswith("=== FRONT MATTER ===\n\n")
    front, body = rendered.split("=== TRANSCRIPT ===\n\n")
    assert "Dear Sir" in front
    assert body.startswith("Moderator:")
    assert body.strip() in transcript.text  # the words are the cleaned text, unchanged
