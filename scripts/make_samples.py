"""Copy each company's latest summary into samples/ and write samples/README.md.

    make samples        (= uv run python scripts/make_samples.py)

For every watchlist company with a summary, samples/<SYMBOL>/ gets the transcript PDF (or
source_url.txt when the PDF is over 5 MB), the cleaned text the summary was checked against,
and the summary as JSON and Markdown. Only summaries written entirely by a full Flash model are
used, never lite: if any company's latest summary isn't, nothing is written and it exits 1.
It only reads the database and data/: no LLM call, no network.
"""

import asyncio
import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from concalliq.config import Settings, get_settings
from concalliq.models import Classification, Company, ConcallSummary
from concalliq.storage import Repository, create_engine, init_db, make_sessionmaker

FULL_FLASH_MODELS = frozenset({"gemini-3.8-flash", "gemini-3.6-flash"})
MAX_PDF_BYTES = 5 * 1024 * 1024
SAMPLES_DIR = Path("samples")


class NotFullFlashError(Exception):
    """Some latest summaries were (partly) written by another model: nothing was copied."""

    def __init__(self, offenders: list[str]) -> None:
        super().__init__("; ".join(offenders))
        self.offenders = offenders


@dataclass
class _Sample:
    company: Company
    summary: ConcallSummary

    @property
    def symbol(self) -> str:
        return self.company.nse_symbol or self.company.bse_scrip_code or self.company.isin

    @property
    def models(self) -> list[str]:
        return self.summary.meta.models_used or [self.summary.meta.model]


async def make_samples(repo: Repository, settings: Settings, out_dir: Path) -> list[str]:
    """Write the samples; returns the company symbols written. Raises NotFullFlashError (before
    writing anything) if a latest summary used a model outside FULL_FLASH_MODELS."""
    samples: list[_Sample] = []
    missing: list[str] = []
    for company in await repo.list_companies():
        assert company.id is not None
        summaries = await repo.list_summaries(company_id=company.id, limit=1)
        if summaries:
            samples.append(_Sample(company, summaries[0]))
        else:
            missing.append(f"{company.name}: {await _why_no_summary(repo, company.id)}")
    offenders = [
        f"{s.company.name} {s.summary.quarter}: {', '.join(s.models)}"
        for s in samples
        if any(model not in FULL_FLASH_MODELS for model in s.models)
    ]
    if offenders:
        raise NotFullFlashError(offenders)

    out_dir.mkdir(parents=True, exist_ok=True)
    rows = [await _write_sample(repo, settings, out_dir, sample) for sample in samples]
    versions = sorted({s.summary.meta.prompt_version for s in samples})
    (out_dir / "README.md").write_text(_readme(rows, missing, versions), encoding="utf-8")
    return [sample.symbol for sample in samples]


async def _write_sample(
    repo: Repository, settings: Settings, out_dir: Path, sample: _Sample
) -> str:
    """samples/<SYMBOL>/ for one company; returns its row of the README table."""
    summary, symbol = sample.summary, sample.symbol
    folder = out_dir / symbol
    folder.mkdir(exist_ok=True)
    # Same serialisation as the summarize stage's data/summaries/<company>/<quarter>.json.
    (folder / "summary.json").write_text(
        json.dumps(summary.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    markdown = await repo.get_summary_markdown(summary.filing_id)
    text_path = await repo.get_transcript_path(summary.filing_id)
    document = await repo.get_document(summary.filing_id)
    assert markdown is not None and text_path is not None and document is not None
    (folder / "summary.md").write_text(markdown, encoding="utf-8")
    shutil.copy(settings.data_dir / text_path, folder / "transcript.txt")

    pdf = settings.data_dir / document.path
    (folder / "transcript.pdf").unlink(missing_ok=True)
    (folder / "source_url.txt").unlink(missing_ok=True)
    if pdf.stat().st_size <= MAX_PDF_BYTES:
        shutil.copy(pdf, folder / "transcript.pdf")
        pdf_link = f"[pdf]({symbol}/transcript.pdf)"
    else:  # keep the repo small: link to the exchange instead
        (folder / "source_url.txt").write_text(f"{summary.source_url}\n", encoding="utf-8")
        pdf_link = f"[source]({summary.source_url})"

    check = summary.meta.verification
    return (
        f"| {sample.company.name} | {sample.company.sector} | {summary.quarter} "
        f"| {summary.call_date} | {', '.join(sample.models)} "
        f"| {check.kept} / {check.flagged} / {check.dropped} "
        f"| [md]({symbol}/summary.md) · [json]({symbol}/summary.json) · "
        f"[text]({symbol}/transcript.txt) · {pdf_link} |"
    )


async def _why_no_summary(repo: Repository, company_id: int) -> str:
    """The reason on the company's newest transcript filing (e.g. transcript only on the
    company website), for the README's "not here" list."""
    filings = await repo.list_filings(company_id=company_id, limit=500)  # newest first
    for filing in filings:
        if filing.classification is Classification.TRANSCRIPT and filing.canonical_id is None:
            return f"{filing.status.lower()}, {filing.status_reason or 'no reason recorded'}"
    return "no transcript filed yet"


def _readme(rows: list[str], missing: list[str], prompt_versions: list[str]) -> str:
    not_here = "\n".join(f"- {line}" for line in missing) or "- (none)"
    return f"""# Sample outputs

Real output of the pipeline: the latest earnings call of every watchlist company that filed a
transcript PDF on NSE/BSE. Generated from the database by `make samples`
(`scripts/make_samples.py`). Each folder holds:

| File | What it is |
|---|---|
| `transcript.pdf` | the PDF as downloaded from the exchange (`source_url.txt` if over 5 MB) |
| `transcript.txt` | the cleaned text the summary was built from, and checked against |
| `summary.json` | the summary in the assignment's schema, with evidence quotes per item |
| `summary.md` | the same summary as Markdown, as served by `GET /api/summaries/{{id}}/markdown` |

| Company | Sector | Quarter | Call date | Model | Kept / flagged / dropped | Files |
|---|---|---|---|---|---|---|
{chr(10).join(rows)}

**Kept / flagged / dropped** is the result of the grounding check, which runs in code, not in
the LLM. Every item must carry verbatim quotes that are found in `transcript.txt`, and every
number in the item's own words must appear in those quotes; a fact (key metric, guidance,
management commentary) also needs a quote from someone other than a questioner. Otherwise the
item is **dropped**. A kept item is **flagged** (⚠ with the reason, in the Markdown and the UI)
when its paraphrase uses a key term, or its metric/segment name a word, that its quotes don't
contain, when a quote matched only approximately, or when the speaker differs. Flagged items
are counted in kept.

**Models.** Only summaries written by a full Flash model ({", ".join(sorted(FULL_FLASH_MODELS))})
are used here, never the lite fallback. The model that answered each call is in the footer of
every `summary.md` and in `meta.calls`. Prompt version: {", ".join(prompt_versions)}.

**Not here:**
{not_here}
"""


async def main() -> int:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    try:
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        try:
            symbols = await make_samples(repo, settings, SAMPLES_DIR)
        except NotFullFlashError as error:
            print("Nothing copied. Not written (only) by a full Flash model:", file=sys.stderr)
            for offender in error.offenders:
                print(f"  {offender}", file=sys.stderr)
            return 1
        print(f"wrote {SAMPLES_DIR}/README.md and {', '.join(symbols)}")
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
