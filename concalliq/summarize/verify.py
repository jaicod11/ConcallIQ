"""Grounding check, in code (not by the LLM): every claim must be traceable to the transcript.

Checked against the same cleaned text that is saved in data/text/ (ExtractedTranscript.text),
normalised the same way (concalliq/textnorm.py), so a quote copied from the prompt matches.

For every item in every section:
  1. each evidence quote must be found in the transcript: exactly, or with rapidfuzz
     partial_ratio >= `min_score` (then the item is flagged "fuzzy match"). Not found -> dropped.
     A fuzzy match forgives punctuation and small slips, never a number: a number in the quote
     that is not in the transcript passage it matched -> dropped (a 99% match can hide 21.8%
     written for 18.8%).
     Quotes shorter than 3 words prove nothing -> dropped. An item without evidence -> dropped.
     A quote found in a different speaker's turn than claimed -> flagged.
  2. every number in the item (a key metric's value, or the item's text) must appear in its
     evidence quotes. Found only elsewhere in the transcript -> flagged. Nowhere -> dropped.
     "1,234" = "1234", "12.50%" = "12.5", "₹1,234 crore", "40 bps", "1.2 lakh" all compare by
     their numeric value.
TL;DR lines: each must cite (`based_on`) at least one kept item, and its numbers must appear in
those items. Otherwise it is dropped; citing some dropped items too -> flagged.
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from rapidfuzz import fuzz

from concalliq.models import (
    ConcallSummary,
    Evidence,
    KeyMetric,
    NotableQA,
    SegmentNote,
    SummaryPoint,
    Turn,
    VerificationIssue,
    VerificationStats,
)
from concalliq.summarize.schema import SECTIONS
from concalliq.textnorm import normalise_for_matching

Item = SummaryPoint | SegmentNote | KeyMetric | NotableQA

MIN_QUOTE_WORDS = 3
# A number: digits with optional thousands separators (Indian "1,23,456" too) and decimals.
# Not preceded by a letter, so "FY27", "Q2" and "H1" are labels, not numbers. A dot before it is
# fine unless it follows a digit (a decimal's tail): Bharti Airtel writes "Rs.60,900 Crores".
_NUMBER = re.compile(r"(?<![A-Za-z0-9])(?<![0-9]\.)\d+(?:,\d+)*(?:\.\d+)?")
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|…)\s*")
_EDGE = 20  # characters added on each side of a fuzzy match before comparing its numbers
_SHORT_YEAR = re.compile(
    r"\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*)\s*['’]\s*(\d{2})\b"
)


@dataclass
class _Source:
    """The transcript, prepared once for many lookups."""

    text: str
    numbers: set[Decimal]
    turns: list[tuple[str, str]] = field(default_factory=list)  # (speaker, normalised text)


def verify_summary(
    summary: ConcallSummary, *, transcript_text: str, turns: list[Turn], min_score: int = 92
) -> tuple[ConcallSummary, VerificationStats]:
    """Return the summary with unsupported items removed, and what was kept/dropped/flagged."""
    source = _Source(
        text=normalise_for_matching(transcript_text),
        numbers=numbers_in(transcript_text),
        turns=[(t.speaker, normalise_for_matching(t.text)) for t in turns],
    )
    stats = VerificationStats()
    kept_by_id: dict[str, str] = {}  # id -> all text of the kept item (for TL;DR checks)
    verified: dict[str, list] = {}

    for section in SECTIONS:
        kept_items = []
        for item in getattr(summary, section):
            label = _label(item)
            problem, flags = _check_item(item, source, min_score)
            if problem:
                stats.dropped_items.append(
                    VerificationIssue(section=section, item=label, reason=problem)
                )
                continue
            for flag in flags:
                stats.flagged_items.append(
                    VerificationIssue(section=section, item=label, reason=flag)
                )
            kept_items.append(item)
            if item.id:
                kept_by_id[item.id] = _all_text(item)
        verified[section] = kept_items

    kept_tldr = []
    for line in summary.tldr:
        cited = [kept_by_id[i] for i in line.based_on if i in kept_by_id]
        if not cited:
            reason = "TL;DR line not traced to any kept item"
            stats.dropped_items.append(
                VerificationIssue(section="tldr", item=line.text, reason=reason)
            )
            continue
        missing = numbers_in(line.text) - numbers_in(" ".join(cited))
        if missing:
            reason = f"TL;DR number(s) {_fmt(missing)} not in the items it cites"
            stats.dropped_items.append(
                VerificationIssue(section="tldr", item=line.text, reason=reason)
            )
            continue
        if len(cited) < len(line.based_on):
            reason = "cites some items that were dropped"
            stats.flagged_items.append(
                VerificationIssue(section="tldr", item=line.text, reason=reason)
            )
        kept_tldr.append(line)

    stats.kept = sum(len(items) for items in verified.values()) + len(kept_tldr)
    stats.dropped = len(stats.dropped_items)
    stats.flagged = len(stats.flagged_items)
    return summary.model_copy(update={**verified, "tldr": kept_tldr}), stats


def _check_item(item: Item, source: _Source, min_score: int) -> tuple[str | None, list[str]]:
    """(reason to drop, or None; list of flags)."""
    if not item.evidence:
        return "no evidence quote", []
    flags: list[str] = []
    for evidence in item.evidence:
        problem, quote_flags = _check_quote(evidence, source, min_score)
        if problem:
            return problem, []
        flags.extend(quote_flags)

    evidence_numbers = numbers_in(" ".join(e.quote for e in item.evidence))
    claimed = numbers_in(_claim_text(item))
    not_in_evidence = claimed - evidence_numbers
    nowhere = not_in_evidence - source.numbers
    if nowhere:
        return f"number(s) {_fmt(nowhere)} not found anywhere in the transcript", []
    if not_in_evidence:
        flags.append(f"number(s) {_fmt(not_in_evidence)} found in the transcript, not in its quote")
    return None, flags


def _check_quote(
    evidence: Evidence, source: _Source, min_score: int
) -> tuple[str | None, list[str]]:
    # An ellipsis means the model skipped words: check each part on its own.
    parts = [p for p in _ELLIPSIS.split(normalise_for_matching(evidence.quote).strip(" \"'")) if p]
    if not parts or sum(len(p.split()) for p in parts) < MIN_QUOTE_WORDS:
        return f"evidence quote too short to verify: {evidence.quote!r}", []
    flags = []
    for part in parts:
        if part in source.text:
            continue
        match = fuzz.partial_ratio_alignment(part, source.text)
        score = match.score if match else 0.0
        if match is None or score < min_score:
            return (
                f"quote not found in transcript (best match {score:.0f}%): {evidence.quote[:80]!r}",
                [],
            )
        # The passage the quote matched, a little wider so a number at its edge isn't cut off.
        passage = source.text[max(0, match.dest_start - _EDGE) : match.dest_end + _EDGE]
        changed = numbers_in(part) - numbers_in(passage)
        if changed:
            return (
                f"quote has number(s) {_fmt(changed)} that the transcript passage doesn't: "
                f"{evidence.quote[:80]!r}",
                [],
            )
        flags.append(f"fuzzy quote match ({score:.0f}%)")
    speaker = _speaker_of(parts[0], source)
    if evidence.speaker and speaker and not _same_person(evidence.speaker, speaker):
        flags.append(f"quote attributed to {evidence.speaker!r} but spoken by {speaker!r}")
    return None, flags


def _speaker_of(quote: str, source: _Source) -> str | None:
    for speaker, text in source.turns:
        if quote in text:
            return speaker
    return None


def _same_person(claimed: str, actual: str) -> bool:
    return fuzz.token_set_ratio(claimed.lower(), actual.lower()) >= 85


def numbers_in(text: str) -> set[Decimal]:
    """Numeric values in text, compared by value: '1,234' == '1234', '12.50' == '12.5'.

    A month with a short year ("September'26", "Mar '27") counts as the full year, because
    speakers say '26 and the model writes 2026 (seen in the HDFC Bank call).
    """
    text = _SHORT_YEAR.sub(r"\1 20\2", text)
    values = set()
    for match in _NUMBER.findall(text):
        try:
            values.add(Decimal(match.replace(",", "")).normalize())
        except InvalidOperation:
            continue
    return values


def _claim_text(item: Item) -> str:
    """The parts of an item that make factual claims (not the evidence itself)."""
    if hasattr(item, "value"):
        return f"{item.value} {item.context}"
    if hasattr(item, "question"):
        return item.answer
    if hasattr(item, "segment"):
        return item.notes
    return item.text


def _all_text(item: Item) -> str:
    return " ".join(
        [_claim_text(item), getattr(item, "metric", ""), getattr(item, "period", "")]
        + [e.quote for e in item.evidence]
    )


def _label(item: Item) -> str:
    for name in ("text", "metric", "segment", "question"):
        value = getattr(item, name, None)
        if value:
            return value[:120]
    return "?"


def _fmt(numbers: set[Decimal]) -> str:
    return ", ".join(sorted(format(n, "f") for n in numbers))
