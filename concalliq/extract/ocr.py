"""OCR fallback for scanned PDFs: render each page with PyMuPDF and read it with Tesseract.

Returns the same PageText/Line structure as pdf_text, with Tesseract's word boxes converted
back to PDF points, so the rest of the extract stage (cleaning, speakers) works unchanged.
pytesseract is only a thin wrapper that runs the `tesseract` program, which must be installed
separately (macOS: `brew install tesseract`).
"""

import io
import shutil
from pathlib import Path

import pymupdf
import pytesseract
from PIL import Image

from concalliq.extract.errors import OcrUnavailableError, UnreadablePdfError
from concalliq.extract.pdf_text import Line, PageText

INSTALL_HINT = (
    "this PDF has little or no text layer and needs OCR, but Tesseract is not installed. "
    "Install it (macOS: `brew install tesseract`), then reset the filing to DISCOVERED."
)


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def ocr_pages(path: Path, *, dpi: int = 300) -> list[PageText]:
    if not tesseract_available():
        raise OcrUnavailableError(INSTALL_HINT)
    try:
        document = pymupdf.open(path)
    except (pymupdf.FileDataError, RuntimeError, ValueError) as exc:
        raise UnreadablePdfError(f"cannot open PDF {path.name}: {exc}") from exc
    with document:
        return [_ocr_page(page, dpi) for page in document]


def _ocr_page(page: pymupdf.Page, dpi: int) -> PageText:
    image = Image.open(io.BytesIO(page.get_pixmap(dpi=dpi).tobytes("png")))
    words = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
    return PageText(
        number=page.number + 1,
        width=page.rect.width,
        height=page.rect.height,
        lines=lines_from_ocr(words, scale=72 / dpi),
    )


def lines_from_ocr(words: dict[str, list], *, scale: float) -> list[Line]:
    """Group Tesseract's word boxes into text lines (pixel boxes scaled back to PDF points).

    Tesseract numbers every word by (block, paragraph, line); words sharing those numbers are
    one line. Entries with empty text are layout markers, not words.
    """
    grouped: dict[tuple[int, int, int], list[int]] = {}
    for index, text in enumerate(words["text"]):
        if text and text.strip():
            key = (words["block_num"][index], words["par_num"][index], words["line_num"][index])
            grouped.setdefault(key, []).append(index)

    lines = []
    for key in sorted(grouped):
        indexes = grouped[key]
        lefts = [words["left"][i] for i in indexes]
        tops = [words["top"][i] for i in indexes]
        rights = [words["left"][i] + words["width"][i] for i in indexes]
        bottoms = [words["top"][i] + words["height"][i] for i in indexes]
        lines.append(
            Line(
                text=" ".join(words["text"][i].strip() for i in indexes),
                x0=min(lefts) * scale,
                y0=min(tops) * scale,
                x1=max(rights) * scale,
                y1=max(bottoms) * scale,
            )
        )
    return sorted(lines, key=lambda line: (line.y0, line.x0))
