"""Command-line entry point: `python -m concalliq <command>` (or just `concalliq <command>`)."""

import asyncio
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Annotated

import typer

from concalliq import __version__
from concalliq.config import Settings, get_settings
from concalliq.extract import ExtractService, extract_pdf, open_extract_service
from concalliq.extract.errors import ExtractError
from concalliq.ingest import IngestReport, open_ingest_service
from concalliq.logging import configure_logging
from concalliq.models import (
    Classification,
    Company,
    ConcallSummary,
    ExtractedTranscript,
    Filing,
    FilingStatus,
)
from concalliq.storage import Repository, create_engine, init_db, make_sessionmaker
from concalliq.summarize import MissingApiKeyError, SummarizeReport, build_summarize_service
from concalliq.timeutils import IST, ist_today, to_ist
from concalliq.watchlist import WatchlistError, load_watchlist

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
def ingest(
    days: int = typer.Option(60, min=1, max=365, help="How many days back to look (IST dates)."),
    company: str | None = typer.Option(
        None, help="Only this company: NSE symbol, BSE scrip code or ISIN."
    ),
    show_all: bool = typer.Option(
        False, "--all", help="Also list announcements classified as not relevant."
    ),
) -> None:
    """(Temporary) Run the ingest stage once and print what it found."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    try:
        companies = load_watchlist(settings.watchlist_path)
    except WatchlistError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    if company:
        wanted = company.strip().upper()
        companies = [c for c in companies if wanted in {c.nse_symbol, c.bse_scrip_code, c.isin}]
        if not companies:
            typer.echo(f"error: {company!r} is not in the watchlist", err=True)
            raise typer.Exit(2)
    asyncio.run(_run_ingest(settings, companies, days, show_all))


async def _run_ingest(
    settings: Settings, companies: list[Company], days: int, show_all: bool
) -> None:
    settings.ensure_dirs()
    engine = create_engine(settings.database_url)
    try:
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        saved = [await repo.upsert_company(c) for c in companies]
        end = ist_today()
        start = end - timedelta(days=days)
        async with open_ingest_service(settings, repo) as service:
            report = await service.run(start, end, saved)
        since = datetime.combine(start, time.min, tzinfo=IST)
        await _print_results(repo, saved, since, report, show_all)
    finally:
        await engine.dispose()


async def _print_results(
    repo: Repository,
    companies: list[Company],
    since: datetime,
    report: IngestReport,
    show_all: bool,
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
            typer.echo(f"  ... and {hidden} not-relevant announcements (use --all to list them)")
        if not filings:
            typer.echo("  (no announcements in this window)")

    typer.echo(
        f"\nnew: {len(report.new_filings)}, already known: {report.already_known}, "
        f"downloaded: {len(report.downloaded)}, duplicates: {len(report.duplicates)}, "
        f"failures: {len(report.failures)}"
    )
    for failure in report.failures:
        typer.echo(f"  failure: {failure}")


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
) -> None:
    """(Temporary) Extract a filing (updates the DB) or a PDF file (read-only) and print it."""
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
    asyncio.run(_run_extract(settings, int(target) if target else None, show_turns))


async def _run_extract(settings: Settings, filing_id: int | None, show_turns: int) -> None:
    settings.ensure_dirs()
    engine = create_engine(settings.database_url)
    try:
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        async with open_extract_service(settings, repo) as service:
            await _extract_and_print(repo, service, filing_id, show_turns)
    finally:
        await engine.dispose()


async def _extract_and_print(
    repo: Repository, service: ExtractService, filing_id: int | None, show_turns: int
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
    if filing.status is FilingStatus.DOWNLOADED:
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
) -> None:
    """(Temporary) Summarise a transcript with Gemini (map-reduce + grounding check)."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if not filing_ids and not pending:
        typer.echo("error: give filing ids, or use --pending", err=True)
        raise typer.Exit(2)
    asyncio.run(_run_summarize(settings, filing_ids or [], again=again))


async def _run_summarize(settings: Settings, filing_ids: list[int], *, again: bool) -> None:
    settings.ensure_dirs()
    engine = create_engine(settings.database_url)
    try:
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        try:
            service = build_summarize_service(settings, repo)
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
                await service.summarize(filing, report, again=again)
                if report.api_unavailable:
                    break  # the others would hit the same outage
        else:
            report = await service.run()
        for summary in report.summarized:
            _print_summary(summary)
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
        " (FALLBACK: primary " + meta.model + " was unavailable)" if used != [meta.model] else ""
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
