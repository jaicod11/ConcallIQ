from pathlib import Path

import pytest

from concalliq.extract import extract_pdf
from concalliq.extract.errors import OcrUnavailableError
from concalliq.extract.ocr import lines_from_ocr, tesseract_available
from concalliq.extract.sanity import not_a_transcript_reason
from concalliq.models import ExtractionMethod, SpeakerRole, Turn
from tests.extract.pdfs import image_only_pdf
from tests.factories import make_transcript

FIXTURES = Path(__file__).parents[1] / "fixtures" / "transcripts"

# ---------------------------------------------------------------------- OCR


def test_scanned_pdf_without_tesseract_gives_a_helpful_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("concalliq.extract.ocr.shutil.which", lambda _name: None)

    with pytest.raises(OcrUnavailableError, match="brew install tesseract"):
        extract_pdf(image_only_pdf(tmp_path / "scan.pdf"))


def test_ocr_word_boxes_become_lines_in_pdf_points() -> None:
    """Tesseract output shape (image_to_data), at 300 dpi: two words on line 1, one on line 2."""
    words = {
        "text": ["", "Moderator:", "Welcome", "", "everyone."],
        "block_num": [1, 1, 1, 1, 1],
        "par_num": [1, 1, 1, 1, 1],
        "line_num": [0, 1, 1, 2, 2],
        "left": [0, 300, 900, 0, 300],
        "top": [0, 300, 300, 0, 360],
        "width": [0, 500, 400, 0, 450],
        "height": [0, 40, 40, 0, 40],
    }
    lines = lines_from_ocr(words, scale=72 / 300)

    assert [line.text for line in lines] == ["Moderator: Welcome", "everyone."]
    assert lines[0].x0 == pytest.approx(72.0)  # 300 px at 300 dpi = 1 inch = 72 pt
    assert lines[0].x1 == pytest.approx(1300 * 72 / 300)


@pytest.mark.skipif(
    not tesseract_available(), reason="Tesseract not installed (brew install tesseract)"
)
def test_scanned_pdf_is_read_with_ocr(tmp_path: Path) -> None:
    transcript = extract_pdf(
        image_only_pdf(tmp_path / "scan.pdf", "Moderator: Welcome to the call.")
    )
    assert transcript.method is ExtractionMethod.OCR
    assert "Welcome to the call" in transcript.text
    assert any("OCR" in warning for warning in transcript.warnings)


# ---------------------------------------------------------------------- not-a-transcript check


def test_real_cover_letter_is_rejected() -> None:
    """L&T filed this one-page letter under 'Earnings Call Transcript' on both exchanges."""
    transcript = extract_pdf(FIXTURES / "lt_cover_letter.pdf", company_name="Larsen & Toubro Ltd")
    reason = not_a_transcript_reason(transcript)
    assert reason is not None
    assert "cover letter" in reason and "website" in reason


def test_short_text_is_rejected() -> None:
    reason = not_a_transcript_reason(make_transcript(text="Please find attached.", char_count=21))
    assert reason is not None and "too short" in reason


def test_presentation_is_rejected() -> None:
    slides = "Investor Presentation Q2 FY27\n\nSafe harbour\n\n" + "Revenue up 8%\n\n" * 500
    transcript = make_transcript(
        text=slides,
        char_count=len(slides),
        turns=[Turn(speaker="unknown", role=SpeakerRole.UNKNOWN, text=slides)],
    )
    reason = not_a_transcript_reason(transcript)
    assert reason is not None and "presentation" in reason


def test_text_without_speaker_turns_is_rejected() -> None:
    text = "Plain prose. " * 1000
    transcript = make_transcript(
        text=text,
        char_count=len(text),
        turns=[Turn(speaker="unknown", role=SpeakerRole.UNKNOWN, text=text)],
    )
    reason = not_a_transcript_reason(transcript)
    assert reason is not None and "no speaker turns" in reason


def test_real_transcript_passes() -> None:
    transcript = extract_pdf(FIXTURES / "hdfcbank_q2fy27_trimmed.pdf", company_name="HDFC Bank Ltd")
    assert not_a_transcript_reason(transcript) is None


def test_ocr_fallback_wiring_with_a_stand_in_tesseract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the real binary: pretend it's installed and fake its word boxes. This checks the
    whole fallback path (render page -> OCR -> lines -> cleaning -> turns)."""
    monkeypatch.setattr("concalliq.extract.ocr.shutil.which", lambda _name: "/usr/bin/tesseract")
    fake_words = {
        "text": ["Moderator:", "Welcome", "to", "the", "call."],
        "block_num": [1] * 5,
        "par_num": [1] * 5,
        "line_num": [1] * 5,
        "left": [300, 700, 950, 1020, 1120],
        "top": [300] * 5,
        "width": [380, 230, 60, 90, 120],
        "height": [40] * 5,
    }
    monkeypatch.setattr(
        "concalliq.extract.ocr.pytesseract.image_to_data", lambda image, output_type: fake_words
    )

    transcript = extract_pdf(image_only_pdf(tmp_path / "scan.pdf"), ocr_dpi=72)

    assert transcript.method is ExtractionMethod.OCR
    assert transcript.text == "Moderator: Welcome to the call."
    assert [(t.speaker, t.text) for t in transcript.turns] == [
        ("Moderator", "Welcome to the call.")
    ]
