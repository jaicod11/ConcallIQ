"""The interface every exchange client implements, plus small text helpers they share."""

import re
from datetime import date
from typing import Protocol

from concalliq.models import Company, Exchange, RawAnnouncement


class ExchangeClient(Protocol):
    exchange: Exchange

    async def fetch_announcements(
        self, start: date, end: date, company: Company
    ) -> list[RawAnnouncement]:
        """All announcements of `company` between two IST dates (inclusive), normalised."""
        ...

    async def fetch_attachment(self, url: str) -> bytes:
        """Raw bytes of an announcement's attachment (may not be a PDF; the downloader checks)."""
        ...


_WHITESPACE = re.compile(r"\s+")


def clean_text(value: object) -> str:
    """Collapse runs of whitespace/newlines (BSE subjects contain '\\r\\n' and double spaces)."""
    if value is None:
        return ""
    return _WHITESPACE.sub(" ", str(value)).strip()


def require_saved(company: Company) -> int:
    """Parsers stamp the company id on each announcement, so the company must be stored first."""
    if company.id is None:
        raise ValueError(f"{company.name} has no id; save it with Repository.upsert_company first")
    return company.id
