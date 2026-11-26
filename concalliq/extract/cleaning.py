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
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, replace

from concalliq.extract.pdf_text import Line, PageText

# Header/footer search zones, as fractions of the page height.
_TOP_ZONE = 0.18
_BOTTOM_ZONE = 0.12
# A repeated edge line must appear on at least this share of pages (and on 3+ pages).
_REPEAT_SHARE = 0.5
_MIN_PAGES_FOR_REPEATS = 3
# Positions are compared in bins of this many points, so tiny offsets still match.
_Y_BIN = 6.0

_PAGE_NUMBER = re.compile(
    r"^(?:page\s*)?\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?$|^[-–—]\s*\d{1,4}\s*[-–—]$", re.I
)
_ENDS_SENTENCE = re.compile(r"[.?!:]['\")\]]*$")
_TERMINAL_PUNCTUATION = re.compile(r"[.?!:;,]['\")\]]*$")
_CLOSES_SENTENCE = re.compile(r"[.?!:;]['\")\]]*$")
_STARTS_WITH_LABEL = re.compile(r"^[A-Z][A-Za-z.'&\- ]{1,60}(?:\s[–-]\s[^:]{1,50})?:(?:\s|$)")
_LABEL_ONLY = re.compile(r"^[A-Z][A-Za-z.'&\-]*(?:\s+[A-Za-z.'&\-–]+){0,5}\s*:$")
_CONNECTOR_WORDS = {"of", "and", "&", "the", "for", "-", "–", "de", "da", "van", "von"}

# A broken font maps the "ff" ligature to U+01AF ("Ư"). Every case in the TCS transcript
# fits: "OƯicer" = Officer, "eƯiciency" = efficiency, "diƯerent" = different, "oƯ" = off.
_BROKEN_FF = re.compile(r"(?<=[A-Za-z])\u01af|\u01af(?=[a-z])")
_CHARACTER_FIXES = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "­": "",  # soft hyphen: only marks where a word *may* break
        "​": "",  # zero-width characters
        "‌": "",
        "‍": "",
        "﻿": "",
        "": "•",  # private-use bullet from the Symbol font
    }
)

# Endings that are clearly the tail of a word split across lines ("manage-" + "ment").
# Anything else after a line-end hyphen is treated as a real compound ("year-" + "on-year",
# "non-" + "performing"), because these Word-exported PDFs are not auto-hyphenated.
_WORD_ENDINGS = frozenset(
    [
        "ment",
        "ments",
        "tion",
        "tions",
        "sion",
        "sions",
        "ation",
        "ations",
        "ing",
        "ings",
        "ness",
        "ity",
        "ities",
        "ance",
        "ances",
        "ence",
        "ences",
        "able",
        "ible",
        "ally",
        "ive",
        "ives",
        "ure",
        "ures",
        "ise",
        "ize",
        "ised",
        "ized",
        "ising",
        "izing",
        "ous",
        "ful",
        "less",
        "ship",
        "ated",
        "ately",
    ]
)


@dataclass
class CleanResult:
    paragraphs: list[str]
    removed_lines: int = 0
    warnings: list[str] = field(default_factory=list)


def normalise_text(text: str) -> str:
    """Unicode clean-up of one line; no words are added, removed or reordered."""
    text = unicodedata.normalize("NFKC", text)  # ligatures, non-breaking spaces, "…" -> "..."
    text = _BROKEN_FF.sub("ff", text)
    text = text.translate(_CHARACTER_FIXES)
    return " ".join(text.split())


def clean_pages(pages: list[PageText]) -> CleanResult:
    repeated = find_repeated_edge_lines(pages)
    result = CleanResult(paragraphs=[])
    for page in pages:
        kept: list[Line] = []
        for line in page.lines:
            if _in_edge_zone(line, page) and (
                _edge_key(line) in repeated or _PAGE_NUMBER.match(line.text.strip())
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


def find_repeated_edge_lines(pages: list[PageText]) -> set[tuple[str, int]]:
    """(normalised text, position bin) of lines that repeat near the top/bottom of many pages."""
    if len(pages) < _MIN_PAGES_FOR_REPEATS:
        return set()
    counts: Counter[tuple[str, int]] = Counter()
    for page in pages:
        keys = {_edge_key(line) for line in page.lines if _in_edge_zone(line, page)}
        counts.update(key for key in keys if key[0])
    needed = max(_MIN_PAGES_FOR_REPEATS, math.ceil(_REPEAT_SHARE * len(pages)))
    return {key for key, count in counts.items() if count >= needed}


def _edge_key(line: Line) -> tuple[str, int]:
    # Digits are dropped so "Page 3 of 25" and "Page 4 of 25" are the same header.
    text = re.sub(r"\d+", "", normalise_text(line.text).lower())
    return " ".join(text.split()), round(line.y0 / _Y_BIN)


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
