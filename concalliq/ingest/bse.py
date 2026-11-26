"""BSE corporate-announcements client and parser.

What the live API actually did when probed (Nov 2026):
- GET https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w with pageno, strCat=-1,
  strPrevDate / strToDate (YYYYMMDD), strScrip=<scrip code>, strSearch=P, strType=C,
  subcategory=-1, plus Referer/Origin https://www.bseindia.com, returns
  {"Table": [records...], "Table1": [{"ROWCNT": total}]}.
- NEWSSUB is the subject. HEADLINE is usually just "Enclosed" but sometimes carries the real
  detail: HDFC Bank's transcript has NEWSSUB "...Analyst / Investor Meet - Outcome" and HEADLINE
  "Transcript of Earnings Call ...", so HEADLINE is kept as the description for the classifier.
- SUBCATNAME "Earnings Call Transcript" exists (TCS, Infosys, Maruti, Sun Pharma, L&T use it).
- DT_TM is IST wall-clock time without offset ("2026-10-28T17:41:16.47"); NEWSID is a GUID.
- PDFs are at https://www.bseindia.com/xml-data/corpfiling/AttachLive/<ATTACHMENTNAME>; older
  ones may have moved to AttachHis, so we try that on a 404. No XBRL link is exposed.
"""

from datetime import date, datetime
from typing import Any, NamedTuple

from concalliq.ingest.base import clean_text, require_saved
from concalliq.ingest.errors import FetchError, UnexpectedPayloadError
from concalliq.ingest.http import PoliteHttp
from concalliq.logging import get_logger
from concalliq.models import Company, Exchange, RawAnnouncement
from concalliq.timeutils import as_ist

log = get_logger(__name__)

API_URL = "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"
ATTACH_LIVE_URL = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/"
ATTACH_HISTORY_URL = "https://www.bseindia.com/xml-data/corpfiling/AttachHis/"
# Safety cap on pagination; 60 days for a busy company was ~30 rows (one page).
MAX_PAGES = 20

_API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.bseindia.com/",
    "Origin": "https://www.bseindia.com",
}
_PDF_HEADERS = {"Accept": "application/pdf,*/*", "Referer": "https://www.bseindia.com/"}
_PLACEHOLDER_HEADLINES = {"", "enclosed", "enclosed."}


class BsePage(NamedTuple):
    announcements: list[RawAnnouncement]
    rows: int  # records on this page, including ones we had to skip
    total_rows: int | None  # what BSE says the whole result has (Table1.ROWCNT)


class BseClient:
    exchange = Exchange.BSE

    def __init__(self, http: PoliteHttp) -> None:
        self._http = http

    async def fetch_announcements(
        self, start: date, end: date, company: Company
    ) -> list[RawAnnouncement]:
        if not company.bse_scrip_code:
            return []
        announcements: list[RawAnnouncement] = []
        rows_seen = 0
        for page_number in range(1, MAX_PAGES + 1):
            page = parse_page(await self._get_page(page_number, start, end, company), company)
            announcements.extend(page.announcements)
            rows_seen += page.rows
            if page.rows == 0 or (page.total_rows is not None and rows_seen >= page.total_rows):
                break
        else:
            log.warning("bse_page_limit_reached", scrip=company.bse_scrip_code, pages=MAX_PAGES)
        return announcements

    async def _get_page(self, page_number: int, start: date, end: date, company: Company) -> Any:
        params = {
            "pageno": page_number,
            "strCat": -1,
            "strPrevDate": start.strftime("%Y%m%d"),
            "strToDate": end.strftime("%Y%m%d"),
            "strScrip": company.bse_scrip_code,
            "strSearch": "P",
            "strType": "C",
            "subcategory": -1,
        }
        response = await self._http.get(API_URL, params=params, headers=_API_HEADERS)
        if response.status_code != 200:
            raise FetchError(
                f"BSE announcements for {company.bse_scrip_code}: HTTP {response.status_code}"
            )
        try:
            return response.json()
        except ValueError as exc:
            content_type = response.headers.get("content-type")
            raise UnexpectedPayloadError(f"BSE returned non-JSON ({content_type})") from exc

    async def fetch_attachment(self, url: str) -> bytes:
        response = await self._http.get(url, headers=_PDF_HEADERS)
        if response.status_code == 404 and url.startswith(ATTACH_LIVE_URL):
            archived = ATTACH_HISTORY_URL + url.removeprefix(ATTACH_LIVE_URL)
            log.info("bse_attachment_try_archive", url=archived)
            response = await self._http.get(archived, headers=_PDF_HEADERS)
        if response.status_code != 200:
            raise FetchError(f"BSE attachment: HTTP {response.status_code} for {url}")
        return response.content


def parse_page(payload: Any, company: Company) -> BsePage:
    """Turn one page of BSE's JSON into RawAnnouncements. Bad records are logged and skipped."""
    company_id = require_saved(company)
    if not isinstance(payload, dict) or not isinstance(payload.get("Table"), list):
        raise UnexpectedPayloadError("BSE: expected an object with a 'Table' list")

    announcements: list[RawAnnouncement] = []
    for record in payload["Table"]:
        try:
            announcements.append(_parse_record(record, company_id))
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("bse_record_skipped", scrip=company.bse_scrip_code, error=str(exc))
    return BsePage(announcements, len(payload["Table"]), _total_rows(payload))


def _parse_record(record: Any, company_id: int) -> RawAnnouncement:
    if not isinstance(record, dict):
        raise TypeError(f"record is a {type(record).__name__}, not an object")
    headline = clean_text(record.get("HEADLINE"))
    more = clean_text(record.get("MORE"))
    description_parts = [headline if headline.lower() not in _PLACEHOLDER_HEADLINES else "", more]
    attachment = clean_text(record.get("ATTACHMENTNAME"))
    return RawAnnouncement(
        company_id=company_id,
        exchange=Exchange.BSE,
        exchange_code=str(record["SCRIP_CD"]),
        exchange_announcement_id=clean_text(record["NEWSID"]),
        subject=clean_text(record.get("NEWSSUB")),
        description=" ".join(part for part in description_parts if part) or None,
        category=clean_text(record.get("CATEGORYNAME")) or None,
        subcategory=clean_text(record.get("SUBCATNAME")) or None,
        announced_at=as_ist(datetime.fromisoformat(record.get("DT_TM") or record["NEWS_DT"])),
        attachment_url=ATTACH_LIVE_URL + attachment if attachment else None,
        raw=record,
    )


def _total_rows(payload: dict[str, Any]) -> int | None:
    try:
        return int(payload["Table1"][0]["ROWCNT"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
