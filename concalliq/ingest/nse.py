"""NSE corporate-announcements client and parser.

What the live API actually did when probed (Nov 2026):
- GET /api/corporate-announcements?index=equities&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY&symbol=X
  returned a JSON *list* without any cookies, while the homepage itself answered 403. So we
  don't visit the homepage up front; only if the API says 401/403 do we fetch the homepage
  (to refresh cookies) and retry once.
- The useful subject is inside `attchmntText`, e.g. "Infosys Limited has informed the Exchange
  regarding 'Earnings Call Transcript'." The coarse `desc` category is NOT reliable: Infosys
  files its transcript under "Updates", others under "Analysts/Institutional Investor Meet/...".
- `an_dt` is IST wall-clock time ("28-Oct-2026 17:38:42"); `seq_id` is the unique id.
- Attachments live on nsearchives.nseindia.in (note: .in) and download without cookies.
- There is only a `hasXbrl` boolean, no XBRL link, so `xbrl_url` stays empty for NSE.
- Later the same day, www.nseindia.com started answering 301 -> www.nseindia.in for every
  API call, so we now call .in directly (the HTTP client still follows redirects).
"""

import re
from datetime import date, datetime
from typing import Any

from concalliq.ingest.base import clean_text, require_saved
from concalliq.ingest.errors import UnexpectedPayloadError
from concalliq.logging import get_logger
from concalliq.models import Company, Exchange, RawAnnouncement
from concalliq.net.errors import FetchError
from concalliq.net.http import PoliteHttp
from concalliq.timeutils import as_ist

log = get_logger(__name__)

# The default base URL; configurable as NSE_BASE_URL because NSE has moved domains before.
DEFAULT_BASE_URL = "https://www.nseindia.in"
HOME_URL = f"{DEFAULT_BASE_URL}/"
ANNOUNCEMENTS_URL = f"{DEFAULT_BASE_URL}/api/corporate-announcements"

_PAGE_HEADERS = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}

# "<Company> has informed the Exchange regarding '<subject>'." / "... about <subject>"
_SUBJECT_RE = re.compile(r"has informed the Exchange (?:regarding|about)\s+(?P<subject>.+)$", re.I)


class NseClient:
    exchange = Exchange.NSE

    def __init__(self, http: PoliteHttp, *, base_url: str = DEFAULT_BASE_URL) -> None:
        self._http = http
        base_url = base_url.rstrip("/")
        self._home_url = f"{base_url}/"
        self._announcements_url = f"{base_url}/api/corporate-announcements"
        referer = f"{base_url}/companies-listing/corporate-filings-announcements"
        self._api_headers = {"Accept": "application/json, text/plain, */*", "Referer": referer}
        self._pdf_headers = {"Accept": "application/pdf,*/*", "Referer": self._home_url}

    async def fetch_announcements(
        self, start: date, end: date, company: Company
    ) -> list[RawAnnouncement]:
        if not company.nse_symbol:
            return []
        params = {
            "index": "equities",
            "from_date": start.strftime("%d-%m-%Y"),
            "to_date": end.strftime("%d-%m-%Y"),
            "symbol": company.nse_symbol,
        }
        response = await self._http.get(
            self._announcements_url, params=params, headers=self._api_headers
        )
        if response.status_code in (401, 403):
            # NSE's bot protection sometimes wants fresh cookies from a normal page visit.
            # The homepage may itself answer 403 while still setting cookies, so ignore its status.
            log.info("nse_refreshing_cookies", status=response.status_code)
            await self._http.get(self._home_url, headers=_PAGE_HEADERS)
            response = await self._http.get(
                self._announcements_url, params=params, headers=self._api_headers
            )
        if response.status_code != 200:
            raise FetchError(
                f"NSE announcements for {company.nse_symbol}: HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            content_type = response.headers.get("content-type")
            raise UnexpectedPayloadError(f"NSE returned non-JSON ({content_type})") from exc
        return parse_announcements(payload, company)

    async def fetch_attachment(self, url: str) -> bytes:
        response = await self._http.get(url, headers=self._pdf_headers)
        if response.status_code != 200:
            raise FetchError(f"NSE attachment: HTTP {response.status_code} for {url}")
        return response.content


def parse_announcements(payload: Any, company: Company) -> list[RawAnnouncement]:
    """Turn NSE's JSON list into RawAnnouncements. Bad records are logged and skipped."""
    company_id = require_saved(company)
    if not isinstance(payload, list):
        raise UnexpectedPayloadError(f"NSE: expected a JSON list, got {type(payload).__name__}")

    announcements: list[RawAnnouncement] = []
    for record in payload:
        try:
            announcement = _parse_record(record, company_id)
        except (KeyError, TypeError, ValueError) as exc:
            # One malformed record must not lose the rest of the batch.
            log.warning("nse_record_skipped", symbol=company.nse_symbol, error=str(exc))
            continue
        if announcement.exchange_code != company.nse_symbol:
            log.warning(
                "nse_symbol_mismatch", expected=company.nse_symbol, got=announcement.exchange_code
            )
            continue
        announcements.append(announcement)

    _warn_on_isin_drift(payload, company)
    return announcements


def _parse_record(record: Any, company_id: int) -> RawAnnouncement:
    if not isinstance(record, dict):
        raise TypeError(f"record is a {type(record).__name__}, not an object")
    text = clean_text(record.get("attchmntText"))
    category = clean_text(record.get("desc")) or None
    return RawAnnouncement(
        company_id=company_id,
        exchange=Exchange.NSE,
        exchange_code=clean_text(record["symbol"]),
        exchange_announcement_id=str(record["seq_id"]),
        subject=subject_from_text(text) or category or "",
        description=text or None,
        category=category,
        announced_at=as_ist(datetime.strptime(record["an_dt"], "%d-%b-%Y %H:%M:%S")),
        attachment_url=_attachment_url(record.get("attchmntFile")),
        raw=record,
    )


def subject_from_text(text: str) -> str:
    """Pull the subject out of NSE's boilerplate sentence; fall back to the whole text."""
    match = _SUBJECT_RE.search(text)
    if not match:
        return text
    subject = match["subject"].strip().rstrip(".").strip()
    if len(subject) >= 2 and subject[0] == subject[-1] == "'":
        subject = subject[1:-1].strip()
    return subject or text


def _attachment_url(value: Any) -> str | None:
    url = clean_text(value)
    return url if url.startswith("http") else None  # NSE uses "-" or "" for "no attachment"


def _warn_on_isin_drift(payload: list[Any], company: Company) -> None:
    """NSE reports each record's ISIN; if it disagrees with the watchlist, say so once."""
    isins = {r.get("sm_isin") for r in payload if isinstance(r, dict) and r.get("sm_isin")}
    if isins and company.isin not in isins:
        log.warning(
            "watchlist_isin_mismatch",
            company=company.name,
            watchlist_isin=company.isin,
            nse_isins=sorted(isins),
        )
