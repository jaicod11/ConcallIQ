"""Command-line entry point: `python -m concalliq <command>` (or just `concalliq <command>`)."""

import asyncio
from datetime import datetime, time, timedelta

import typer

from concalliq import __version__
from concalliq.config import Settings, get_settings
from concalliq.ingest import IngestReport, open_ingest_service
from concalliq.logging import configure_logging
from concalliq.models import Classification, Company, Filing
from concalliq.storage import Repository, create_engine, init_db, make_sessionmaker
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
    if filing.duplicate_of_id is not None:
        line += f"\n         -> duplicate of #{filing.duplicate_of_id}: {filing.duplicate_reason}"
    elif filing.last_error:
        line += f"\n         -> attempt {filing.attempts} failed: {filing.last_error[:150]}"
    else:
        line += f"\n         -> {filing.classification_reason[:150]}"
    return line


if __name__ == "__main__":
    app()
