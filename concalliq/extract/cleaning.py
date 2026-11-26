"""Remove layout noise from extracted pages and rebuild paragraphs. The words are never changed.

What counts as noise:
  - headers/footers: a line that appears at the same spot near the top or bottom of at least
    half the pages (compared with digits removed, so "Page 3 of 25" matches "Page 4 of 25");
  - page numbers standing alone in the top/bottom margin;
  - line wraps: lines of one paragraph are joined; a word split across lines is re-joined;
  - unicode artefacts: ligatures (ﬁ -> fi), smart quotes, invisible characters, and a broken
    "ff" ligature that one real transcript's font maps to "Ư" (TCS: "OƯicer", "eƯiciency").

Paragraphs are rebuilt from line geometry because these PDFs come out of PyMuPDF as roughly
one block per line. A new paragraph starts after a clearly bigger vertical gap, after a short
line that ends a sentence, after a short title-like line (a speaker name or heading on its own
line), or before a line that starts with "Name:".
"""

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from statistics import median

from concalliq.extract.pdf_text import Line, PageText
from concalliq.textnorm import normalise_text

# Header/footer search zones, as fractions of the page height.
_TOP_ZONE = 0.18
_BOTTOM_ZONE = 0.12
# A repeated edge line must appear on at least this share of pages (and on 3+ pages).
_REPEAT_SHARE = 0.5
_MIN_PAGES_FOR_REPEATS = 3
# A repeated line must sit within this many points of its usual position. (Not fixed bins:
# Infosys' footer is at y=758.8 on some pages and 760.1 on others, which straddled a bin edge.)
_Y_TOLERANCE = 6.0

_PAGE_NUMBER = re.compile(
    r"^(?:page\s*)?\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?$|^[-–—]\s*\d{1,4}\s*[-–—]$", re.I
)
_ENDS_SENTENCE = re.compile(r"[.?!:]['\")\]]*$")
_TERMINAL_PUNCTUATION = re.compile(r"[.?!:;,]['\")\]]*$")
_CLOSES_SENTENCE = re.compile(r"[.?!:;]['\")\]]*$")
_STARTS_WITH_LABEL = re.compile(r"^[A-Z][A-Za-z.'&\- ]{1,60}(?:\s[–-]\s[^:]{1,50})?:(?:\s|$)")
_LABEL_ONLY = re.compile(r"^[A-Z][A-Za-z.'&\-]*(?:\s+[A-Za-z.'&\-–]+){0,5}\s*:$")
_CONNECTOR_WORDS = {"of", "and", "&", "the", "for", "-", "–", "de", "da", "van", "von"}

# Endings that are clearly the tail of a word split across lines ("manage-" + "ment").
# Anything else after a line-end hyphen is treated as a real compound ("year-" + "on-year",
# "non-" + "performing"), because these Word-exported PDFs are not auto-hyphenated.
_WORD_ENDING_LIST = (
    "ment ments tion tions sion sions ation ations ing ings ness ity ities ance ances ence "
    "ences able ible ally ive ives ure ures ise ize ised ized ising izing ous ful less ship "
    "ated ately"
)
_WORD_ENDINGS = frozenset(_WORD_ENDING_LIST.split())


@dataclass
class CleanResult:
    paragraphs: list[str]
    removed_lines: int = 0
    warnings: list[str] = field(default_factory=list)


def clean_pages(pages: list[PageText]) -> CleanResult:
    repeated = find_repeated_edge_lines(pages)
    result = CleanResult(paragraphs=[])
    for page in pages:
        kept: list[Line] = []
        for line in page.lines:
            if _in_edge_zone(line, page) and (
                _is_repeated(line, repeated) or _PAGE_NUMBER.match(line.text.strip())
            ):
                result.removed_lines += 1
                continue
            text = normalise_text(line.text)
            if text:
                kept.append(replace(line, text=text))
        page_paragraphs = build_paragraphs(kept, page)
        # A sentence that runs over the page break continues the previous paragraph.
        if (
            result.paragraphs
            and page_paragraphs
            and continues(result.paragraphs[-1], page_paragraphs[0])
        ):
            result.paragraphs[-1] = join_lines([result.paragraphs[-1], page_paragraphs.pop(0)])
        result.paragraphs.extend(page_paragraphs)
    return result


def find_repeated_edge_lines(pages: list[PageText]) -> dict[str, float]:
    """Lines that repeat near the top/bottom of many pages: {normalised text: usual y position}.

    A line counts on a page if it is within _Y_TOLERANCE of the text's median position, so a
    speaker name that happens to start several pages (at varying heights) is not a header.
    """
    if len(pages) < _MIN_PAGES_FOR_REPEATS:
        return {}
    positions: dict[str, list[float]] = defaultdict(list)
    for page in pages:
        seen: set[str] = set()
        for line in page.lines:
            text = _edge_text(line)
            if text and text not in seen and _in_edge_zone(line, page):
                seen.add(text)
                positions[text].append(line.y0)
    needed = max(_MIN_PAGES_FOR_REPEATS, math.ceil(_REPEAT_SHARE * len(pages)))
    repeated: dict[str, float] = {}
    for text, ys in positions.items():
        usual = median(ys)
        if sum(abs(y - usual) <= _Y_TOLERANCE for y in ys) >= needed:
            repeated[text] = usual
    return repeated


def _is_repeated(line: Line, repeated: dict[str, float]) -> bool:
    usual = repeated.get(_edge_text(line))
    return usual is not None and abs(line.y0 - usual) <= _Y_TOLERANCE


def _edge_text(line: Line) -> str:
    # Digits are dropped so "Page 3 of 25" and "Page 4 of 25" are the same header.
    text = re.sub(r"\d+", "", normalise_text(line.text).lower())
    return " ".join(text.split())


def _in_edge_zone(line: Line, page: PageText) -> bool:
    return line.y0 < page.height * _TOP_ZONE or line.y1 > page.height * (1 - _BOTTOM_ZONE)


def build_paragraphs(lines: list[Line], page: PageText) -> list[str]:
    """Group a page's lines into paragraphs using their geometry."""
    if not lines:
        return []
    step = PageText(page.number, page.width, page.height, lines).typical_line_step

    paragraphs: list[str] = []
    current = [lines[0].text]
    for previous, line in zip(lines, lines[1:], strict=False):
        right_edge = _column_right_edge(previous, lines)
        text_width = right_edge - previous.x0
        if _starts_new_paragraph(previous, line, step, right_edge, text_width):
            paragraphs.append(join_lines(current))
            current = []
        current.append(line.text)
    paragraphs.append(join_lines(current))
    return paragraphs


def _column_right_edge(line: Line, lines: list[Line]) -> float:
    """How far right a full line reaches in `line`'s column, judged from the lines that start
    at the same left margin. (In a two-column layout the left column ends mid-page.) The 75th
    percentile, not the maximum, so one wide title line doesn't make every line look short."""
    ends = sorted(other.x1 for other in lines if abs(other.x0 - line.x0) <= 15)
    return ends[int(0.75 * (len(ends) - 1))]


def _starts_new_paragraph(
    previous: Line, line: Line, step: float, right_edge: float, text_width: float
) -> bool:
    # A clearly bigger gap than normal line spacing = a blank line between paragraphs.
    # (Only when moving down the page; moving up means we jumped to the next column.)
    if line.y0 > previous.y0 and line.y0 - previous.y0 > 1.5 * step:
        return True
    previous_is_short = previous.x1 < right_edge - 0.15 * text_width
    if previous_is_short and _ENDS_SENTENCE.search(previous.text):
        return True
    # A name or heading on its own line ends there, unless the next line continues it in
    # lowercase. (Not "short": on a participants page nearly every line is short.)
    if looks_like_title_line(previous.text) and not line.text[:1].islower():
        return True
    # A line that is only a label ("Moderator:") always starts a paragraph, even right after
    # a title line such as "October 08, 2026, 19:00 hrs IST (09:30 hrs US ET)".
    if _LABEL_ONLY.match(line.text):
        return True
    return bool(_ENDS_SENTENCE.search(previous.text) and _STARTS_WITH_LABEL.match(line.text))


def looks_like_title_line(text: str) -> bool:
    """A short Title-Case line without sentence punctuation: a name or heading on its own line."""
    words = text.split()
    if not 1 <= len(words) <= 6 or _TERMINAL_PUNCTUATION.search(text):
        return False
    if text.isupper() and len(words) > 4:
        return False  # wrapped ALL-CAPS text, e.g. "MR. A B – MANAGING DIRECTOR" / "AND CEO – ..."
    return all(word[0].isupper() or word.lower() in _CONNECTOR_WORDS for word in words)


def join_lines(lines: list[str]) -> str:
    """Join wrapped lines with spaces, re-joining words split by a line-end hyphen."""
    text = lines[0]
    for following in lines[1:]:
        if len(text) > 1 and text.endswith("-") and text[-2].isalpha() and following[:1].islower():
            first_word = re.match(r"[a-z]*", following).group()  # type: ignore[union-attr]
            if first_word in _WORD_ENDINGS:
                text = text[:-1] + following  # "manage-" + "ment" -> "management"
            else:
                text = text + following  # "year-" + "on-year" -> "year-on-year"
        else:
            text = f"{text} {following}"
    return text


def continues(previous: str, following: str) -> bool:
    """Does `following` (top of the next page) continue the sentence in `previous`?"""
    return (
        not _CLOSES_SENTENCE.search(previous)  # a trailing comma still continues
        and following[:1].islower()
        and not looks_like_title_line(previous)
    )
