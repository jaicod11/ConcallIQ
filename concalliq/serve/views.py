"""Turn what the Repository returns into API responses (shared by REST and the WebSocket)."""

from collections.abc import Sequence

from concalliq.models import (
    Company,
    ConcallSummary,
    Filing,
    FilingStatus,
    LLMBudgetStatus,
    SummaryUpgrade,
)
from concalliq.pipeline.service import POSTPONED_PREFIXES
from concalliq.serve.schemas import (
    BudgetOut,
    CompanyOut,
    FilingOut,
    SummaryItem,
    SummaryResponse,
    UpgradeOut,
    VerificationCounts,
)
from concalliq.storage import Repository
from concalliq.timeutils import format_ist


async def find_company(repo: Repository, code: str) -> Company | None:
    """A company by NSE symbol, BSE scrip code, ISIN or id ("INFY", "500209", "3")."""
    wanted = code.strip().upper()
    companies = await repo.list_companies()
    for company in companies:
        if wanted in {company.nse_symbol, company.bse_scrip_code, company.isin}:
            return company
    return next((c for c in companies if str(c.id) == wanted), None)


async def summary_response(repo: Repository, filing_id: int) -> SummaryResponse | None:
    summary = await repo.get_summary(filing_id)
    filing = await repo.get_filing(filing_id)
    if summary is None or filing is None:
        return None
    return full_summary(summary, filing.status, await repo.get_summary_upgrade(filing_id))


def full_summary(
    summary: ConcallSummary, status: FilingStatus, upgrade: SummaryUpgrade | None
) -> SummaryResponse:
    return SummaryResponse(
        **summary.model_dump(),
        id=summary.filing_id,
        filing_status=status,
        upgrade_pending=upgrade is not None,
        upgrade=_upgrade(upgrade),
    )


def summary_item(summary: ConcallSummary, upgrade: SummaryUpgrade | None) -> SummaryItem:
    check = summary.meta.verification
    return SummaryItem(
        id=summary.filing_id,
        company=summary.company,
        nse_symbol=summary.nse_symbol,
        quarter=summary.quarter,
        call_date=summary.call_date,
        tone=summary.tone,
        tldr=summary.tldr,
        models_used=summary.meta.models_used or [summary.meta.model],
        upgrade_pending=upgrade is not None,
        verification=VerificationCounts(
            kept=check.kept, dropped=check.dropped, flagged=check.flagged
        ),
        generated_at=summary.meta.generated_at,
    )


async def company_outs(repo: Repository) -> list[CompanyOut]:
    """The watchlist, each with its latest summary's quarter, call date and tone."""
    result = []
    for company in await repo.list_companies():
        summaries = await repo.list_summaries(company_id=company.id, limit=1000)
        latest = summaries[0] if summaries else None
        assert company.id is not None
        result.append(
            CompanyOut(
                id=company.id,
                name=company.name,
                nse_symbol=company.nse_symbol,
                bse_scrip_code=company.bse_scrip_code,
                isin=company.isin,
                sector=company.sector,
                summary_count=len(summaries),
                latest_summary_id=latest.filing_id if latest else None,
                latest_quarter=latest.quarter if latest else None,
                last_call_date=latest.call_date if latest else None,
                latest_tone=latest.tone.label if latest and latest.tone else None,
            )
        )
    return result


async def filing_outs(repo: Repository, filings: Sequence[Filing]) -> list[FilingOut]:
    companies = {c.id: c for c in await repo.list_companies()}
    ids = [f.id for f in filings]
    documents = await repo.get_documents(ids)
    with_summary = await repo.summary_filing_ids(ids)
    result = []
    for filing in filings:
        company = companies[filing.company_id]
        document = documents.get(filing.id)
        result.append(
            FilingOut(
                id=filing.id,
                company_id=filing.company_id,
                company=company.name,
                nse_symbol=company.nse_symbol,
                exchange=filing.exchange,
                exchange_announcement_id=filing.exchange_announcement_id,
                announced_at=filing.announced_at,
                subject=filing.subject,
                classification=filing.classification,
                classification_reason=filing.classification_reason,
                status=filing.status,
                status_reason=filing.status_reason,
                postponed=is_postponed(filing),
                attempts=filing.attempts,
                last_error=filing.last_error,
                canonical_id=filing.canonical_id,
                source_url=filing.attachment_url,
                document_source=document.source if document else None,
                document_url=document.source_url if document else None,
                has_summary=filing.id in with_summary,
            )
        )
    return result


def is_postponed(filing: Filing) -> bool:
    """Extracted, but its summary waits for the LLM (daily budget used up, or an outage)."""
    return filing.status is FilingStatus.EXTRACTED and (filing.status_reason or "").startswith(
        POSTPONED_PREFIXES
    )


def budget_out(status: LLMBudgetStatus) -> BudgetOut:
    return BudgetOut(**status.model_dump(), resets_at_ist=format_ist(status.resets_at))


def _upgrade(upgrade: SummaryUpgrade | None) -> UpgradeOut | None:
    if upgrade is None:
        return None
    return UpgradeOut(
        due_at=upgrade.due_at, due_at_ist=format_ist(upgrade.due_at), reason=upgrade.reason
    )
