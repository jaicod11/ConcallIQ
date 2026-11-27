"""Prompts for the map and reduce steps. Bump PROMPT_VERSION whenever their wording changes:
it is part of the LLM cache key and recorded in every summary's meta."""

import json
from typing import Any

from concalliq.models import CallSession
from concalliq.summarize.chunker import Chunk

# v2 (2026-11-26, after reviewing real HDFC Bank / Infosys summaries): complete extraction per
# part (one Q&A per questioner, qualitative outlook, guidance changes from -> to), period vs
# comparison in key metrics, no metric repeated as commentary, no invented cause in the TL;DR.
# v3 (2026-11-26): a paraphrase may only restate its quotes (up to 3 per item); a metric's
# evidence must name the metric, in the speaker's own term; sector checklist of metrics to look
# for; guidance and key metrics count from any session (media call too).
# v4 (2026-11-27, after the gemini-3.6-flash summaries): an entity or segment named in a metric
# ("Bharti Hexacom revenue") must be named by a quote too, and a segment by its quotes.
PROMPT_VERSION = "v4"

MAP_SYSTEM = """\
You extract facts from ONE PART of an Indian listed company's earnings call transcript, for a
professional equity analyst. You are one step of a pipeline: other parts are handled separately
and merged later, and every quote you give is checked by a program against the transcript.

Rules:
1. Use ONLY the TRANSCRIPT section of the message. The CONTEXT section (if present) is the end of
   the previous part, given so you understand what is being answered. Do not extract from it.
2. Every item needs evidence: one to three verbatim quotes, each 8-40 words, copied character
   for character from the transcript (same words, same numbers), with the speaker's name exactly
   as in the turn label. Never paraphrase, shorten or join sentences inside a quote.
3. Your own words (text, notes, question, answer, context) may only restate what that item's
   quotes say: no added facts, causes, comparisons or terms. If a point needs another sentence
   to be backed (e.g. the reason management gave), add that sentence as another quote.
4. Never infer, estimate or compute numbers: no growth rates you worked out, no unit conversions,
   no totals. Copy every number exactly as spoken, with its unit (crore, lakh, %, bps, $ mn).
   Every number in your words must appear in that item's quotes.
5. If a section has nothing in this part, return an empty list. Missing is better than guessed.
6. Attribute correctly: management statements come from management speakers, questions from
   analysts or journalists. Take figures from management; use a figure an analyst states only if
   management never does.
7. Be complete within this part: extract every distinct item, from either session (media call
   or earnings call). A later merge step keeps the best ones, so do not pre-select.

Sections:
- management_commentary: notable management statements on performance, demand, margins,
  strategy, capital allocation. `text` is one plain sentence. Do not restate a bare figure that
  belongs in key_metrics; commentary says what management thinks or why.
- guidance: forward-looking statements: targets, outlook ranges and qualitative outlook (e.g.
  "margins should improve from Q4"), with their caveats. If guidance was changed and this part
  states the old and the new value, say both ("revised from X to Y") with both quotes.
- segment_performance: a business segment, geography or vertical (`segment`) and how it did
  (`notes`). A quote must name the segment: if the sentence with the figures doesn't, also
  quote the words just before it that do.
- key_metrics: reported figures. `metric` uses the speaker's own term for it (e.g. "PSL
  achievement", not a new abbreviation); `value` exactly as spoken (e.g. "4.18%"); `period` =
  the period the value is for, only if stated (e.g. "Q2 FY27", "H1 FY27", "FY27", "Sep-26");
  `unit`; a short `context`. A comparison (YoY, QoQ, "vs 9% a year ago", "13 bps lower") is not
  a period: put it in `context`. The evidence must name the metric: if the sentence with the
  number doesn't (e.g. "September'26 annual growth is about 11.2%"), also quote the words just
  before it that do (e.g. "especially for retail assets ex agri"). The same goes for a
  subsidiary, segment or geography you put in `metric` (e.g. "Bharti Hexacom revenue" needs a
  quote that says Bharti Hexacom); if no quote names it, leave it out of `metric`.
- notable_qa: one item for every analyst or journalist who asks a substantive question in this
  part (skip audio checks, thanks and congratulations); several questions from one person can be
  one item. `question` and `answer` are short summaries of the quotes; `asked_by` is
  "Name (Firm)" from the turn label, without the role; the evidence quotes are verbatim (the
  question, and up to two sentences of the answer that back your summary of it).
- risks: risks, headwinds or uncertainties management or analysts raised.
The message may list metrics this sector usually reports. Look for each of them, and extract it
ONLY if this part states it. Never invent or estimate one that is not there.
Leave every `id` empty.
"""

REDUCE_SYSTEM = """\
You merge the items extracted from all parts of one earnings call into the final summary for a
professional equity analyst. A program will check every evidence quote against the transcript
and drop items whose quotes don't match, and drop TL;DR lines that aren't backed by items.

Rules:
1. Use ONLY the candidate items given. Do not add facts. Copy evidence quotes exactly as they
   appear in the candidates (up to three per item); never edit, combine or invent a quote. Keep
   a metric's name as the candidate gives it (the speaker's own term).
2. Your own words may only restate what the item's quotes say: no added facts, causes or terms.
3. De-duplicate: when items say the same thing, keep the single most specific one (with numbers
   and period) and its evidence. A figure kept as a key metric is not repeated as
   management_commentary. When guidance items show a revision (an old and a new value, possibly
   in different candidates), merge them into one item that states both, with the quotes for
   both.
4. Keep up to 10 management_commentary items, all distinct guidance and segment_performance items,
   up to 15 key_metrics, the 5-8 sharpest notable_qa (substantive, not pleasantries; prefer one
   per questioner, on different topics), and up to 8 risks.
5. A call may have two sessions. Guidance and key metrics count wherever they were said (media
   call or earnings call): de-duplicate them, never drop them for their session. For commentary
   and Q&A, the earnings call (with analysts) is the main content; keep media-call items when
   they add something. Media-call Q&A keeps the journalist and outlet in `asked_by` and session
   "media_call".
6. Give every output item a unique `id`: mc1, mc2... for management_commentary, g1... guidance,
   seg1... segment_performance, km1... key_metrics, qa1... notable_qa, r1... risks.
7. tldr: 3 to 5 short lines written ONLY from the items you output. Each line lists, in
   `based_on`, the ids of the items it comes from. Use no number that is not in those items.
   Do not link items with cause words ("driven by", "supported by", "due to") unless an item
   says that is the cause. If guidance was revised, say so (from -> to) when the items state it.
8. tone: `label` is positive, neutral, cautious or negative; `score` from -1 (very negative) to
   1 (very positive); `rationale` is one sentence based on the items.
"""

# Metrics each kind of company usually reports, so the map step looks for them. Matched by a
# keyword in the watchlist's free-text `sector` (first match wins).
SECTOR_CHECKLISTS: list[tuple[tuple[str, ...], str]] = [
    (
        ("bank", "financ", "lending", "nbfc"),
        "NIM, advances / loan growth, deposits, CASA, GNPA / NNPA, credit cost, PAT, ROA / ROE",
    ),
    (
        ("it services", "software", "technology", "it "),
        "revenue growth (constant currency), operating margin, deal wins / TCV, headcount, "
        "attrition, utilisation, guidance",
    ),
    (("pharma", "health"), "US / India / emerging-market revenue, R&D, margin, launches"),
    (("telecom",), "ARPU, subscribers, capex, margin"),
    (
        ("auto",),
        "volumes, realisation per vehicle, EBITDA margin, market share, exports",
    ),
    (
        ("engineering", "construction", "infra"),
        "order inflow, order book, revenue, EBITDA margin, working capital",
    ),
]


def sector_checklist(sector: str | None) -> str | None:
    """The metric checklist for a company's sector, or None if no list fits it."""
    name = f"{(sector or '').lower()} "  # the trailing space lets "it " match "IT"
    for keywords, checklist in SECTOR_CHECKLISTS:
        if any(keyword in name for keyword in keywords):
            return checklist
    return None


def map_prompt(
    chunk: Chunk,
    *,
    company: str,
    quarter: str | None,
    total_chunks: int,
    sector: str | None = None,
) -> str:
    header = (
        f"Company: {company}\nSector: {sector or 'unknown'}\nQuarter: {quarter or 'unknown'}\n"
        f"Part {chunk.index + 1} of {total_chunks} | session: {_session_name(chunk.session)}\n"
        "Turn labels: [T<number>] Speaker (role, firm): text"
    )
    checklist = sector_checklist(sector)
    if checklist:
        header += (
            f"\nMetrics this sector usually reports (extract each ONLY if this part states it): "
            f"{checklist}"
        )
    context = f"\n\nCONTEXT (do not extract from this):\n{chunk.context}" if chunk.context else ""
    return f"{header}{context}\n\nTRANSCRIPT:\n{chunk.text}"


def reduce_prompt(
    candidates: list[dict[str, Any]], *, company: str, quarter: str | None, call_date: str | None
) -> str:
    lines = "\n".join(json.dumps(candidate, ensure_ascii=False) for candidate in candidates)
    return (
        f"Company: {company}\nQuarter: {quarter or 'unknown'}\n"
        f"Call date: {call_date or 'unknown'}\n"
        f"Candidate items, one JSON object per line (`section` says where each belongs):\n{lines}"
    )


def _session_name(session: CallSession) -> str:
    return {
        CallSession.EARNINGS_CALL: "earnings call with analysts",
        CallSession.MEDIA_CALL: "media call with journalists",
        CallSession.UNKNOWN: "unknown",
    }[session]
