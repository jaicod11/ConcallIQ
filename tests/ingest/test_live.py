"""Smoke tests against the REAL exchange APIs. Skipped by default; run with `pytest -m live`.

They make one or two polite requests each and only check that the live response still parses
into sensible announcements, i.e. that the exchanges haven't changed their API under us.
"""

from datetime import timedelta

import pytest

from concalliq.config import Settings
from concalliq.ingest.bse import BseClient
from concalliq.ingest.http import build_http
from concalliq.ingest.nse import NseClient
from concalliq.models import Exchange
from concalliq.timeutils import ist_today
from tests.factories import make_company

pytestmark = pytest.mark.live

INFY = make_company(id=1)


async def test_nse_returns_parseable_announcements_for_last_30_days() -> None:
    end = ist_today()
    async with build_http(Settings(_env_file=None), requests_per_minute=30) as http:
        announcements = await NseClient(http).fetch_announcements(
            end - timedelta(days=30), end, INFY
        )

    assert announcements, "Infosys always files something within 30 days"
    assert all(a.exchange is Exchange.NSE and a.exchange_code == "INFY" for a in announcements)
    assert all(a.subject for a in announcements)


async def test_bse_returns_parseable_announcements_for_last_30_days() -> None:
    end = ist_today()
    async with build_http(Settings(_env_file=None), requests_per_minute=30) as http:
        announcements = await BseClient(http).fetch_announcements(
            end - timedelta(days=30), end, INFY
        )

    assert announcements, "Infosys always files something within 30 days"
    assert all(a.exchange is Exchange.BSE and a.exchange_code == "500209" for a in announcements)
    assert all(a.attachment_url is None or a.attachment_url.endswith(".pdf") for a in announcements)
