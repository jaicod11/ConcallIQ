"""Command-line entry point: `python -m concalliq <command>` (or just `concalliq <command>`)."""

import asyncio
import signal
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Annotated

import typer

from concalliq import __version__
from concalliq.config import Settings, get_settings
from concalliq.extract import ExtractReport, ExtractService, extract_pdf, open_extract_service
from concalliq.extract.errors import ExtractError
from concalliq.logging import configure_logging
from concalliq.models import (
    Classification,
    Company,
    ConcallSummary,
    ExtractedTranscript,
    Filing,
    FilingStatus,
    LLMBudgetStatus,
    SummaryUpgrade,
    utcnow,
)
from concalliq.pipeline import EventType, open_pipeline
from concalliq.storage import Repository, create_engine, init_db, make_sessionmaker
from concalliq.summarize import MissingApiKeyError, SummarizeReport, build_summarize_service
from concalliq.summarize.service import SummaryPlan
from concalliq.timeutils import IST, format_ist, ist_today, results_season_start, to_ist
from concalliq.watchlist import WatchlistError

app = typer.Typer(name="concalliq", no_args_is_help=True, add_completion=False)


@app.callback()
def main() -> None:
    """ConcallIQ: watch NSE/BSE for concall transcripts and summarise them."""
    # WHY an empty callback: without it Typer collapses an app with a single command into
    # that command, so `concalliq version` would not work. The callback forces "group" mode,
    # which also lets later phases add `run`, `serve`, ... without changing how the CLI is used.


@app.command()
def version() -> None:
    """Print the ConcallIQ version."""
    typer.echo(__version__)


@app.command()
def run() -> None:
    """Run everything in one process: the API + WebSocket server (API_HOST:API_PORT), the
    watcher and the workers (same pipeline and daily LLM budget as `watch`), and the built
    frontend if there is one. Ctrl-C / SIGTERM stop it cleanly."""
    import uvicorn

    from concalliq.serve import create_app

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    try:
        server_app = create_app(settings)
    except WatchlistError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    # log_config=None: keep our structlog setup instead of uvicorn's own logging config.
    uvicorn.run(server_app, host=settings.api_host, port=settings.api_port, log_config=None)


@app.command()
def watch() -> None:
    """Run the pipeline unattended: poll NSE/BSE, then download, extract and summarise every
    new transcript. Stops cleanly on Ctrl-C / SIGTERM (work in progress resumes next time)."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    try:
        asyncio.run(_watch(settings))
    except WatchlistError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc


async def _watch(settings: Settings) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signal_number, stop.set)  # finish or checkpoint, then exit
    async with open_pipeline(settings) as pipeline:
        await pipeline.run(stop)


@app.command()
def backfill(
    company: str | None = typer.Option(
        None, help="Only this company: NSE symbol, BSE scrip code or ISIN."
    ),
    every_company: bool = typer.Option(False, "--all", help="Every company in the watchlist."),
    quarters: int | None = typer.Option(
        None, min=1, max=12, help="The last N results seasons (quarters)."
    ),
    days: int | None = typer.Option(None, min=1, max=730, help="The last N days (IST)."),
) -> None:
    """Find and process past transcripts through the same worker path as `watch`, then exit."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if (company is not None) == every_company:  # neither, or both
        typer.echo("error: give --company X or --all", err=True)
        raise typer.Exit(2)
    if (quarters is None) == (days is None):
        typer.echo("error: give --quarters N or --days N", err=True)
        raise typer.Exit(2)
    today = ist_today()
    start = results_season_start(today, quarters) if quarters else today - timedelta(days=days or 0)
    try:
        asyncio.run(_backfill(settings, company, start, today))
    except WatchlistError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc


async def _backfill(settings: Settings, company_code: str | None, start: date, today: date) -> None:
    async with open_pipeline(settings) as pipeline:
        companies = await pipeline.repo.list_companies()
        if company_code:
            wanted = company_code.strip().upper()
            companies = [c for c in companies if wanted in {c.nse_symbol, c.bse_scrip_code, c.isin}]
            if not companies:
                typer.echo(f"error: {company_code!r} is not in the watchlist", err=True)
                raise typer.Exit(2)
        events = pipeline.bus.subscribe("backfill")
        await pipeline.start()
        try:
            poll = await pipeline.backfill(start, today, companies=companies)
        finally:
            await pipeline.stop()
        since = datetime.combine(start, time.min, tzinfo=IST)
        await _print_results(pipeline.repo, companies, since, show_all=False)
        summaries = [e for e in events.pending() if e.type is EventType.SUMMARY_READY]
        typer.echo(
            f"\nwindow {start}..{today}: {poll.seen} announcements, {poll.new} new, "
            f"{len(summaries)} summarised, {len(poll.errors)} exchange errors"
        )
        for error in poll.errors:
            typer.echo(f"  error: {error}")


async def _print_results(
    repo: Repository, companies: list[Company], since: datetime, *, show_all: bool
) -> None:
    for company in companies:
        assert company.id is not None
        filings = await repo.list_filings(
            company_id=company.id, announced_since=since, oldest_first=True, limit=1000
        )
        shown = [
            f for f in filings if show_all or f.classification is not Classification.NOT_RELEVANT
        ]
        hidden = len(filings) - len(shown)
        typer.echo(f"\n{company.name} ({company.nse_symbol} / {company.bse_scrip_code})")
        for filing in shown:
            typer.echo(_format_filing(filing))
        if hidden:
            typer.echo(f"  ... and {hidden} not-relevant announcements")
        if not filings:
            typer.echo("  (no announcements in this window)")


def _format_filing(filing: Filing) -> str:
    when = to_ist(filing.announced_at).strftime("%Y-%m-%d %H:%M IST")
    line = (
        f"  #{filing.id:<4} {when}  {filing.exchange:3}  {filing.status:10}  {filing.subject[:70]}"
    )
    if filing.canonical_id is not None:
        line += (
            f"\n         -> {filing.status.lower()}, canonical #{filing.canonical_id}: "
            f"{filing.status_reason}"
        )
    elif filing.status_reason:
        line += f"\n         -> {filing.status_reason[:150]}"
    elif filing.last_error:
        line += f"\n         -> attempt {filing.attempts} failed: {filing.last_error[:150]}"
    else:
        line += f"\n         -> {filing.classification_reason[:150]}"
    return line


@app.command()
def extract(
    target: str | None = typer.Argument(None, help="A filing id from the database, or a PDF path."),
    pending: bool = typer.Option(False, "--pending", help="Extract every DOWNLOADED filing."),
    show_turns: int = typer.Option(5, "--turns", help="How many speaker turns to print."),
    again: bool = typer.Option(
        False, "--again", help="Re-extract an EXTRACTED/SUMMARIZED filing (after a fix)."
    ),
) -> None:
    """Maintenance: extract a filing (updates the DB) or a PDF file (read-only) and print it."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if target is None and not pending:
        typer.echo("error: give a filing id or a PDF path, or use --pending", err=True)
        raise typer.Exit(2)
    if target is not None and not target.isdigit():
        try:
            transcript = extract_pdf(
                Path(target),
                ocr_min_chars_per_page=settings.ocr_min_chars_per_page,
                ocr_dpi=settings.ocr_dpi,
            )
        except (ExtractError, FileNotFoundError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        _print_transcript(transcript, show_turns)
        return
    asyncio.run(_run_extract(settings, int(target) if target else None, show_turns, again))


async def _run_extract(
    settings: Settings, filing_id: int | None, show_turns: int, again: bool = False
) -> None:
    settings.ensure_dirs()
    engine = create_engine(settings.database_url)
    try:
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        async with open_extract_service(settings, repo) as service:
            await _extract_and_print(repo, service, filing_id, show_turns, again)
    finally:
        await engine.dispose()


async def _extract_and_print(
    repo: Repository,
    service: ExtractService,
    filing_id: int | None,
    show_turns: int,
    again: bool = False,
) -> None:
    if filing_id is None:  # --pending
        report = await service.run()
        done = report.extracted + report.skipped + report.duplicates + report.superseded
        for done_id in sorted({filing.id for filing in done}):
            await _print_filing_result(repo, done_id, show_turns=0)
        for failure in report.failures:
            typer.echo(f"failure: {failure}")
        return

    filing = await repo.get_filing(filing_id)
    if filing is None:
        typer.echo(f"error: no filing #{filing_id}", err=True)
        raise typer.Exit(2)
    if filing.status is FilingStatus.DOWNLOADED or again:
        report = ExtractReport()
        if again:
            await service.reextract(filing, report)
        else:
            report = await service.run([filing_id])
        for failure in report.failures:
            typer.echo(f"failure: {failure}")
    else:
        typer.echo(f"(filing #{filing_id} is {filing.status}; showing the stored result)")
    await _print_filing_result(repo, filing_id, show_turns)


async def _print_filing_result(repo: Repository, filing_id: int, show_turns: int) -> None:
    filing = await repo.get_filing(filing_id)
    transcript = await repo.get_transcript(filing_id)
    assert filing is not None
    status = f"{filing.status}"
    if filing.status_reason:
        status += f" ({filing.status_reason})"
    text_path = await repo.get_transcript_path(filing_id)
    if text_path:
        status += f" -> DATA_DIR/{text_path}"
    typer.echo(f"\n#{filing.id} {filing.exchange} {filing.subject[:70]}\n  status:      {status}")
    if transcript is not None:
        _print_transcript(transcript, show_turns, indent="  ")


def _print_transcript(transcript: ExtractedTranscript, show_turns: int, indent: str = "") -> None:
    meta = transcript.metadata
    roles: dict[str, int] = {}
    for turn in transcript.turns:
        roles[turn.role.value] = roles.get(turn.role.value, 0) + 1
    lines = [
        f"company:     {meta.company_name or '-'}",
        f"call date:   {meta.call_date or '-'} (from {meta.call_date_source or '-'})",
        f"quarter:     {meta.quarter_label or '-'} (from {meta.quarter_source or '-'})",
        f"pages/chars: {transcript.page_count} pages, {transcript.char_count:,} characters, "
        f"{transcript.method}",
        f"turns:       {len(transcript.turns)} {roles}",
        f"warnings:    {'; '.join(transcript.warnings) or '-'}",
    ]
    for line in lines:
        typer.echo(f"{indent}{line}")
    for turn in transcript.turns[:show_turns]:
        who = turn.speaker + (f" ({turn.organization})" if turn.organization else "")
        typer.echo(f"{indent}  [{turn.role}] {who}: {turn.text[:220]}")


@app.command()
def summarize(
    filing_ids: Annotated[
        list[int] | None, typer.Argument(help="Canonical EXTRACTED filing ids.")
    ] = None,
    pending: bool = typer.Option(False, "--pending", help="Summarise every EXTRACTED filing."),
    again: bool = typer.Option(
        False, "--again", help="Also re-summarise SUMMARIZED filings (replaces their summary)."
    ),
    reverify: bool = typer.Option(
        False, "--reverify", help="Only re-run the grounding check on stored summaries (no LLM)."
    ),
    plan: bool = typer.Option(
        False,
        "--plan",
        help="Show what would run today (calls, model, budget left) without calling the API.",
    ),
) -> None:
    """Maintenance: summarise, re-verify (no LLM) or plan summaries of transcripts."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if not filing_ids and not pending:
        typer.echo("error: give filing ids, or use --pending", err=True)
        raise typer.Exit(2)
    if plan:
        asyncio.run(_plan_summaries(settings, filing_ids or []))
        return
    asyncio.run(_run_summarize(settings, filing_ids or [], again=again, reverify=reverify))


async def _plan_summaries(settings: Settings, filing_ids: list[int]) -> None:
    """`summarize --plan`: today's budget per model, and what each filing would use."""
    engine = create_engine(settings.database_url)
    try:
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        service = build_summarize_service(settings, repo, require_key=False)  # no API calls
        if filing_ids:
            filings = [f for f in [await repo.get_filing(i) for i in filing_ids] if f]
        else:
            filings = await repo.list_filings(
                status=FilingStatus.EXTRACTED, oldest_first=True, limit=10_000
            )
        new = [f for f in filings if f.status is FilingStatus.EXTRACTED]
        redo = [f for f in filings if f.status is FilingStatus.SUMMARIZED]
        if not filing_ids:  # the upgrades `watch` would run: queued ones, plus at startup
            now = utcnow()  # (AUTO_UPGRADE_ON_STARTUP) any summary another model wrote
            redo_ids = [u.filing_id for u in await repo.list_due_summary_upgrades(now)]
            if settings.auto_upgrade_on_startup:
                redo_ids += await repo.list_summaries_not_written_by(settings.gemini_model)
            ordered = upgrade_order(redo_ids, await repo.list_summary_upgrades(), now)
            redo = [f for f in [await repo.get_filing(i) for i in ordered] if f]
        _print_budget(await service.budget_status())
        plans = await service.plan(new, upgrades=redo)  # new ones first, as the worker does
        new_plans = [p for p in plans if not p.upgrade]
        upgrade_plans = [p for p in plans if p.upgrade]
        typer.echo(f"\nNew summaries ({len(new_plans)}):")
        _print_plans(new_plans)
        typer.echo(f"\nUpgrades to a better model ({len(upgrade_plans)}):")
        _print_plans(upgrade_plans)
        typer.echo("\n(no API call was made)")
    finally:
        await engine.dispose()


def _print_budget(budgets: list[LLMBudgetStatus]) -> None:
    if not budgets:
        typer.echo("No request budget configured.")
        return
    first = budgets[0]
    typer.echo(
        f"Quota day {first.quota_day} (US Pacific), resets at {format_ist(first.resets_at)}; "
        f"{first.reserve} requests per model kept for retries."
    )
    for status in budgets:
        typer.echo(
            f"  {status.model:24} {status.used:>3}/{status.limit} used "
            f"({status.failed} failed), {status.plannable} plannable"
        )


def upgrade_order(
    filing_ids: Iterable[int], queued: Mapping[int, SummaryUpgrade], now: datetime
) -> list[int]:
    """Upgrades in the order `watch` takes them: earliest due first. A summary with no queued
    upgrade yet gets one at startup, due right away."""
    return sorted(set(filing_ids), key=lambda i: (queued[i].due_at if i in queued else now, i))


def _print_plans(plans: list[SummaryPlan]) -> None:
    if not plans:
        typer.echo("  (none)")
    for item in plans:
        where = (
            f"-> {item.model}"
            if item.model
            else f"-> postponed, resumes after {format_ist(item.resumes_at)}"
            if item.resumes_at
            else "-> postponed"
        )
        typer.echo(
            f"  #{item.filing_id:<5} {item.company[:30]:30} {item.quarter or '-':8} "
            f"{item.chunks} chunk(s), {item.calls} calls {where}"
        )


async def _run_summarize(
    settings: Settings, filing_ids: list[int], *, again: bool, reverify: bool = False
) -> None:
    settings.ensure_dirs()
    engine = create_engine(settings.database_url)
    try:
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        try:
            service = build_summarize_service(settings, repo, require_key=not reverify)
        except MissingApiKeyError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        if filing_ids:
            report = SummarizeReport()
            for filing_id in filing_ids:
                filing = await repo.get_filing(filing_id)
                if filing is None:
                    typer.echo(f"error: no filing #{filing_id}", err=True)
                    raise typer.Exit(2)
                if reverify:
                    await service.reverify(filing, report)
                    continue
                await service.summarize(filing, report, again=again)
                if report.api_unavailable:
                    break  # the others would hit the same outage
        else:
            report = await service.run()
        for summary in report.summarized:
            _print_summary(summary)
        for filing_id, resumes_at in report.postponed.items():
            typer.echo(
                f"postponed: #{filing_id}, daily LLM budget exhausted, resumes after "
                f"{format_ist(resumes_at)} (see summarize --plan)"
            )
        for failure in report.failures:
            typer.echo(f"failure: {failure}")
    finally:
        await engine.dispose()


def _print_summary(summary: ConcallSummary) -> None:
    meta, check = summary.meta, summary.meta.verification
    typer.echo(f"\n#{summary.filing_id} {summary.company} {summary.quarter or ''}")
    typer.echo(
        f"  {meta.chunk_count} chunks, {meta.llm_calls} LLM calls ({meta.cached_calls} cached), "
        f"{meta.tokens.total:,} tokens (prompt {meta.tokens.prompt:,}, output "
        f"{meta.tokens.output:,}, thinking {meta.tokens.thinking:,}), {meta.duration_seconds:.0f} s"
    )
    used = meta.models_used or [meta.model]
    fallback = (
        f" (FALLBACK: primary {meta.primary_model} was unavailable)"
        if used != [meta.primary_model]
        else ""
    )
    typer.echo(f"  model: {', '.join(used)}{fallback}")
    typer.echo(
        f"  verification: {check.kept} kept, {check.dropped} dropped, {check.flagged} flagged"
    )
    for issue in check.dropped_items:
        typer.echo(f"    dropped [{issue.section}] {issue.item[:70]!r}: {issue.reason[:120]}")
    for line in summary.tldr:
        typer.echo(f"  - {line.text}")


if __name__ == "__main__":
    app()
