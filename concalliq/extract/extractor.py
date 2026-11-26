"""PDF -> ExtractedTranscript. Pure: reads one file, touches no database.

Steps: read the text layer (or OCR it if there's barely any) -> clean -> split into speaker
turns -> read metadata from the raw first pages.
"""

from datetime import datetime
from pathlib import Path

from concalliq.extract.cleaning import clean_pages
from concalliq.extract.metadata import extract_metadata
from concalliq.extract.ocr import ocr_pages
from concalliq.extract.pdf_text import read_pages
from concalliq.extract.speakers import split_turns
from concalliq.models import ExtractedTranscript, ExtractionMethod

# Metadata (title, call date, quarter) lives on the cover letter and title pages.
_HEAD_PAGES = 4


def extract_pdf(
    path: Path,
    *,
    filing_id: int | None = None,
    company_name: str | None = None,
    announced_at: datetime | None = None,
    ocr_min_chars_per_page: int = 200,
    ocr_dpi: int = 300,
) -> ExtractedTranscript:
    pages = read_pages(path)
    warnings: list[str] = []
    method = ExtractionMethod.TEXT_LAYER

    average = sum(page.char_count for page in pages) / len(pages)
    if average < ocr_min_chars_per_page:
        warnings.append(
            f"text layer has only {average:.0f} characters per page on average; used OCR"
        )
        pages = ocr_pages(path, dpi=ocr_dpi)
        method = ExtractionMethod.OCR

    cleaned = clean_pages(pages)
    split = split_turns(cleaned.paragraphs, company_name=company_name)
    metadata, metadata_warnings = extract_metadata(
        [page.plain_text for page in pages[:_HEAD_PAGES]],
        company_name=company_name,
        announced_at=announced_at,
    )
    warnings.extend(cleaned.warnings + metadata_warnings)

    text = "\n\n".join(cleaned.paragraphs)
    return ExtractedTranscript(
        filing_id=filing_id,
        metadata=metadata,
        front_matter="\n\n".join(split.front_matter),
        text=text,
        turns=split.turns,
        page_count=len(pages),
        char_count=len(text),
        method=method,
        warnings=warnings,
    )


def render_text_file(transcript: ExtractedTranscript) -> str:
    """The data/text/<company>/<quarter>.txt contents: front matter and transcript, clearly
    separated. The words are the cleaned PDF text, unchanged."""
    body = transcript.text[len(transcript.front_matter) :].lstrip()
    parts = []
    if transcript.front_matter:
        parts.append(f"=== FRONT MATTER ===\n\n{transcript.front_matter}")
    parts.append(f"=== TRANSCRIPT ===\n\n{body}")
    return "\n\n".join(parts) + "\n"
