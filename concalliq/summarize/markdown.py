"""Render a verified ConcallSummary as analyst-friendly Markdown.

Only the verified JSON is rendered, so the Markdown can never contain an item that failed the
grounding check. Every item shows its evidence quote, so a reader can check it. Items the check
kept but flagged (e.g. a term its quote doesn't use) carry a ⚠ marker with the reason.
"""

import re

from concalliq.models import (
    CallSession,
    ConcallSummary,
    Evidence,
    KeyMetric,
    NotableQA,
    SegmentNote,
    SummaryPoint,
)


def render_markdown(summary: ConcallSummary) -> str:
    sections = [
        _title(summary),
        _tldr(summary),
        _points("Management commentary", summary.management_commentary),
        _points("Guidance", summary.guidance),
        _segments(summary.segment_performance),
        _metrics(summary.key_metrics),
        _qa(summary.notable_qa),
        _points("Risks", summary.risks),
        _tone(summary),
        _sources(summary),
        _footer(summary),
    ]
    return "\n\n".join(section for section in sections if section) + "\n"


def _title(summary: ConcallSummary) -> str:
    quarter = summary.quarter or "earnings call"
    facts = [f"**Call date:** {summary.call_date:%d %b %Y}" if summary.call_date else ""]
    if summary.nse_symbol:
        facts.append(f"**NSE:** {summary.nse_symbol}")
    if summary.scrip_code:
        facts.append(f"**BSE:** {summary.scrip_code}")
    if summary.tone:
        facts.append(f"**Tone:** {summary.tone.label} ({summary.tone.score:+.1f})")
    return f"# {summary.company} — {quarter} earnings call\n\n" + " · ".join(f for f in facts if f)


FLAG_MARKER = "⚠"


def _flag(flags: list[str]) -> str:
    """' ⚠ *(check: reason; reason)*' after a flagged item; nothing for a clean one."""
    return f" {FLAG_MARKER} *(check: {'; '.join(flags)})*" if flags else ""


def _tldr(summary: ConcallSummary) -> str:
    if not summary.tldr:
        return ""
    return "## TL;DR\n\n" + "\n".join(f"- {line.text}{_flag(line.flags)}" for line in summary.tldr)


def _quotes(evidence: list[Evidence], indent: str = "  ") -> str:
    lines = []
    for item in evidence:
        who = f" — {item.speaker}" if item.speaker else ""
        lines.append(f'{indent}> "{item.quote}"{who}')
    return "\n".join(lines)


def _points(title: str, points: list[SummaryPoint]) -> str:
    if not points:
        return ""
    body = "\n".join(f"- {p.text}{_flag(p.flags)}\n{_quotes(p.evidence)}" for p in points)
    return f"## {title}\n\n{body}"


def _segments(segments: list[SegmentNote]) -> str:
    if not segments:
        return ""
    body = "\n".join(
        f"- **{s.segment}:** {s.notes}{_flag(s.flags)}\n{_quotes(s.evidence)}" for s in segments
    )
    return f"## Segment performance\n\n{body}"


def _metrics(metrics: list[KeyMetric]) -> str:
    if not metrics:
        return ""
    rows = ["| Metric | Value | Period | Context |", "|---|---|---|---|"]
    for m in metrics:
        marker = f" {FLAG_MARKER}" if m.flags else ""
        rows.append(
            f"| {_cell(m.metric)}{marker} | {_cell(_value(m))} | {_cell(m.period) or '—'} | "
            f"{_cell(m.context) or '—'} |"
        )
    evidence = "\n".join(
        f"- **{m.metric}**{_flag(m.flags)}\n{_quotes(m.evidence)}" for m in metrics
    )
    return (
        "## Key metrics\n\n"
        + "\n".join(rows)
        + "\n\n<details><summary>Evidence</summary>\n\n"
        + evidence
        + "\n\n</details>"
    )


def _qa(items: list[NotableQA]) -> str:
    if not items:
        return ""
    blocks = []
    for item in items:
        where = " (media call)" if item.session is CallSession.MEDIA_CALL else ""
        asker = f" — {item.asked_by}{where}" if item.asked_by else where
        blocks.append(
            f"**Q{asker}:** {item.question}\n\n**A:** {item.answer}{_flag(item.flags)}\n\n"
            + _quotes(item.evidence, indent="")
        )
    return "## Notable Q&A\n\n" + "\n\n---\n\n".join(blocks)


def _tone(summary: ConcallSummary) -> str:
    if not summary.tone:
        return ""
    tone = summary.tone
    scale = f"({tone.score:+.1f} on a −1 to +1 scale)"
    return f"## Tone\n\n**{tone.label.capitalize()}** {scale}. {tone.rationale}"


def _sources(summary: ConcallSummary) -> str:
    if not summary.sources:
        return ""
    lines = []
    for source in summary.sources:
        where = source.exchange.value if source.exchange else "Company website"
        note = f" ({source.note})" if source.note else ""
        filing = f" · filing #{source.filing_id}" if source.filing_id else ""
        lines.append(f"- {where}{filing}{note}: {source.url or 'no URL'}")
    return "## Sources\n\n" + "\n".join(lines)


def _footer(summary: ConcallSummary) -> str:
    meta = summary.meta
    check = meta.verification
    return (
        "---\n\n"
        f"*AI-generated summary ({_models(summary)}, prompt {meta.prompt_version}; "
        f"{meta.chunk_count} chunks, {_calls(summary)}). Every item is backed by a "
        "verbatim quote that a program checked against the transcript; items that could not be "
        f"verified were removed ({check.kept} kept, {check.dropped} dropped, {check.flagged} "
        f"flagged; {FLAG_MARKER} marks an item only partly backed by its quote). Check "
        "important figures against the source filing.*"
    )


def _models(summary: ConcallSummary) -> str:
    """The model(s) that wrote the summary; a fallback model is called out, not hidden."""
    meta = summary.meta
    used = meta.models_used or [meta.model]
    if used == [meta.primary_model]:
        return meta.primary_model
    return f"{', '.join(used)}: fallback because {meta.primary_model} was unavailable"


# Short units and the words speakers use for them.
# Spellings of the same unit, so "44 basis points" already says "bps" and "Rs 90,000 crores"
# already says "₹ crore". The frontend (frontend/src/format.ts) uses the same table.
_UNIT_PHRASES = (("basis points", "bps"), ("basis point", "bps"), ("per cent", "%"))
_UNIT_ALIASES = {
    "bp": "bps",
    "percent": "%",
    "pct": "%",
    "crores": "crore",
    "cr": "crore",
    "lakhs": "lakh",
    "lac": "lakh",
    "lacs": "lakh",
    "mn": "million",
    "millions": "million",
    "bn": "billion",
    "billions": "billion",
    "rs": "₹",
    "inr": "₹",
    "rupee": "₹",
    "rupees": "₹",
    "usd": "$",
    "us": "$",
}
_UNIT_TOKEN = re.compile(r"[a-z]+|[%₹$]")


def _unit_tokens(text: str) -> set[str]:
    text = text.lower()
    for phrase, token in _UNIT_PHRASES:
        text = text.replace(phrase, f" {token} ")
    return {_UNIT_ALIASES.get(token, token) for token in _UNIT_TOKEN.findall(text)}


def value_with_unit(value: str, unit: str) -> str:
    """The value, followed by whatever part of the unit it doesn't already say.

    "44 basis points" + "bps" -> "44 basis points"; "1.74" + "%" -> "1.74%" (no space before %);
    "INR8.3" + "INR per share" -> "INR8.3 per share"; "5.2" + "$ bn" -> "5.2 $ bn". Without
    the unit, "Large deal TCV 5.2" would hide that it is $ bn (seen with Infosys).
    """
    said = _unit_tokens(value)
    if _unit_tokens(unit) <= said:  # the whole unit ("basis points" = bps) is already there
        return value
    missing = [word for word in unit.split() if not _unit_tokens(word) <= said]
    if not missing:
        return value
    suffix = " ".join(missing)
    return f"{value}{suffix}" if suffix == "%" else f"{value} {suffix}"


def _value(metric: KeyMetric) -> str:
    return value_with_unit(metric.value, metric.unit or "")


def _calls(summary: ConcallSummary) -> str:
    """LLM answers the summary is built from; a re-run served from the cache says so."""
    meta = summary.meta
    total = meta.llm_calls + meta.cached_calls
    return f"{total} LLM calls" + (f", {meta.cached_calls} from cache" if meta.cached_calls else "")


def _cell(text: str) -> str:
    """Table cells can't contain raw pipes or line breaks."""
    return text.replace("|", "\\|").replace("\n", " ").strip()
