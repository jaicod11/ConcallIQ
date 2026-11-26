"""NSE parser tests use real responses saved from the live API (tests/fixtures/nse_*.json)."""

from datetime import UTC, date, datetime

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from concalliq.ingest.errors import UnexpectedPayloadError
from concalliq.ingest.nse import (
    HOME_URL,
    NseClient,
    parse_announcements,
    subject_from_text,
)
from concalliq.models import Company, Exchange
from concalliq.net.errors import FetchError
from concalliq.net.http import CircuitBreaker, HostRateLimiter, PoliteHttp
from tests.factories import load_fixture, make_company, make_http

INFY = make_company(id=1)
HDFC = make_company(
    id=2, name="HDFC Bank Ltd", nse_symbol="HDFCBANK", bse_scrip_code="500180", isin="INE040A01018"
)
ICICI = make_company(
    id=3,
    name="ICICI Bank Ltd",
    nse_symbol="ICICIBANK",
    bse_scrip_code="532174",
    isin="INE090A01013",
)


def by_subject(company: Company, fixture: str) -> dict[str, object]:
    return {a.subject: a for a in parse_announcements(load_fixture(fixture), company)}


def test_parses_infosys_transcript_record() -> None:
    announcements = parse_announcements(load_fixture("nse_announcements_INFY.json"), INFY)
    transcript = next(a for a in announcements if a.subject == "Earnings Call Transcript")

    assert transcript.exchange is Exchange.NSE
    assert transcript.exchange_code == "INFY"
    assert transcript.company_id == 1
    assert transcript.exchange_announcement_id.isdigit()
    assert transcript.category == "Updates"  # NSE's category is not a reliable signal
    assert (
        transcript.description is not None and "Earnings Call Transcript" in transcript.description
    )
    # an_dt "28-Oct-2026 17:38:42" is IST -> 12:08:42 UTC
    assert transcript.announced_at == datetime(2026, 10, 28, 12, 8, 42, tzinfo=UTC)
    assert transcript.attachment_url is not None
    assert transcript.attachment_url.startswith("https://nsearchives.nseindia.in/corporate/")
    assert transcript.attachment_url.endswith(".pdf")
    assert transcript.xbrl_url is None  # NSE only exposes a hasXbrl flag
    assert transcript.raw["symbol"] == "INFY"  # untouched payload kept


def test_every_fixture_record_is_parsed() -> None:
    for company, fixture in [
        (INFY, "nse_announcements_INFY.json"),
        (HDFC, "nse_announcements_HDFCBANK.json"),
        (ICICI, "nse_announcements_ICICIBANK.json"),
    ]:
        raw = load_fixture(fixture)
        parsed = parse_announcements(raw, company)
        assert len(parsed) == len(raw)
        assert len({a.exchange_announcement_id for a in parsed}) == len(parsed)


def test_subjects_extracted_from_nse_boilerplate() -> None:
    assert set(by_subject(HDFC, "nse_announcements_HDFCBANK.json")) == {
        "Transcript",
        "Link of Recording",
        "Schedule of meet",
        "Presentation",
    }
    icici = by_subject(ICICI, "nse_announcements_ICICIBANK.json")
    assert any(s.startswith("transcript of the call with media") for s in icici)


@pytest.mark.parametrize(
    ("text", "subject"),
    [
        (
            "Infosys Limited has informed the Exchange regarding 'Earnings Call Transcript'.",
            "Earnings Call Transcript",
        ),
        (
            "Infosys Limited has informed the Exchange regarding ' Investor Conference'.",
            "Investor Conference",
        ),
        ("TCS Limited has informed the Exchange about Transcript", "Transcript"),
        (
            "Maruti Suzuki India Limited has informed the Exchange about Audio Recording of the "
            "investors' call held on 27th October 2026.",
            "Audio Recording of the investors' call held on 27th October 2026",
        ),
        (
            "Unaudited Financial Results for the quarter",
            "Unaudited Financial Results for the quarter",
        ),
    ],
)
def test_subject_from_text(text: str, subject: str) -> None:
    assert subject_from_text(text) == subject


def test_malformed_records_are_skipped_not_fatal() -> None:
    good = load_fixture("nse_announcements_INFY.json")[0]
    bad_date = {**good, "seq_id": "1", "an_dt": "yesterday"}
    missing_id = {k: v for k, v in good.items() if k != "seq_id"}

    parsed = parse_announcements([good, bad_date, missing_id, "not a dict"], INFY)

    assert [a.exchange_announcement_id for a in parsed] == [good["seq_id"]]


def test_records_for_another_symbol_are_ignored() -> None:
    other = {**load_fixture("nse_announcements_INFY.json")[0], "symbol": "TCS"}
    assert parse_announcements([other], INFY) == []


def test_missing_attachment_marker_becomes_none() -> None:
    record = {**load_fixture("nse_announcements_INFY.json")[0], "attchmntFile": "-"}
    [announcement] = parse_announcements([record], INFY)
    assert announcement.attachment_url is None


def test_non_list_payload_is_rejected() -> None:
    with pytest.raises(UnexpectedPayloadError):
        parse_announcements({"error": "blocked"}, INFY)


def test_unsaved_company_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="no id"):
        parse_announcements([], make_company())


def test_isin_drift_is_logged() -> None:
    stale = make_company(id=2, name="HDFC Bank Ltd", nse_symbol="HDFCBANK", isin="INE040A01034")
    with capture_logs() as logs:
        parse_announcements(load_fixture("nse_announcements_HDFCBANK.json"), stale)
    [warning] = [e for e in logs if e["event"] == "watchlist_isin_mismatch"]
    assert warning["nse_isins"] == ["INE040A01018"]


# ---------------------------------------------------------------------- client (respx)

API = {"host": "www.nseindia.in", "path": "/api/corporate-announcements"}


@respx.mock
async def test_fetch_sends_expected_query_and_parses() -> None:
    route = respx.get(**API).mock(
        return_value=httpx.Response(200, json=load_fixture("nse_announcements_INFY.json"))
    )
    client = NseClient(make_http())

    result = await client.fetch_announcements(date(2026, 10, 1), date(2026, 11, 26), INFY)

    assert len(result) == len(load_fixture("nse_announcements_INFY.json"))
    params = route.calls.last.request.url.params
    assert dict(params) == {
        "index": "equities",
        "from_date": "01-10-2026",
        "to_date": "26-11-2026",
        "symbol": "INFY",
    }
    assert route.calls.last.request.headers["referer"].startswith("https://www.nseindia.in/")


@respx.mock
async def test_refreshes_cookies_once_on_403_and_retries() -> None:
    api = respx.get(**API).mock(side_effect=[httpx.Response(403), httpx.Response(200, json=[])])
    home = respx.get(HOME_URL).mock(
        return_value=httpx.Response(200, headers={"Set-Cookie": "nsit=abc123; Path=/"})
    )

    result = await NseClient(make_http()).fetch_announcements(
        date(2026, 10, 1), date(2026, 10, 2), INFY
    )

    assert result == []
    assert home.call_count == 1
    assert api.call_count == 2
    assert "nsit=abc123" in api.calls.last.request.headers["cookie"]


@respx.mock
async def test_gives_up_if_still_forbidden_after_cookie_refresh() -> None:
    respx.get(**API).mock(return_value=httpx.Response(401))
    home = respx.get(HOME_URL).mock(return_value=httpx.Response(403))  # homepage can 403 too

    with pytest.raises(FetchError, match="HTTP 401"):
        await NseClient(make_http()).fetch_announcements(date(2026, 10, 1), date(2026, 10, 2), INFY)
    assert home.call_count == 1  # refreshed once, not in a loop


@respx.mock
async def test_html_instead_of_json_is_reported() -> None:
    respx.get(**API).mock(return_value=httpx.Response(200, text="<html>Access Denied</html>"))
    with pytest.raises(UnexpectedPayloadError, match="non-JSON"):
        await NseClient(make_http()).fetch_announcements(date(2026, 10, 1), date(2026, 10, 2), INFY)


async def test_company_without_nse_symbol_makes_no_request() -> None:
    bse_only = make_company(id=9, nse_symbol=None)
    assert (
        await NseClient(make_http()).fetch_announcements(
            date(2026, 1, 1), date(2026, 1, 2), bse_only
        )
        == []
    )


@respx.mock
async def test_fetch_attachment() -> None:
    url = "https://nsearchives.nseindia.in/corporate/INFY_transcript.pdf"
    respx.get(url).mock(return_value=httpx.Response(200, content=b"%PDF-1.6 ..."))
    missing = "https://nsearchives.nseindia.in/corporate/gone.pdf"
    respx.get(missing).mock(return_value=httpx.Response(404))
    client = NseClient(make_http())

    assert await client.fetch_attachment(url) == b"%PDF-1.6 ..."
    with pytest.raises(FetchError, match="404"):
        await client.fetch_attachment(missing)


@respx.mock
async def test_base_url_is_configurable_and_redirects_are_followed() -> None:
    """An old base URL keeps working when the exchange redirects it (as .com -> .in did)."""
    old = respx.get(host="www.nseindia.com", path="/api/corporate-announcements").mock(
        return_value=httpx.Response(
            301,
            headers={"Location": "https://www.nseindia.in/api/corporate-announcements?symbol=INFY"},
        )
    )
    new = respx.get(**API).mock(return_value=httpx.Response(200, json=[]))
    http = PoliteHttp(
        httpx.AsyncClient(follow_redirects=True),
        limiter=HostRateLimiter(0.0),
        breaker=CircuitBreaker(threshold=5, cooldown=1),
        max_attempts=1,
    )
    client = NseClient(http, base_url="https://www.nseindia.com")

    assert await client.fetch_announcements(date(2026, 10, 1), date(2026, 10, 2), INFY) == []
    assert old.call_count == 1 and new.call_count == 1


def test_build_http_follows_redirects() -> None:
    from concalliq.config import Settings
    from concalliq.net.http import build_http

    http = build_http(Settings(_env_file=None), requests_per_minute=30)
    assert http._client.follow_redirects is True
