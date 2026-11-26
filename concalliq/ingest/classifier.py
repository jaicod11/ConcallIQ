"""Rule-based, explainable classification of announcements: TRANSCRIPT / AUDIO_ONLY / NOT_RELEVANT.

Rules run top to bottom and the first match wins; the reason says which rule fired and on what
words, and is stored with the filing. Text checked = subject + description + BSE subcategory.
The coarse exchange category is deliberately ignored: NSE puts transcripts under both
"Updates" and "Analysts/Institutional Investor Meet/Con. Call Updates", so it can't decide.

  1. BSE subcategory "Earnings Call Transcript"           -> TRANSCRIPT
  2. says "transcript" (not "transcript will be ...")      -> TRANSCRIPT,
     unless it is about a shareholder meeting (AGM/EGM)    -> NOT_RELEVANT
  3. recording / audio link wording                         -> AUDIO_ONLY
  4. upcoming call (intimation, schedule, ...)               -> NOT_RELEVANT
  5. presentation / press release / call without transcript / results -> NOT_RELEVANT
  6. anything else                                           -> NOT_RELEVANT
Transcript wording is checked before recording wording on purpose: "audio recording and
transcript of the earnings call" contains a transcript.
"""

import re
from typing import NamedTuple

from concalliq.ingest.base import clean_text
from concalliq.models import Classification, RawAnnouncement

BSE_TRANSCRIPT_SUBCATEGORY = "earnings call transcript"

_TRANSCRIPT = re.compile(r"\btranscripts?\b")
# "the transcript will be made available on the website" = a promise, not the transcript.
_FUTURE_TRANSCRIPT = re.compile(r"\btranscripts?\s+(?:will|shall|would)\s+be\b")
_SHAREHOLDER_MEETING = re.compile(
    r"\bagm\b|\begm\b|annual general meeting|extra-?ordinary general meeting|postal ballot"
)
_RECORDING = re.compile(r"\brecordings?\b|\baudio\s+(?:link|file|clip)\b|\bwebcast\s+link\b")
_UPCOMING = re.compile(
    r"\bintimation\b|\bschedule(?:d)?\b|\bwill be held\b|\bto be held\b|\bupcoming\b|\binvitation\b"
)
_CALL = re.compile(
    r"\b(?:earnings|conference|investors?'?|analysts?'?|media|con\.?)\s+calls?\b"
    r"|\bconcall\b|\bcall with\b"
)

# Step 5, in priority order: (pattern, reason).
_OTHER_NOT_RELEVANT: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bpresentation\b"), "an investor/analyst presentation, not a transcript"),
    (
        re.compile(r"press release|media release|media statement"),
        "a press release / media statement, not a transcript",
    ),
    (
        _CALL,
        "mentions a call but no transcript or recording (usually an intimation of the call)",
    ),
    (
        re.compile(r"outcome of (?:the )?board meeting|board meeting outcome|financial results"),
        "financial results / board meeting outcome, not a transcript",
    ),
]


class ClassificationResult(NamedTuple):
    label: Classification
    reason: str


def classify(announcement: RawAnnouncement) -> ClassificationResult:
    subcategory = clean_text(announcement.subcategory).lower()
    text = clean_text(
        " ".join(
            part
            for part in (announcement.subject, announcement.description, announcement.subcategory)
            if part
        )
    ).lower()

    if subcategory == BSE_TRANSCRIPT_SUBCATEGORY:
        return ClassificationResult(
            Classification.TRANSCRIPT, "BSE subcategory is 'Earnings Call Transcript'"
        )

    transcript = _TRANSCRIPT.search(text)
    if transcript and not _FUTURE_TRANSCRIPT.search(text):
        meeting = _SHAREHOLDER_MEETING.search(text)
        if meeting:
            return ClassificationResult(
                Classification.NOT_RELEVANT,
                f"transcript of a shareholder meeting ('{meeting[0]}'), not an earnings call",
            )
        return ClassificationResult(
            Classification.TRANSCRIPT, f"mentions '{transcript[0]}': {_excerpt(text, transcript)}"
        )

    recording = _RECORDING.search(text)
    if recording:
        return ClassificationResult(
            Classification.AUDIO_ONLY,
            f"recording link without a transcript ('{recording[0]}'): {_excerpt(text, recording)}",
        )

    upcoming = _UPCOMING.search(text)
    if upcoming:
        return ClassificationResult(
            Classification.NOT_RELEVANT,
            f"announces an upcoming call or meeting ('{upcoming[0]}')",
        )

    for pattern, reason in _OTHER_NOT_RELEVANT:
        if pattern.search(text):
            return ClassificationResult(Classification.NOT_RELEVANT, reason)

    return ClassificationResult(Classification.NOT_RELEVANT, "no transcript or recording wording")


def _excerpt(text: str, match: re.Match[str], width: int = 40) -> str:
    """A short window of text around the matched words, so the reason shows the evidence."""
    start = max(0, match.start() - width)
    end = min(len(text), match.end() + width)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return f'"{prefix}{text[start:end]}{suffix}"'
