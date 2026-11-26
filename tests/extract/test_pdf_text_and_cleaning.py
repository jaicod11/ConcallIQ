"""PDF reading order and layout clean-up, on synthetic PDFs (one layout problem each)."""

from pathlib import Path

import pymupdf
import pytest

from concalliq.extract.cleaning import clean_pages, continues, join_lines
from concalliq.extract.errors import UnreadablePdfError
from concalliq.extract.pdf_text import read_pages
from concalliq.textnorm import normalise_text
from tests.extract.pdfs import flow_paragraphs, lines_pdf, two_column_pdf


def cleaned(path: Path) -> list[str]:
    return clean_pages(read_pages(path)).paragraphs


# ---------------------------------------------------------------------- reading order


def test_two_column_page_reads_left_column_then_right(tmp_path: Path) -> None:
    text = " ".join(cleaned(two_column_pdf(tmp_path / "columns.pdf")))

    left_positions = [text.index(f"Left column sentence {i}.") for i in range(1, 16)]
    right_positions = [text.index(f"Right column sentence {i}.") for i in range(1, 16)]
    assert text.startswith("Acme Industries Limited Q2 FY27 Earnings Call")
    assert left_positions == sorted(left_positions)
    assert max(left_positions) < min(right_positions)  # not interleaved line by line


def test_single_column_page_keeps_top_to_bottom_order(tmp_path: Path) -> None:
    path = lines_pdf(
        tmp_path / "one.pdf", ["First line of text that is", "followed by a second line."]
    )
    assert cleaned(path) == ["First line of text that is followed by a second line."]


@pytest.mark.parametrize("content", [b"", b"%PDF-1.7 this is not really a pdf", b"<html></html>"])
def test_unreadable_pdf_raises(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "broken.pdf"
    path.write_bytes(content)
    with pytest.raises(UnreadablePdfError):
        read_pages(path)


def test_password_protected_pdf_raises(tmp_path: Path) -> None:
    document = pymupdf.open()
    document.new_page().insert_text((72, 72), "secret")
    path = tmp_path / "locked.pdf"
    document.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    with pytest.raises(UnreadablePdfError, match="password"):
        read_pages(path)


# ---------------------------------------------------------------------- headers, footers, numbers


def test_repeated_header_footer_and_page_numbers_are_removed(tmp_path: Path) -> None:
    document = pymupdf.open()
    # Each paragraph is worded differently (not just numbered), like real speech; lines that
    # only differ in digits would rightly look like a repeated header.
    words = [
        "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf",
        "hotel", "india", "juliet", "kilo", "lima", "mike",
    ]  # fmt: skip
    body = [
        f"Paragraph {words[i % 13]}-{words[i // 13]} covers {words[(i * 7) % 13]} growth. " * 6
        for i in range(30)
    ]
    flow_paragraphs(document, body, header="Acme Industries Limited - Q2 FY27 Earnings Call")
    path = tmp_path / "headers.pdf"
    document.save(path)
    assert document.page_count >= 3

    paragraphs = cleaned(path)
    text = "\n".join(paragraphs)

    assert "Acme Industries Limited - Q2 FY27 Earnings Call" not in text  # header, every page
    assert "Page 1" not in text and "Page 2" not in text  # footer page numbers
    assert all(f"Paragraph {words[i % 13]}-{words[i // 13]}" in text for i in range(30))


def test_short_documents_keep_their_edges(tmp_path: Path) -> None:
    """With fewer than 3 pages we can't tell a header from content, so nothing is removed."""
    path = lines_pdf(tmp_path / "short.pdf", ["Acme Industries Limited"])
    assert cleaned(path) == ["Acme Industries Limited"]


# ---------------------------------------------------------------------- lines -> paragraphs


def test_hyphenated_line_breaks(tmp_path: Path) -> None:
    path = lines_pdf(
        tmp_path / "hyphens.pdf",
        [
            "We expect strong manage-",
            "ment of costs and year-",
            "on-year growth in non-",
            "performing assets.",
        ],
    )
    # Split words are re-joined; real compound words keep their hyphen.
    assert cleaned(path) == [
        "We expect strong management of costs and year-on-year growth in non-performing assets."
    ]


@pytest.mark.parametrize(
    ("lines", "joined"),
    [
        (["our opera-", "tions grew"], "our operations grew"),
        (["quarter-", "on-quarter"], "quarter-on-quarter"),
        (["co-", "operation"], "co-operation"),
        (["Mumbai-", "Pune corridor"], "Mumbai- Pune corridor"),  # capital next: not joined
        (["growth of 5% -", "driven by"], "growth of 5% - driven by"),
    ],
)
def test_join_lines(lines: list[str], joined: str) -> None:
    assert join_lines(lines) == joined


def test_speaker_name_on_its_own_line_stays_a_separate_paragraph(tmp_path: Path) -> None:
    path = lines_pdf(tmp_path / "names.pdf", ["Salil Parekh", "Thanks, Rishi. Good evening."])
    assert cleaned(path) == ["Salil Parekh", "Thanks, Rishi. Good evening."]


def test_label_only_line_starts_a_paragraph_even_after_a_title(tmp_path: Path) -> None:
    path = lines_pdf(
        tmp_path / "label.pdf",
        [
            "October 08, 2026, 19:00 hrs IST (09:30 hrs US ET)",
            "Moderator:",
            "Ladies and gentlemen.",
        ],
    )
    assert cleaned(path)[1:] == ["Moderator:", "Ladies and gentlemen."]


@pytest.mark.parametrize(
    ("previous", "following", "expected"),
    [
        ("we continue to see strong demand in", "the domestic market.", True),
        ("we continue to see strong demand,", "especially in the domestic market.", True),
        ("That was the quarter.", "the next point is", False),
        ("Salil Parekh", "okay, let me start", False),  # a name, not a sentence
        ("in the quarter we", "Revenue grew", False),  # capital: probably a new paragraph
    ],
)
def test_continuation_across_page_break(previous: str, following: str, expected: bool) -> None:
    assert continues(previous, following) is expected


# ---------------------------------------------------------------------- unicode


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("speciﬁc and reﬂects", "specific and reflects"),  # ligatures (TCS transcript)
        ("Chief HR OƯicer, eƯiciency, oƯ", "Chief HR Officer, efficiency, off"),  # broken ff
        ("Infosys’ “AI” revenue", 'Infosys\' "AI" revenue'),  # smart quotes
        ("non­performing assets", "nonperforming assets"),  # soft hyphen, nbsp
        (" Strong growth", "• Strong growth"),  # private-use bullet
        ("Revenue of ₹73,188 crore © 2026", "Revenue of ₹73,188 crore © 2026"),  # kept as is
        ("multiple   spaces\tand tabs", "multiple spaces and tabs"),
        ("EPS for the quarter stood at `19.32, up", "EPS for the quarter stood at ₹19.32, up"),
        ("a `code` span stays", "a `code` span stays"),  # only before a digit (Infosys font)
    ],
)
def test_normalise_text(raw: str, clean: str) -> None:
    assert normalise_text(raw) == clean


def test_footer_with_slightly_varying_position_is_still_removed(tmp_path: Path) -> None:
    """Infosys' footer sits at y=758.8 on some pages and y=760.1 on others."""
    document = pymupdf.open()
    for number in range(6):
        page = document.new_page()
        page.insert_text((72, 100), f"Speech on page {number} about growth number {number}.")
        footer_y = 758.8 if number % 2 else 760.1
        page.insert_text((72, footer_y), f"External Document 2025 Infosys Limited {number}")
    path = tmp_path / "jitter.pdf"
    document.save(path)

    assert not any("External Document" in p for p in cleaned(path))
