"""Prompts for the map and reduce steps. Bump PROMPT_VERSION whenever their wording changes:
it is part of the LLM cache key and recorded in every summary's meta."""

import json
from typing import Any

from concalliq.models import CallSession
from concalliq.summarize.chunker import Chunk

PROMPT_VERSION = "v1"

MAP_SYSTEM = """\
You extract facts from ONE PART of an Indian listed company's earnings call transcript, for a
professional equity analyst. You are one step of a pipeline: other parts are handled separately
and merged later, and every quote you give is checked by a program against the transcript.

Rules:
1. Use ONLY the TRANSCRIPT section of the message. The CONTEXT section (if present) is the end of
   the previous part, given so you understand what is being answered. Do not extract from it.
2. Every item needs evidence: one or two verbatim quotes, each 8-40 words, copied character for
   character from the transcript (same words, same numbers), with the speaker's name exactly as
   in the turn label. Never paraphrase, shorten or join sentences inside a quote.
3. Never infer, estimate or compute numbers: no growth rates you worked out, no unit conversions,
   no totals. Copy every number exactly as spoken, with its unit (crore, lakh, %, bps, $ mn).
4. If a section has nothing in this part, return an empty list. Missing is better than guessed.
5. Attribute correctly: management statements come from management speakers, questions from
   analysts or journalists.

Sections:
- management_commentary: notable management statements on performance, demand, margins,
  strategy, capital allocation. `text` is one plain sentence.
- guidance: forward-looking statements, targets, outlook ranges, with their caveats.
- segment_performance: a business segment, geography or vertical (`segment`) and how it did
  (`notes`).
- key_metrics: reported figures. `metric` (e.g. "Net interest margin"), `value` exactly as spoken
  (e.g. "4.18%"), `period` only if stated (e.g. "Q2 FY27", "YoY", "QoQ", "H1 FY27"), `unit`,
  and a short `context`.
- notable_qa: substantive questions and the management answers. `question` and `answer` are short
  summaries in your words; `asked_by` is "Name (Firm)" as given in the turn label; the evidence
  quotes are verbatim (one from the question, one from the answer).
- risks: risks, headwinds or uncertainties management or analysts raised.
Leave every `id` empty.
"""

REDUCE_SYSTEM = """\
You merge the items extracted from all parts of one earnings call into the final summary for a
professional equity analyst. A program will check every evidence quote against the transcript
and drop items whose quotes don't match, and drop TL;DR lines that aren't backed by items.

Rules:
1. Use ONLY the candidate items given. Do not add facts. Copy evidence quotes exactly as they
   appear in the candidates; never edit, combine or invent a quote.
2. De-duplicate: when items say the same thing, keep the single most specific one (with numbers
   and period) and its evidence.
3. Keep up to 10 management_commentary items, all distinct guidance and segment_performance items,
   up to 15 key_metrics, the 5-8 sharpest notable_qa (substantive, not pleasantries), and up to
   8 risks.
4. A call may have two sessions. earnings_call (with analysts) is the main content. Use
   media_call items only for management commentary the earnings call does not already cover.
   Media-call Q&A keeps the journalist and outlet in `asked_by` and session "media_call".
5. Give every output item a unique `id`: mc1, mc2... for management_commentary, g1... guidance,
   seg1... segment_performance, km1... key_metrics, qa1... notable_qa, r1... risks.
6. tldr: 3 to 5 short lines written ONLY from the items you output. Each line lists, in
   `based_on`, the ids of the items it comes from. Use no number that is not in those items.
7. tone: `label` is positive, neutral, cautious or negative; `score` from -1 (very negative) to
   1 (very positive); `rationale` is one sentence based on the items.
"""


def map_prompt(chunk: Chunk, *, company: str, quarter: str | None, total_chunks: int) -> str:
    header = (
        f"Company: {company}\nQuarter: {quarter or 'unknown'}\n"
        f"Part {chunk.index + 1} of {total_chunks} | session: {_session_name(chunk.session)}\n"
        "Turn labels: [T<number>] Speaker (role, firm): text"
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
