"""Does the extracted text actually look like a call transcript?

This catches classifier mistakes. In the live data, L&T and Maruti Suzuki filed one-page cover
letters ("the transcript has been uploaded on the Company's website") under a transcript
heading, and a mis-filed investor presentation would look similar: little text, no turns.
"""

import re

from concalliq.extract.speakers import UNKNOWN_SPEAKER
from concalliq.models import ExtractedTranscript

# Real transcripts in our data are 30,000-100,000+ characters; cover letters are ~1,000-2,000.
MIN_TRANSCRIPT_CHARS = 4000
# Fewer named speaker turns than this, plus presentation wording, means "slides, not a call".
_MIN_TURNS_IF_PRESENTATION = 3

# "has been uploaded on the Company's website" (Maruti), "we have uploaded the transcript ...
# on our Investor Website" (L&T): the word "website" later in the same sentence.
_UPLOADED_ON_WEBSITE = re.compile(
    r"\b(?:uploaded|hosted|placed|available)\b[^.]{0,200}?\bwebsite\b", re.I
)
_PRESENTATION = re.compile(
    r"\b(?:investor|analyst|earnings|results)\s+(?:presentation|deck)\b|\bsafe\s+harbou?r\b", re.I
)


def not_a_transcript_reason(transcript: ExtractedTranscript) -> str | None:
    """Why this doesn't look like a transcript, or None if it does."""
    named_turns = [t for t in transcript.turns if t.speaker != UNKNOWN_SPEAKER]

    if transcript.char_count < MIN_TRANSCRIPT_CHARS:
        if _UPLOADED_ON_WEBSITE.search(transcript.text):
            return (
                f"only {transcript.char_count} characters: a cover letter saying the transcript "
                "was uploaded on the company website, not the transcript itself"
            )
        return f"only {transcript.char_count} characters of text; too short to be a call transcript"

    first_pages = transcript.text[:3000]
    if _PRESENTATION.search(first_pages) and len(named_turns) < _MIN_TURNS_IF_PRESENTATION:
        return "looks like an investor presentation (slides), not a call transcript"

    if not named_turns:
        return "no speaker turns found (not a transcript, or a format we don't recognise)"
    return None
