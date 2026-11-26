"""Decide whether two filings are the same transcript.

Companies often upload the transcript separately to NSE and BSE, so the bytes can differ.
Two filings are the same document if EITHER
  (a) their PDFs have the same SHA-256 (checked by the ingest service after download), OR
  (b) metadata matches: same company, both classified TRANSCRIPT, and announced within
      `window_days` of each other on the IST calendar (checked here, before downloading).
Once the extract stage knows each transcript's fiscal quarter, (b) will also require the same
quarter, so two different calls a day apart can't be merged.
"""

from collections.abc import Iterable

from concalliq.models import Classification, Filing
from concalliq.timeutils import ist_days_apart


def metadata_match_reason(filing: Filing, other: Filing, window_days: int) -> str | None:
    """Why `filing` looks like the same transcript as `other`, or None if it doesn't."""
    if filing.id == other.id or filing.company_id != other.company_id:
        return None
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


def hash_match_reason(sha256: str, other: Filing) -> str:
    return f"identical PDF bytes (sha256 {sha256[:12]}...) as {other.exchange} filing {other.id}"
