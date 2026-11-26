"""Read a PDF's text layer page by page, keeping each line's position, in reading order.

WHY keep positions: the real transcripts we downloaded are exported from Word, and PyMuPDF
returns roughly one block per *line*, so "one block = one paragraph" doesn't hold. Cleaning
rebuilds paragraphs from line geometry (vertical gaps, short last lines), and finds repeated
headers/footers by their position on the page.

Reading order: top to bottom, except that a region with two columns of text is read as the
whole left column, then the whole right column (instead of interleaving their lines).
"""

from dataclasses import dataclass
from pathlib import Path

import pymupdf

from concalliq.extract.errors import UnreadablePdfError

# A block "spans the middle" if it crosses the page centre by more than this many points.
_GUTTER = 10.0
# A band of blocks is only treated as two columns if each side has at least this many lines.
_MIN_LINES_PER_COLUMN = 3


@dataclass(frozen=True)
class Line:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass(frozen=True)
class PageText:
    number: int  # 1-based
    width: float
    height: float
    lines: list[Line]

    @property
    def char_count(self) -> int:
        return sum(len(line.text) for line in self.lines)

    @property
    def plain_text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    @property
    def typical_line_step(self) -> float:
        """Normal line spacing: the lower quartile of the distances between consecutive lines.

        Not the median: on a participants list page, half the steps are blank-line gaps
        between entries, which would make a gap look normal.
        """
        steps = sorted(
            b.y0 - a.y0 for a, b in zip(self.lines, self.lines[1:], strict=False) if b.y0 > a.y0
        )
        return steps[len(steps) // 4] if steps else 12.0


@dataclass(frozen=True)
class _Block:
    lines: list[Line]
    x0: float
    y0: float
    x1: float
    y1: float


def read_pages(path: Path) -> list[PageText]:
    """All pages of the PDF with their text lines in reading order."""
    try:
        document = pymupdf.open(path)
    except (pymupdf.FileDataError, RuntimeError, ValueError) as exc:
        raise UnreadablePdfError(f"cannot open PDF {path.name}: {exc}") from exc
    with document:
        if not document.is_pdf:  # PyMuPDF also opens HTML, images, ebooks...
            raise UnreadablePdfError(f"{path.name} is not a PDF")
        if document.needs_pass:
            raise UnreadablePdfError(f"{path.name} is password-protected")
        if document.page_count == 0:
            raise UnreadablePdfError(f"{path.name} has no pages")
        return [_read_page(page) for page in document]


def _read_page(page: pymupdf.Page) -> PageText:
    blocks: list[_Block] = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:  # 1 = image block
            continue
        lines = []
        for line in block["lines"]:
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                lines.append(Line(text, *line["bbox"]))
        if lines:
            blocks.append(_Block(lines, *block["bbox"]))
    ordered = order_blocks(blocks, page.rect.width)
    return PageText(
        number=page.number + 1,
        width=page.rect.width,
        height=page.rect.height,
        lines=[line for block in ordered for line in block.lines],
    )


def order_blocks(blocks: list[_Block], page_width: float) -> list[_Block]:
    """Top-to-bottom, but read two-column regions column by column.

    Blocks that cross the page centre (titles, full-width paragraphs, footers) are read in
    place and split the page into "bands". Inside a band, if both halves of the page have real
    text, we read the left half top-to-bottom and then the right half.
    """
    middle = page_width / 2
    ordered: list[_Block] = []
    band: list[_Block] = []
    for block in sorted(blocks, key=lambda b: (b.y0, b.x0)):
        if block.x0 < middle - _GUTTER and block.x1 > middle + _GUTTER:
            ordered.extend(_order_band(band, middle))
            band = []
            ordered.append(block)
        else:
            band.append(block)
    ordered.extend(_order_band(band, middle))
    return ordered


def _order_band(band: list[_Block], middle: float) -> list[_Block]:
    left = [b for b in band if (b.x0 + b.x1) / 2 < middle]
    right = [b for b in band if (b.x0 + b.x1) / 2 >= middle]
    left_lines = sum(len(b.lines) for b in left)
    right_lines = sum(len(b.lines) for b in right)
    if left_lines >= _MIN_LINES_PER_COLUMN and right_lines >= _MIN_LINES_PER_COLUMN:
        return sorted(left, key=lambda b: b.y0) + sorted(right, key=lambda b: b.y0)
    return band  # one column (or a stray right-aligned item): keep top-to-bottom order
