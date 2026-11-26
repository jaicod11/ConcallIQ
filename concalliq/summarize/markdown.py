"""Render a verified ConcallSummary as analyst-friendly Markdown.

Only the verified JSON is rendered, so the Markdown can never contain an item that failed the
grounding check. Every item shows its evidence quote, so a reader can check it.
"""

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


def _tldr(summary: ConcallSummary) -> str:
    if not summary.tldr:
        return ""
    return "## TL;DR\n\n" + "\n".join(f"- {line.text}" for line in summary.tldr)


def _quotes(evidence: list[Evidence], indent: str = "  ") -> str:
    lines = []
    for item in evidence:
        who = f" — {item.speaker}" if item.speaker else ""
        lines.append(f'{indent}> "{item.quote}"{who}')
    return "\n".join(lines)


def _points(title: str, points: list[SummaryPoint]) -> str:
    if not points:
        return ""
    body = "\n".join(f"- {p.text}\n{_quotes(p.evidence)}" for p in points)
    return f"## {title}\n\n{body}"


def _segments(segments: list[SegmentNote]) -> str:
    if not segments:
        return ""
    body = "\n".join(f"- **{s.segment}:** {s.notes}\n{_quotes(s.evidence)}" for s in segments)
    return f"## Segment performance\n\n{body}"


def _metrics(metrics: list[KeyMetric]) -> str:
    if not metrics:
        return ""
    rows = ["| Metric | Value | Period | Context |", "|---|---|---|---|"]
    for m in metrics:
        rows.append(
            f"| {_cell(m.metric)} | {_cell(m.value)} | {_cell(m.period) or '—'} | "
            f"{_cell(m.context) or '—'} |"
        )
    evidence = "\n".join(f"- **{m.metric}**\n{_quotes(m.evidence)}" for m in metrics)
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
            f"**Q{asker}:** {item.question}\n\n**A:** {item.answer}\n\n"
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
        f"*AI-generated summary ({meta.model}, prompt {meta.prompt_version}; "
        f"{meta.chunk_count} chunks, {meta.llm_calls} LLM calls). Every item is backed by a "
        "verbatim quote that a program checked against the transcript; items that could not be "
        f"verified were removed ({check.kept} kept, {check.dropped} dropped, {check.flagged} "
        "flagged). Check important figures against the source filing.*"
    )


def _cell(text: str) -> str:
    """Table cells can't contain raw pipes or line breaks."""
    return text.replace("|", "\\|").replace("\n", " ").strip()
