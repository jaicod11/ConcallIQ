"""Builders for valid test objects. Override only the fields a test cares about."""

from datetime import datetime, timedelta, timezone

from concalliq.models import Company, DiscoveredFiling, Exchange

IST = timezone(timedelta(hours=5, minutes=30))


def make_company(**overrides: object) -> Company:
    fields: dict[str, object] = {
        "name": "Infosys Ltd",
        "nse_symbol": "INFY",
        "bse_scrip_code": "500209",
        "isin": "INE009A01021",
        "sector": "IT Services",
    }
    fields.update(overrides)
    return Company.model_validate(fields)


def make_discovered_filing(company_id: int, **overrides: object) -> DiscoveredFiling:
    fields: dict[str, object] = {
        "company_id": company_id,
        "exchange": Exchange.NSE,
        "exchange_announcement_id": "ANN-1",
        "subject": "Transcript of the earnings conference call for Q2 FY27",
        "category": "Analysts/Institutional Investor Meet/Con. Call Updates",
        "announced_at": datetime(2026, 10, 20, 18, 30, tzinfo=IST),
        "attachment_url": "https://example.invalid/transcript.pdf",
    }
    fields.update(overrides)
    return DiscoveredFiling.model_validate(fields)
