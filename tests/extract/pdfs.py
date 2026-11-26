"""Small synthetic PDFs built with PyMuPDF, each exercising one layout problem."""

from pathlib import Path

import pymupdf

LEFT, RIGHT, TOP, BOTTOM = 72, 540, 90, 720
HEADER_Y, FOOTER_Y = 40, 770


def _new_page(document: pymupdf.Document, header: str | None) -> tuple[pymupdf.Page, float]:
    page = document.new_page()  # 612 x 792 points
    if header:
        page.insert_text((LEFT, HEADER_Y), header, fontsize=9)
    page.insert_text((280, FOOTER_Y), f"Page {page.number + 1}", fontsize=9)
    return page, TOP


def flow_paragraphs(
    document: pymupdf.Document, paragraphs: list[str], *, header: str | None = None
) -> None:
    """Write paragraphs top to bottom, wrapping lines and starting new pages as needed."""
    page, y = _new_page(document, header)
    for text in paragraphs:
        while True:
            if y > BOTTOM - 30:  # no room left on this page
                page, y = _new_page(document, header)
            unused = page.insert_textbox(pymupdf.Rect(LEFT, y, RIGHT, BOTTOM), text, fontsize=10)
            if unused >= 0:  # it fitted; nothing is written when it doesn't
                y = BOTTOM - unused + 12  # paragraph gap
                break
            page, y = _new_page(document, header)


def transcript_pdf(
    path: Path,
    *,
    quarter: str = "Q2 FY27",
    call_date: str = "October 20, 2026",
    tag: str = "",
    company: str = "Acme Industries Limited",
) -> Path:
    """A realistic little earnings call: title page with participants, then turns.

    `tag` is mixed into the text so two PDFs of the same call have different bytes.
    """
    document = pymupdf.open()
    title = document.new_page()
    y = 120.0
    for line in [
        company,
        f"{quarter} Earnings Conference Call",
        call_date,
        "",
        # Plain hyphens: PyMuPDF's built-in font can't draw an en dash.
        "MANAGEMENT: MR. RAVI KUMAR - CHIEF FINANCIAL OFFICER - ACME INDUSTRIES LIMITED",
        "MS. ANITA RAO - HEAD, INVESTOR RELATIONS - ACME INDUSTRIES LIMITED",
    ]:
        title.insert_text((LEFT, y), line, fontsize=11)
        y += 24
    answer = (
        "Revenue for the quarter grew 8% year-on-year, driven by strong demand in our core "
        "markets. Margins improved by 40 basis points as input costs eased. "
    )
    paragraphs = [
        "Moderator: Ladies and gentlemen, good day and welcome to the Acme Industries "
        f"{quarter} Earnings Conference Call. I now hand the conference over to Ms. Anita Rao. "
        "Thank you and over to you, ma'am.",
        "Anita Rao: Thank you. Good evening, everyone. With me today is our CFO, Mr. Ravi "
        f"Kumar. {tag}",
        "Ravi Kumar: Thank you, Anita. " + answer * 12,
        "Moderator: Thank you. We will now begin the question-and-answer session. The first "
        "question is from the line of Priya Shah from Example Securities. Please go ahead.",
        "Priya Shah: Thank you for the opportunity. Could you explain the margin outlook for "
        "the second half and the capex plans?",
        "Ravi Kumar: " + answer * 8,
        "Moderator: Thank you. The next question is from the line of Arjun Mehta from "
        "Sample Capital. Please go ahead.",
        "Arjun Mehta: Congratulations on the numbers. What drove working capital this quarter?",
        "Ravi Kumar: " + answer * 8,
        "Moderator: Thank you. That was the last question. I now hand the conference back to "
        "the management for closing comments.",
        "Ravi Kumar: Thank you all for joining us.",
    ]
    flow_paragraphs(document, paragraphs, header=f"{company} - {quarter} Earnings Call")
    document.save(path)
    return path


def two_column_pdf(path: Path) -> Path:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((LEFT, 60), "Acme Industries Limited Q2 FY27 Earnings Call", fontsize=12)
    left = " ".join(f"Left column sentence {i}." for i in range(1, 16))
    right = " ".join(f"Right column sentence {i}." for i in range(1, 16))
    page.insert_textbox(pymupdf.Rect(LEFT, 90, 290, 700), left, fontsize=10)
    page.insert_textbox(pymupdf.Rect(322, 90, RIGHT, 700), right, fontsize=10)
    document.save(path)
    return path


def lines_pdf(path: Path, lines: list[str]) -> Path:
    """One page with each string on its own line at normal line spacing (one paragraph)."""
    document = pymupdf.open()
    page = document.new_page()
    for index, line in enumerate(lines):
        page.insert_text((LEFT, TOP + index * 14), line, fontsize=10)
    document.save(path)
    return path


def image_only_pdf(path: Path, text: str = "Moderator: Welcome to the call.") -> Path:
    """A 'scanned' page: the text exists only as pixels, there is no text layer."""
    source = pymupdf.open()
    page = source.new_page()
    page.insert_textbox(pymupdf.Rect(LEFT, TOP, RIGHT, BOTTOM), text, fontsize=16)
    picture = page.get_pixmap(dpi=200)
    document = pymupdf.open()
    scanned = document.new_page()
    scanned.insert_image(scanned.rect, pixmap=picture)
    document.save(path)
    return path


def empty_text_pdf(path: Path, pages: int = 2) -> Path:
    document = pymupdf.open()
    for _ in range(pages):
        document.new_page()
    document.save(path)
    return path


def cover_letter_pdf(path: Path, *, link: str, link_text: str | None = None) -> Path:
    """A one-page 'transcript' filing that only points to the company website (like L&T's).

    `link` is a clickable annotation; `link_text` (default: the same URL) is the visible text.
    """
    document = pymupdf.open()
    page = document.new_page()
    y = 90.0
    for line in [
        "Acme Industries Limited",
        "Registered Office: Mumbai. Email: investors@acme.example",
        "November 2, 2026",
        "BSE Limited, Phiroze Jeejeebhoy Towers, Dalal Street, Mumbai",
        "Dear Sirs,",
        "Sub: Transcript of the Q2 FY27 Earnings Call",
        "We have uploaded the transcript of the earnings call on our website at the below link:",
    ]:
        page.insert_text((LEFT, y), line, fontsize=10)
        y += 18
    shown = link_text or link
    page.insert_text((LEFT, y), shown, fontsize=10)
    area = pymupdf.Rect(LEFT, y - 10, LEFT + 6 * len(shown), y + 4)
    page.insert_link({"kind": pymupdf.LINK_URI, "from": area, "uri": link})
    page.insert_text(
        (LEFT, y + 30), "Kindly take the same on record. Yours faithfully,", fontsize=10
    )
    document.save(path)
    return path
