"""REST endpoints under /api. Every error is {"error": {"code", "message", "details"}}."""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Request, status
from fastapi.responses import PlainTextResponse

from concalliq.models import FilingStatus, utcnow
from concalliq.pipeline import Pipeline
from concalliq.serve.errors import ApiError
from concalliq.serve.jobs import BackfillJobs
from concalliq.serve.schemas import (
    BackfillJob,
    BackfillRequest,
    CompanyOut,
    ErrorResponse,
    FilingOut,
    HealthResponse,
    QueueOut,
    SummaryItem,
    SummaryResponse,
)
from concalliq.serve.views import (
    budget_out,
    company_outs,
    filing_outs,
    find_company,
    summary_item,
    summary_response,
)
from concalliq.storage import Repository
from concalliq.timeutils import ist_today, results_season_start

NOT_FOUND = {404: {"model": ErrorResponse}}

router = APIRouter(responses={422: {"model": ErrorResponse}})


def _pipeline(request: Request) -> Pipeline:
    return request.app.state.pipeline


def _repo(request: Request) -> Repository:
    return request.app.state.repo


def _primary(request: Request) -> str:
    """The configured primary LLM model: summaries by any other are marked as fallbacks."""
    return request.app.state.settings.gemini_model


@router.get("/health", response_model=HealthResponse)
async def health(request: Request) -> HealthResponse:
    """Is it running: polls per exchange, the queue, filings by status, the LLM budget."""
    pipeline_status = await _pipeline(request).status()
    degraded = any(e.last_error for e in pipeline_status.exchanges)
    return HealthResponse(
        status="degraded" if degraded else "ok",
        server_time=utcnow(),
        started_at=pipeline_status.started_at,
        watcher_enabled=pipeline_status.watcher_enabled,
        exchanges=pipeline_status.exchanges,
        queue=QueueOut(
            queued_companies=pipeline_status.queued_companies,
            running_companies=pipeline_status.running_companies,
        ),
        filings_by_status=pipeline_status.filings_by_status,
        postponed_summaries=pipeline_status.postponed_summaries,
        pending_upgrades=pipeline_status.pending_upgrades,
        llm_budget=[budget_out(b) for b in pipeline_status.llm_budget],
    )


@router.get("/companies", response_model=list[CompanyOut])
async def companies(request: Request) -> list[CompanyOut]:
    """The watchlist, each with its latest summarised quarter, call date and tone."""
    return await company_outs(_repo(request), _primary(request))


@router.get(
    "/companies/{company_id}/summaries", response_model=list[SummaryItem], responses=NOT_FOUND
)
async def company_summaries(
    request: Request, company_id: int, limit: Annotated[int, Query(ge=1, le=500)] = 50
) -> list[SummaryItem]:
    """A company's summaries, newest first."""
    repo = _repo(request)
    if await repo.get_company(company_id) is None:
        raise ApiError.not_found(f"no company {company_id}")
    upgrades = await repo.list_summary_upgrades()
    summaries = await repo.list_summaries(company_id=company_id, limit=limit)
    return [summary_item(s, upgrades.get(s.filing_id), _primary(request)) for s in summaries]


@router.get("/summaries/{summary_id}", response_model=SummaryResponse, responses=NOT_FOUND)
async def summary(request: Request, summary_id: int) -> SummaryResponse:
    """One full summary: items with evidence and ⚠ flags, verification stats, models used,
    and whether it is queued to be redone with the primary model."""
    found = await summary_response(_repo(request), summary_id, _primary(request))
    if found is None:
        raise ApiError.not_found(f"no summary {summary_id}")
    return found


@router.get(
    "/summaries/{summary_id}/markdown",
    response_class=PlainTextResponse,
    responses={200: {"content": {"text/markdown": {}}}, **NOT_FOUND},
)
async def summary_markdown(request: Request, summary_id: int) -> PlainTextResponse:
    markdown = await _repo(request).get_summary_markdown(summary_id)
    if markdown is None:
        raise ApiError.not_found(f"no summary {summary_id}")
    return PlainTextResponse(markdown, media_type="text/markdown; charset=utf-8")


@router.get("/filings", response_model=list[FilingOut], responses=NOT_FOUND)
async def filings(
    request: Request,
    status_: Annotated[FilingStatus | None, Query(alias="status")] = None,
    company: Annotated[
        str | None, Query(description="NSE symbol, BSE scrip code, ISIN or company id")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[FilingOut]:
    """Every announcement and where it is in the pipeline (newest first), with the reasons:
    why a filing is a DUPLICATE / SUPERSEDED (canonical_id), skipped, failed or postponed."""
    repo = _repo(request)
    company_id = None
    if company:
        found = await find_company(repo, company)
        if found is None:
            raise ApiError.not_found(f"no company {company!r}")
        company_id = found.id
    rows = await repo.list_filings(status=status_, company_id=company_id, limit=limit)
    return await filing_outs(repo, rows)


@router.post(
    "/backfill",
    response_model=BackfillJob,
    status_code=status.HTTP_202_ACCEPTED,
    responses=NOT_FOUND,
)
async def start_backfill(request: Request, body: BackfillRequest) -> BackfillJob:
    """Find and process a company's past transcripts in the background (same path as the
    `backfill` command). Returns the job; GET /api/backfill/{job_id} shows its progress."""
    company = await find_company(_repo(request), body.company)
    if company is None:
        raise ApiError.not_found(f"no company {body.company!r} in the watchlist")
    today = ist_today()
    if body.quarters:
        start = results_season_start(today, body.quarters)
    else:
        start = today - timedelta(days=body.days or 0)
    jobs: BackfillJobs = request.app.state.jobs
    return jobs.start(company, start, today)


@router.get("/backfill/{job_id}", response_model=BackfillJob, responses=NOT_FOUND)
async def backfill_job(request: Request, job_id: str) -> BackfillJob:
    job = request.app.state.jobs.get(job_id)
    if job is None:
        raise ApiError.not_found(f"no backfill job {job_id}")
    return job
