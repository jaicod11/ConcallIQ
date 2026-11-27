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
  2. every number in the item's own words (text, question and answer, segment and notes, a key
     metric's name, value and context) must appear in that item's evidence quotes, else the
     item is dropped: a number from elsewhere in the call is a number attached to the wrong
     thing. "1,234" = "1234", "12.50%" = "12.5", "₹1,234 crore", "40 bps", "1.2 lakh" all
     compare by their numeric value.
  3. key terms (KEY_TERMS in config, e.g. NIM, CASA, margin, guidance) used in the item's own
     words must be used by its quotes too, else flagged: a paraphrase may only restate its
     quotes, not add terms (or causes) they don't contain.
  4. a key metric's (or segment's) name must be backed by its quotes (every content word, or a
     synonym from the key terms), else flagged: "September'26 annual growth is about 11.2%"
     does not say *what* grew.
  5. a fact (key metric, guidance, management commentary) needs a quote from someone other
     than a questioner: if every quote is in an analyst's / journalist's turn (the speaker
     parsing's role), it is dropped. HDFC Bank's "margins 3.32" came only from analyst Kunal
     Shah's question; management never stated it. As a question it may stay in notable_qa.
Flags are written onto the kept item (`flags`) and shown with a marker in the Markdown.
TL;DR lines: each must cite (`based_on`) at least one kept item, and its numbers must appear in
what those items state as fact: their own words and the quotes not spoken by a questioner (for
a Q&A item, only the answer). Otherwise it is dropped; citing some dropped items too -> flagged.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from rapidfuzz import fuzz

from concalliq.models import (
    ConcallSummary,
    Evidence,
    KeyMetric,
    NotableQA,
    SegmentNote,
    SpeakerRole,
    SummaryPoint,
    Turn,
    VerificationIssue,
    VerificationStats,
)
from concalliq.summarize.schema import SECTIONS
from concalliq.textnorm import normalise_for_matching

Item = SummaryPoint | SegmentNote | KeyMetric | NotableQA

MIN_QUOTE_WORDS = 3
# Sections that state facts for the company: they need a quote from someone other than a
# questioner (rule 5). Risks may come from an analyst; a Q&A item is a question by design.
FACT_SECTIONS = frozenset({"key_metrics", "guidance", "management_commentary"})
# A number: digits with optional thousands separators (Indian "1,23,456" too) and decimals.
# Not preceded by a letter, so "FY27", "Q2" and "H1" are labels, not numbers. A dot before it is
# fine unless it follows a digit (a decimal's tail): Bharti Airtel writes "Rs.60,900 Crores".
_NUMBER = re.compile(r"(?<![A-Za-z0-9])(?<![0-9]\.)\d+(?:,\d+)*(?:\.\d+)?")
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|…)\s*")
# A currency code written against the number ("INR1,61,000", "USD455" in Sun Pharma's call,
# "INR26" in Infosys's): split it off first, or _NUMBER (which skips digits glued to letters,
# so "Q2" / "FY27" stay labels) would read only the digits after the comma: 61,000.
_CURRENCY_PREFIX = re.compile(r"(?<![A-Za-z])(INR|USD|EUR|GBP|JPY|CNY|Rs)(?=\d)", re.IGNORECASE)
_EDGE = 20  # characters added on each side of a fuzzy match before comparing its numbers
_SHORT_YEAR = re.compile(
    r"\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*)\s*['’]\s*(\d{2})\b"
)
_WORD = re.compile(r"[a-z0-9&]+")
# Words that say nothing about *which* metric it is: a label like "Deposit growth YoY" is
# backed by a quote that says "deposits". Not checked in metric names.
_GENERIC_LABEL_WORDS = frozenset(
    # A word list reads better as text than as 60 quoted strings.
    """a an and as at by for from in of on or per the to vs with
    growth grew rate ratio share level total overall value number amount change increase
    decrease decline year years yoy qoq quarter quarterly annual annualised annualized
    sequential sequentially percent percentage basis points bps period current reported
    q1 q2 q3 q4 h1 h2 fy""".split()  # noqa: SIM905
)


@dataclass
class _Source:
    """The transcript, prepared once for many lookups."""

    text: str
    numbers: set[Decimal]
    # (speaker, role, normalised text) of every turn
    turns: list[tuple[str, SpeakerRole, str]] = field(default_factory=list)
    terms: list["_Term"] = field(default_factory=list)


@dataclass(frozen=True)
class _Term:
    """A key term and its synonyms ("NIM|net interest margin"), as patterns."""

    name: str  # the first synonym, used in messages
    patterns: tuple[re.Pattern[str], ...]

    @classmethod
    def parse(cls, spec: str) -> "_Term":
        synonyms = [s.strip() for s in spec.split("|") if s.strip()]
        # At a word start, optional plural "s", then not followed by another letter:
        # "margin" matches "margins" but not "marginal".
        return cls(
            name=synonyms[0],
            patterns=tuple(
                re.compile(rf"(?<![a-z0-9]){re.escape(s.lower())}s?(?![a-z0-9])") for s in synonyms
            ),
        )

    def used_in(self, text: str) -> bool:
        return any(p.search(text) for p in self.patterns)


def verify_summary(
    summary: ConcallSummary,
    *,
    transcript_text: str,
    turns: list[Turn],
    min_score: int = 92,
    key_terms: Sequence[str] = (),
) -> tuple[ConcallSummary, VerificationStats]:
    """Return the summary with unsupported items removed (and flags on kept items that are only
    partly backed), plus what was kept/dropped/flagged."""
    source = _Source(
        text=normalise_for_matching(transcript_text),
        numbers=numbers_in(transcript_text),
        turns=[(t.speaker, t.role, normalise_for_matching(t.text)) for t in turns],
        terms=[_Term.parse(spec) for spec in key_terms if spec.strip()],
    )
    stats = VerificationStats()
    kept_by_id: dict[str, str] = {}  # id -> all text of the kept item (for TL;DR checks)
    verified: dict[str, list] = {}

    for section in SECTIONS:
        kept_items = []
        for item in getattr(summary, section):
            label = _label(item)
            problem, flags = _check_item(item, source, min_score)
            if problem is None and section in FACT_SECTIONS:
                problem = _only_questioners(item, source)
            if problem:
                stats.dropped_items.append(
                    VerificationIssue(section=section, item=label, reason=problem)
                )
                continue
            for flag in flags:
                stats.flagged_items.append(
                    VerificationIssue(section=section, item=label, reason=flag)
                )
            kept_items.append(item.model_copy(update={"flags": flags}))
            if item.id:
                kept_by_id[item.id] = _fact_text(item, source)
        verified[section] = kept_items

    kept_tldr = []
    for line in summary.tldr:
        cited = [kept_by_id[i] for i in line.based_on if kept_by_id.get(i)]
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
        flags = []
        if len(cited) < len(line.based_on):
            flags.append("cites some items that were dropped")
        for flag in flags:
            stats.flagged_items.append(
                VerificationIssue(section="tldr", item=line.text, reason=flag)
            )
        kept_tldr.append(line.model_copy(update={"flags": flags}))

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

    evidence_text = " ".join(e.quote for e in item.evidence)
    claim = _claim_text(item)
    not_in_evidence = numbers_in(claim) - numbers_in(evidence_text)
    if not_in_evidence:
        nowhere = not_in_evidence - source.numbers
        where = "nor anywhere in the transcript" if nowhere else "(only elsewhere in the call)"
        return f"number(s) {_fmt(not_in_evidence)} not in its evidence quotes {where}", []

    evidence_lower = normalise_for_matching(evidence_text)
    claim_lower = normalise_for_matching(claim)
    missing_terms = [
        term.name
        for term in source.terms
        if term.used_in(claim_lower) and not term.used_in(evidence_lower)
    ]
    if missing_terms:
        flags.append(f"term(s) {', '.join(missing_terms)} not in its evidence")
    label_kind, label = _label_of(item)
    if label:
        unbacked = _unbacked_label_words(label, evidence_lower, source.terms)
        if unbacked:
            flags.append(
                f"{label_kind} name {label!r} not backed by its evidence ({', '.join(unbacked)})"
            )
    return None, flags


def _label_of(item: Item) -> tuple[str, str]:
    """What the item says it is about (a metric or segment name), which its quotes must name."""
    if isinstance(item, KeyMetric):
        return "metric", item.metric
    if isinstance(item, SegmentNote):
        return "segment", item.segment
    return "", ""


def _unbacked_label_words(label: str, evidence: str, terms: list[_Term]) -> list[str]:
    """Words of a metric's / segment's name its evidence doesn't contain. Key terms are left to
    the key-term check (so "TCV" is flagged once, and "Gross NPA" is backed by "GNPA");
    generic words like "growth" or "YoY" are ignored."""
    label = normalise_for_matching(label)
    for term in terms:
        for pattern in term.patterns:
            label = pattern.sub(" ", label)
    evidence_words = set(_WORD.findall(evidence))
    unbacked = []
    for word in _WORD.findall(label):
        if word in _GENERIC_LABEL_WORDS or word.isdigit():
            continue
        if not evidence_words & {word, f"{word}s", f"{word}es", word.removesuffix("s")}:
            unbacked.append(word)  # (singular and plural count as the same word)
    return unbacked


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
    turn = _turn_of(quote, source)
    return turn[0] if turn else None


def _turn_of(quote: str, source: _Source) -> tuple[str, SpeakerRole, str] | None:
    """The turn a quote was said in: the first whose text contains it word for word."""
    parts = [p for p in _ELLIPSIS.split(normalise_for_matching(quote).strip(" \"'")) if p]
    if not parts:
        return None
    for turn in source.turns:
        if parts[0] in turn[2]:
            return turn
    return None


def _by_questioner(quote: str, source: _Source) -> bool:
    """Said in an analyst's / journalist's turn. A quote that can't be placed in one turn
    (fuzzy match) doesn't count as a questioner's: only what can be shown is dropped."""
    turn = _turn_of(quote, source)
    return turn is not None and turn[1] is SpeakerRole.ANALYST


def _only_questioners(item: Item, source: _Source) -> str | None:
    """Reason to drop a fact that only questioners said, or None."""
    if not item.evidence or not all(_by_questioner(e.quote, source) for e in item.evidence):
        return None
    names = sorted({turn[0] for e in item.evidence if (turn := _turn_of(e.quote, source))})
    return f"only said by a questioner ({', '.join(names)}), not by the company"


def _fact_text(item: Item, source: _Source) -> str:
    """What a TL;DR line may take from a kept item as fact: its own words (for a Q&A item,
    only the answer) and the quotes not spoken by a questioner. "" if only questioners spoke."""
    said = [e.quote for e in item.evidence if not _by_questioner(e.quote, source)]
    if not said:
        return ""
    own = item.answer if isinstance(item, NotableQA) else _claim_text(item)
    return " ".join([own, getattr(item, "metric", ""), getattr(item, "period", ""), *said])


def _same_person(claimed: str, actual: str) -> bool:
    return fuzz.token_set_ratio(claimed.lower(), actual.lower()) >= 85


def numbers_in(text: str) -> set[Decimal]:
    """Numeric values in text, compared by value: '1,234' == '1234', '12.50' == '12.5'.

    A month with a short year ("September'26", "Mar '27") counts as the full year, because
    speakers say '26 and the model writes 2026 (seen in the HDFC Bank call). A currency code
    glued to the number ("INR1,61,000") is read as the whole number.
    """
    text = _SHORT_YEAR.sub(r"\1 20\2", text)
    text = _CURRENCY_PREFIX.sub(r"\1 ", text)
    values = set()
    for match in _NUMBER.finditer(text):
        if _is_label_suffix(text[match.end() : match.end() + 2]):
            continue  # "5G", "4G", "2W": a name, not a quantity
        try:
            values.add(Decimal(match.group().replace(",", "")).normalize())
        except InvalidOperation:
            continue
    return values


def _is_label_suffix(after: str) -> bool:
    """A single capital letter right after the digits, ending the word ("5G users"); "100MW"
    and "1.5x" are still quantities."""
    return bool(after) and after[0].isupper() and not after[1:2].isalpha()


def _claim_text(item: Item) -> str:
    """Everything an item says in its own words (not its evidence quotes, nor the period,
    which is a label like "Q2 FY27")."""
    if isinstance(item, KeyMetric):
        return f"{item.metric} {item.value} {item.context}"
    if isinstance(item, NotableQA):
        return f"{item.question} {item.answer}"
    if isinstance(item, SegmentNote):
        return f"{item.segment} {item.notes}"
    return item.text


def _label(item: Item) -> str:
    for name in ("text", "metric", "segment", "question"):
        value = getattr(item, name, None)
        if value:
            return value[:120]
    return "?"


def _fmt(numbers: set[Decimal]) -> str:
    return ", ".join(sorted(format(n, "f") for n in numbers))
