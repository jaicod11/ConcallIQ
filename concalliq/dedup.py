"""Decide whether two filings are the same transcript. Shared by the ingest and extract stages.

Companies often upload the transcript separately to NSE and BSE (the bytes can differ), and
sometimes re-upload a corrected version on the same exchange. The rules, in the order they
are applied in the pipeline:

  At ingest, before download (cheap, no request needed):
    (a) same company + both TRANSCRIPT + DIFFERENT exchange + announced within `window_days`
        on the IST calendar  -> DUPLICATE of the earlier one.
        Within the SAME exchange this rule does not apply: two uploads a day apart may be a
        correction, so both are downloaded and compared after extraction.
  At ingest, after download:
    (b) identical SHA-256 (any exchange)  -> DUPLICATE.
  At extract, once the fiscal quarter is known (same company + same quarter):
    (c) different exchange                    -> DUPLICATE of the canonical filing;
    (d) same exchange (so different bytes)    -> the NEWER upload supersedes the older one:
        the older becomes SUPERSEDED and the newer becomes canonical (it gets summarised).
    Different quarters are independent transcripts and are both kept.
"""

from collections.abc import Iterable, Sequence
from enum import StrEnum
from typing import NamedTuple

from concalliq.models import Classification, Filing
from concalliq.timeutils import ist_days_apart

# ---------------------------------------------------------------------- (a) before download


def metadata_match_reason(filing: Filing, other: Filing, window_days: int) -> str | None:
    """Why `filing` looks like the other exchange's copy of `other`, or None if it doesn't."""
    if filing.id == other.id or filing.company_id != other.company_id:
        return None
    if filing.exchange == other.exchange:
        return None  # same exchange: maybe a corrected re-upload, decided after extraction
    both_transcripts = (
        filing.classification is Classification.TRANSCRIPT
        and other.classification is Classification.TRANSCRIPT
    )
    if not both_transcripts:
        return None
    gap = ist_days_apart(filing.announced_at, other.announced_at)
    if gap > window_days:
        return None
    return (
        f"same company and both transcripts, announced {gap} day(s) apart (IST) "
        f"as {other.exchange} filing {other.id}"
    )


def find_metadata_duplicate(
    filing: Filing, candidates: Iterable[Filing], window_days: int
) -> tuple[Filing, str] | None:
    """The first candidate (callers pass them oldest first) that `filing` duplicates, + reason."""
    for other in candidates:
        reason = metadata_match_reason(filing, other, window_days)
        if reason:
            return other, reason
    return None


# ---------------------------------------------------------------------- (b) after download


def hash_match_reason(sha256: str, other: Filing) -> str:
    return f"identical PDF bytes (sha256 {sha256[:12]}...) as {other.exchange} filing {other.id}"


# ---------------------------------------------------------------------- (c)/(d) after extraction


class QuarterAction(StrEnum):
    KEEP = "keep"  # first transcript of this quarter: it becomes canonical
    DUPLICATE = "duplicate"  # other exchange's copy of a transcript we already have
    SUPERSEDES = "supersedes"  # newer upload: replaces `other`, which becomes SUPERSEDED
    SUPERSEDED = "superseded"  # older upload than `other`, which stays canonical


class QuarterDecision(NamedTuple):
    action: QuarterAction
    other: Filing | None = None
    reason: str = ""


def decide_by_quarter(
    filing: Filing, quarter_label: str, same_quarter_canonicals: Sequence[Filing]
) -> QuarterDecision:
    """Compare a freshly extracted filing with the canonical transcript(s) of the same company
    and fiscal quarter (normally zero or one; the oldest is used if there are several)."""
    others = [other for other in same_quarter_canonicals if other.id != filing.id]
    if not others:
        return QuarterDecision(QuarterAction.KEEP)
    other = others[0]

    if other.exchange != filing.exchange:
        return QuarterDecision(
            QuarterAction.DUPLICATE,
            other,
            f"same company and quarter ({quarter_label}) as {other.exchange} filing {other.id}",
        )

    # Same exchange, and identical bytes were already caught at ingest: a re-upload.
    if _is_newer(filing, other):
        return QuarterDecision(
            QuarterAction.SUPERSEDES,
            other,
            f"replaced by a newer {filing.exchange} upload for {quarter_label} "
            f"(filing {filing.id})",
        )
    return QuarterDecision(
        QuarterAction.SUPERSEDED,
        other,
        f"replaced by a newer {other.exchange} upload for {quarter_label} (filing {other.id})",
    )


def _is_newer(filing: Filing, other: Filing) -> bool:
    """Later announcement wins; same timestamp -> the later row id (stored later) wins."""
    return (filing.announced_at, filing.id) > (other.announced_at, other.id)
