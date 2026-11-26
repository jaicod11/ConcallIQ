import hashlib
from pathlib import Path

import pytest

from concalliq.ingest.downloader import Downloader, check_pdf
from concalliq.ingest.errors import NotAPdfError
from concalliq.models import Exchange
from tests.factories import pdf_bytes


class CountingFetch:
    def __init__(self, content: bytes) -> None:
        self.content = content
        self.calls = 0

    async def __call__(self) -> bytes:
        self.calls += 1
        return self.content


@pytest.fixture
def downloader(data_dir: Path) -> Downloader:
    return Downloader(data_dir / "raw")


def test_path_layout_and_sanitising(downloader: Downloader, data_dir: Path) -> None:
    path = downloader.path_for(Exchange.BSE, "INFY", "90740152-076c/../x")
    assert path == data_dir / "raw" / "BSE" / "INFY" / "90740152-076c_.._x.pdf"


async def test_downloads_writes_and_hashes(downloader: Downloader) -> None:
    content = pdf_bytes("q2")
    fetch = CountingFetch(content)
    dest = downloader.path_for(Exchange.NSE, "INFY", "106870398")

    result = await downloader.download(dest, fetch)

    assert result.path == dest and dest.read_bytes() == content
    assert result.sha256 == hashlib.sha256(content).hexdigest()
    assert result.size_bytes == len(content)
    assert result.from_cache is False
    assert not dest.with_suffix(".part").exists()  # temp file renamed away


async def test_cache_hit_skips_download(downloader: Downloader) -> None:
    dest = downloader.path_for(Exchange.NSE, "INFY", "1")
    dest.parent.mkdir(parents=True)
    dest.write_bytes(pdf_bytes("cached"))
    fetch = CountingFetch(pdf_bytes("fresh"))

    result = await downloader.download(dest, fetch)

    assert fetch.calls == 0
    assert result.from_cache is True
    assert result.sha256 == hashlib.sha256(pdf_bytes("cached")).hexdigest()


async def test_corrupt_cached_file_is_downloaded_again(downloader: Downloader) -> None:
    dest = downloader.path_for(Exchange.NSE, "INFY", "1")
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"<html>half an error page</html>")
    fetch = CountingFetch(pdf_bytes("fresh"))

    result = await downloader.download(dest, fetch)

    assert fetch.calls == 1 and result.from_cache is False
    assert dest.read_bytes() == pdf_bytes("fresh")


async def test_html_posing_as_pdf_is_rejected_and_not_saved(downloader: Downloader) -> None:
    dest = downloader.path_for(Exchange.NSE, "INFY", "1")
    html = b"<!DOCTYPE html><html><head><title>Access Denied</title></head></html>"

    with pytest.raises(NotAPdfError, match="HTML page"):
        await downloader.download(dest, CountingFetch(html))
    assert not dest.exists()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "empty"),
        (b"   \n<html><body>Error 500</body></html>", "HTML page"),
        (b"PK\x03\x04 zip file", "not a PDF"),
    ],
)
def test_check_pdf_rejects(content: bytes, message: str) -> None:
    with pytest.raises(NotAPdfError, match=message):
        check_pdf(content)


def test_check_pdf_accepts_header_after_some_junk() -> None:
    check_pdf(b"\xef\xbb\xbf\r\n" + pdf_bytes())  # BOM/whitespace before %PDF- is allowed


def test_check_pdf_rejects_header_too_far_in() -> None:
    with pytest.raises(NotAPdfError):
        check_pdf(b"x" * 2000 + pdf_bytes())
