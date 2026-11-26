"""BSE parser tests use real responses saved from the live API (tests/fixtures/bse_*.json)."""

from datetime import UTC, date, datetime

import httpx
import pytest
import respx

from concalliq.ingest.bse import (
    ATTACH_HISTORY_URL,
    ATTACH_LIVE_URL,
    MAX_PAGES,
    BseClient,
    parse_page,
)
from concalliq.ingest.errors import UnexpectedPayloadError
from concalliq.net.errors import FetchError
from tests.factories import load_fixture, make_company, make_http

INFY = make_company(id=1)
HDFC = make_company(
    id=2, name="HDFC Bank Ltd", nse_symbol="HDFCBANK", bse_scrip_code="500180", isin="INE040A01018"
)
TCS = make_company(id=3, name="TCS", nse_symbol="TCS", bse_scrip_code="532540", isin="INE467B01029")


def test_parses_infosys_transcript_record() -> None:
    page = parse_page(load_fixture("bse_announcements_500209.json"), INFY)
    transcript = next(a for a in page.announcements if a.subcategory == "Earnings Call Transcript")

    assert transcript.exchange_code == "500209"
    assert transcript.subject == "Announcement under Regulation 30 (LODR)-Earnings Call Transcript"
    assert transcript.description is None  # HEADLINE was just "Enclosed"
    assert transcript.category == "Company Update"
    # DT_TM "2026-10-28T17:41:16.47" is IST
    assert transcript.announced_at == datetime(2026, 10, 28, 12, 11, 16, 470000, tzinfo=UTC)
    assert transcript.attachment_url == ATTACH_LIVE_URL + "7982fc61-7765-4981-ab3d-6aec36ba2137.pdf"
    assert len(transcript.exchange_announcement_id) == 36  # NEWSID is a GUID
    assert page.total_rows == len(page.announcements) == page.rows


def test_hdfc_outcome_keeps_meaningful_headline_as_description() -> None:
    page = parse_page(load_fixture("bse_announcements_500180.json"), HDFC)
    descriptions = [a.description or "" for a in page.announcements]
    assert any(d.startswith("Transcript of Earnings Call") for d in descriptions)
    assert any(d.startswith("Audio Recording of Earnings Call") for d in descriptions)


def test_whitespace_and_line_breaks_are_cleaned() -> None:
    record = {
        **load_fixture("bse_announcements_532540.json")["Table"][0],
        "NEWSSUB": "Transcripts Of The Call\r\nWith  Analysts\r\n",
    }
    [announcement] = parse_page({"Table": [record]}, TCS).announcements
    assert announcement.subject == "Transcripts Of The Call With Analysts"


def test_malformed_records_are_skipped_but_counted() -> None:
    good = load_fixture("bse_announcements_500209.json")["Table"][0]
    bad = {**good, "DT_TM": "garbage", "NEWS_DT": "garbage"}
    page = parse_page({"Table": [good, bad, 42], "Table1": [{"ROWCNT": 3}]}, INFY)
    assert len(page.announcements) == 1
    assert page.rows == 3  # pagination must count raw rows, not just parsed ones
    assert page.total_rows == 3


@pytest.mark.parametrize("payload", [[], {"Table": "x"}, {"rows": []}, None])
def test_unexpected_shapes_are_rejected(payload: object) -> None:
    with pytest.raises(UnexpectedPayloadError):
        parse_page(payload, INFY)


def test_missing_row_count_is_tolerated() -> None:
    assert parse_page({"Table": []}, INFY).total_rows is None


# ---------------------------------------------------------------------- client (respx)

API = {"host": "api.bseindia.com", "path": "/BseIndiaAPI/api/AnnSubCategoryGetData/w"}


@respx.mock
async def test_fetch_sends_expected_query_and_headers() -> None:
    route = respx.get(**API).mock(
        return_value=httpx.Response(200, json=load_fixture("bse_announcements_500209.json"))
    )

    result = await BseClient(make_http()).fetch_announcements(
        date(2026, 10, 1), date(2026, 11, 26), INFY
    )

    assert len(result) == 3
    request = route.calls.last.request
    assert dict(request.url.params) == {
        "pageno": "1",
        "strCat": "-1",
        "strPrevDate": "20261001",
        "strToDate": "20261126",
        "strScrip": "500209",
        "strSearch": "P",
        "strType": "C",
        "subcategory": "-1",
    }
    assert request.headers["origin"] == "https://www.bseindia.com"
    assert request.headers["referer"] == "https://www.bseindia.com/"


@respx.mock
async def test_follows_pages_until_row_count_reached() -> None:
    rows = load_fixture("bse_announcements_500209.json")["Table"]
    route = respx.get(**API).mock(
        side_effect=[
            httpx.Response(200, json={"Table": rows[:2], "Table1": [{"ROWCNT": 3}]}),
            httpx.Response(200, json={"Table": rows[2:], "Table1": [{"ROWCNT": 3}]}),
        ]
    )

    result = await BseClient(make_http()).fetch_announcements(
        date(2026, 10, 1), date(2026, 11, 26), INFY
    )

    assert len(result) == 3
    assert [c.request.url.params["pageno"] for c in route.calls] == ["1", "2"]


@respx.mock
async def test_stops_on_empty_page_when_row_count_missing() -> None:
    rows = load_fixture("bse_announcements_500209.json")["Table"]
    route = respx.get(**API).mock(
        side_effect=[
            httpx.Response(200, json={"Table": rows}),
            httpx.Response(200, json={"Table": []}),
        ]
    )
    result = await BseClient(make_http()).fetch_announcements(
        date(2026, 10, 1), date(2026, 11, 26), INFY
    )
    assert len(result) == 3
    assert route.call_count == 2


@respx.mock
async def test_error_status_raises_fetch_error() -> None:
    respx.get(**API).mock(return_value=httpx.Response(403, text="<html>denied</html>"))
    with pytest.raises(FetchError, match="HTTP 403"):
        await BseClient(make_http()).fetch_announcements(date(2026, 10, 1), date(2026, 10, 2), INFY)


async def test_company_without_bse_code_makes_no_request() -> None:
    nse_only = make_company(id=9, bse_scrip_code=None)
    assert (
        await BseClient(make_http()).fetch_announcements(
            date(2026, 1, 1), date(2026, 1, 2), nse_only
        )
        == []
    )


@respx.mock
async def test_attachment_falls_back_to_archive_on_404() -> None:
    live = respx.get(ATTACH_LIVE_URL + "old.pdf").mock(return_value=httpx.Response(404))
    archived = respx.get(ATTACH_HISTORY_URL + "old.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-1.4 old")
    )

    content = await BseClient(make_http()).fetch_attachment(ATTACH_LIVE_URL + "old.pdf")

    assert content == b"%PDF-1.4 old"
    assert live.call_count == archived.call_count == 1


@respx.mock
async def test_attachment_missing_everywhere_raises() -> None:
    respx.get(ATTACH_LIVE_URL + "gone.pdf").mock(return_value=httpx.Response(404))
    respx.get(ATTACH_HISTORY_URL + "gone.pdf").mock(return_value=httpx.Response(404))
    with pytest.raises(FetchError, match="404"):
        await BseClient(make_http()).fetch_attachment(ATTACH_LIVE_URL + "gone.pdf")


@respx.mock
async def test_html_instead_of_json_is_reported() -> None:
    respx.get(**API).mock(return_value=httpx.Response(200, text="<html>maintenance</html>"))
    with pytest.raises(UnexpectedPayloadError, match="non-JSON"):
        await BseClient(make_http()).fetch_announcements(date(2026, 10, 1), date(2026, 10, 2), INFY)


@respx.mock
async def test_pagination_has_a_safety_cap() -> None:
    """If BSE claims far more rows than it ever sends, we stop instead of looping forever."""
    row = load_fixture("bse_announcements_500209.json")["Table"][0]
    route = respx.get(**API).mock(
        return_value=httpx.Response(200, json={"Table": [row], "Table1": [{"ROWCNT": 10_000}]})
    )
    await BseClient(make_http()).fetch_announcements(date(2026, 10, 1), date(2026, 10, 2), INFY)
    assert route.call_count == MAX_PAGES


def test_site_base_url_is_configurable_for_attachments() -> None:
    page = parse_page(
        load_fixture("bse_announcements_500209.json"), INFY, site_base_url="https://bse.example"
    )
    urls = [a.attachment_url for a in page.announcements if a.attachment_url]
    assert urls and all(
        u.startswith("https://bse.example/xml-data/corpfiling/AttachLive/") for u in urls
    )
