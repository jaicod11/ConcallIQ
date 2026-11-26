"""Download transcript PDFs to data/raw/<exchange>/<company>/<announcement>.pdf, once.

The downloader is exchange-agnostic: the caller passes a `fetch` coroutine (the exchange client
knows which headers / fallback URLs to use). This module owns the file logic:
  - cache: if a valid PDF is already on disk, don't download again;
  - validation: the bytes must really be a PDF, not an HTML error or bot-protection page;
  - integrity: compute SHA-256 (also used to spot NSE/BSE duplicates);
  - atomic write: write to a temp file, then rename, so a crash never leaves a half-written
    file that a later run would mistake for a cache hit.
"""

import hashlib
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import NamedTuple

from concalliq.ingest.errors import NotAPdfError
from concalliq.logging import get_logger
from concalliq.models import Exchange

log = get_logger(__name__)

PDF_MAGIC = b"%PDF-"
# The PDF spec allows junk before the header as long as it starts within the first 1024 bytes.
PDF_HEADER_WINDOW = 1024
_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]")


class DownloadedFile(NamedTuple):
    path: Path
    sha256: str
    size_bytes: int
    from_cache: bool


def check_pdf(content: bytes) -> None:
    """Raise NotAPdfError unless `content` looks like a PDF."""
    if not content:
        raise NotAPdfError("empty response instead of a PDF")
    if PDF_MAGIC in content[:PDF_HEADER_WINDOW]:
        return
    head = content[:512].lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html", b"<?xml", b"<")) or b"<html" in head:
        raise NotAPdfError("got an HTML page instead of a PDF (error or bot-protection page?)")
    raise NotAPdfError(f"not a PDF: file starts with {content[:16]!r}")


class Downloader:
    def __init__(self, raw_dir: Path) -> None:
        self._raw_dir = raw_dir

    def path_for(self, exchange: Exchange, company_key: str, announcement_id: str) -> Path:
        """data/raw/<exchange>/<company>/<announcement>.pdf, path-unsafe characters replaced."""
        safe_company = _UNSAFE_FILENAME_CHARS.sub("_", company_key)
        safe_name = _UNSAFE_FILENAME_CHARS.sub("_", announcement_id)
        return self._raw_dir / exchange.value / safe_company / f"{safe_name}.pdf"

    async def download(self, dest: Path, fetch: Callable[[], Awaitable[bytes]]) -> DownloadedFile:
        """Return the PDF at `dest`, calling `fetch()` only if there's no valid copy on disk."""
        if dest.exists():
            content = dest.read_bytes()
            try:
                check_pdf(content)
            except NotAPdfError:
                log.warning("cached_file_invalid_redownloading", path=str(dest))
                dest.unlink()
            else:
                return DownloadedFile(dest, _sha256(content), len(content), from_cache=True)

        content = await fetch()
        check_pdf(content)
        dest.parent.mkdir(parents=True, exist_ok=True)
        temp = dest.with_suffix(".part")
        temp.write_bytes(content)
        temp.replace(dest)  # atomic rename on the same filesystem
        return DownloadedFile(dest, _sha256(content), len(content), from_cache=False)


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()
