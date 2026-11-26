"""The summarize stage: canonical EXTRACTED transcripts -> verified JSON + Markdown summaries.

Map-reduce, even though Gemini could read a whole transcript at once: per-chunk extraction
yields quote-level evidence for every item, and it is what makes long transcripts reliable.
  1. chunk the speaker turns (concalliq/summarize/chunker.py);
  2. map: one LLM call per chunk extracts candidate items, each with verbatim evidence;
  3. reduce: one LLM call merges them, writes the TL;DR from the merged items, scores tone;
  4. verify in code (concalliq/summarize/verify.py): unsupported items are dropped;
  5. render Markdown; save to data/summaries/<company>/<FYxx-Qn>.json/.md and the DB.
Every LLM call goes through the disk cache first and retries once on invalid JSON.
Only canonical filings are summarised: status EXTRACTED (never DUPLICATE / SUPERSEDED /
SKIPPED). Invalid JSON twice -> FAILED. API unavailable (quota, or every model in the fallback
chain overloaded) -> the filing stays EXTRACTED with a "summary postponed" status_reason (it isn't
the filing's fault, so no attempt is counted) and the run stops early, because every other filing
would hit the same outage; the next run tries again.
"""

import hashlib
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from concalliq.config import Settings
from concalliq.logging import get_logger
from concalliq.models import (
    Company,
    ConcallSummary,
    DocumentSource,
    ExtractedTranscript,
    Filing,
    FilingStatus,
    LLMCallRecord,
    SummaryMeta,
    SummarySource,
    TokenUsage,
    VerificationStats,
)
from concalliq.storage import Repository
from concalliq.summarize.chunker import Chunk, chunk_turns
from concalliq.summarize.llm import (
    GeminiClient,
    LLMClient,
    LLMError,
    LLMOutputError,
    LLMRequest,
    LLMResult,
    LLMUnavailableError,
    ResponseCache,
)
from concalliq.summarize.markdown import render_markdown
from concalliq.summarize.prompts import (
    MAP_SYSTEM,
    PROMPT_VERSION,
    REDUCE_SYSTEM,
    map_prompt,
    reduce_prompt,
)
from concalliq.summarize.schema import ID_PREFIX, SECTIONS, MapOutput, ReduceOutput, llm_schema
from concalliq.summarize.verify import verify_summary

log = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)

# status_reason of an EXTRACTED filing whose summary waits for the LLM API to come back.
POSTPONED_NOTE = "summary postponed"
_SUMMARISED_NOTE = "summarised"  # start of the notes this stage writes on success


class MissingApiKeyError(LLMError):
    """GEMINI_API_KEY is not configured."""


@dataclass
class SummarizeReport:
    summarized: list[ConcallSummary] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    api_unavailable: bool = False  # the run stopped early because the LLM API was down


@dataclass
class _CallStats:
    """LLM accounting for one summary."""

    calls: int = 0
    cached: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    records: list[LLMCallRecord] = field(default_factory=list)  # every call, cache hits too

    def models_used(self) -> list[str]:
        """Models that answered, in order of first use (a fallback shows up here)."""
        return list(dict.fromkeys(record.model for record in self.records))


class SummarizeService:
    def __init__(
        self,
        repo: Repository,
        llm: LLMClient,
        cache: ResponseCache,
        *,
        data_dir: Path,
        summaries_dir: Path,
        max_attempts: int,
        chunk_tokens: int = 7000,
        overlap_chars: int = 600,
        min_score: int = 92,
        map_thinking: str = "low",
        reduce_thinking: str = "medium",
    ) -> None:
        self._repo = repo
        self._llm = llm
        self._cache = cache
        self._data_dir = data_dir
        self._summaries_dir = summaries_dir
        self._max_attempts = max_attempts
        self._chunk_tokens = chunk_tokens
        self._overlap_chars = overlap_chars
        self._min_score = min_score
        self._thinking = {"map": map_thinking, "reduce": reduce_thinking}

    async def run(self, filing_ids: Sequence[int] | None = None) -> SummarizeReport:
        """Summarise every canonical EXTRACTED filing (or just `filing_ids`), oldest first."""
        report = SummarizeReport()
        pending = await self._repo.list_filings(
            status=FilingStatus.EXTRACTED, oldest_first=True, limit=10_000
        )
        for filing in pending:
            if filing_ids is None or filing.id in filing_ids:
                await self.summarize(filing, report)
                if report.api_unavailable:
                    log.warning("summarize_run_stopped", reason="LLM API unavailable")
                    break
        return report

    async def summarize(
        self, filing: Filing, report: SummarizeReport, *, again: bool = False
    ) -> None:
        """Summarise one canonical EXTRACTED filing. `again=True` also re-summarises a
        SUMMARIZED one (after a prompt change, or to replace a fallback model's summary)."""
        allowed = {FilingStatus.EXTRACTED} | ({FilingStatus.SUMMARIZED} if again else set())
        if filing.status not in allowed:
            # DUPLICATE / SUPERSEDED / SKIPPED are never summarised: their canonical filing is.
            report.failures.append(
                f"filing {filing.id} is {filing.status}, not a canonical EXTRACTED transcript"
                + ("" if again else " (use again=True / --again to re-summarise)")
            )
            return
        company = await self._repo.get_company(filing.company_id)
        transcript = await self._repo.get_transcript(filing.id)
        if company is None or transcript is None:
            await self._fail_attempt(filing, "no extracted transcript for this filing", report)
            return
        try:
            summary = await self.build_summary(filing, company, transcript)
        except LLMOutputError as exc:
            # The model keeps answering in the wrong shape: retrying the same input won't help.
            await self._repo.mark_failed(filing.id, str(exc))
            report.failures.append(f"filing {filing.id}: {exc}")
            log.warning("summary_failed", filing_id=filing.id, error=str(exc))
            return
        except LLMUnavailableError as exc:
            # Quota or every model overloaded: not the filing's fault, so it stays EXTRACTED
            # (no attempt counted) and the next run retries it. The note says why it waits.
            if filing.status is FilingStatus.EXTRACTED:  # a re-run keeps its old summary
                await self._repo.set_status_reason(
                    filing.id, f"{POSTPONED_NOTE}, will retry: {exc}"
                )
            report.api_unavailable = True
            report.failures.append(f"filing {filing.id}: {exc} (not counted; will retry)")
            log.warning("llm_unavailable", filing_id=filing.id, error=str(exc)[:200])
            return

        markdown = render_markdown(summary)
        self._write_files(company, filing, summary, markdown)
        await self._repo.save_summary(summary, markdown)
        reason = _summarized_reason(filing, summary.meta)
        if filing.status is FilingStatus.EXTRACTED:
            await self._repo.transition(filing.id, FilingStatus.SUMMARIZED, reason=reason)
        elif reason is not None:  # re-summarised: already SUMMARIZED, just update the note
            await self._repo.set_status_reason(filing.id, reason)
        report.summarized.append(summary)

    async def build_summary(
        self, filing: Filing, company: Company, transcript: ExtractedTranscript
    ) -> ConcallSummary:
        started = time.monotonic()
        meta = transcript.metadata
        chunks = chunk_turns(
            transcript.turns, budget_tokens=self._chunk_tokens, overlap_chars=self._overlap_chars
        )
        if not chunks:
            raise LLMOutputError("transcript has no speaker turns to summarise")
        stats = _CallStats()

        candidates: list[dict] = []
        for chunk in chunks:
            prompt = map_prompt(
                chunk, company=company.name, quarter=meta.quarter_label, total_chunks=len(chunks)
            )
            output = await self._structured("map", MAP_SYSTEM, prompt, MapOutput, stats)
            candidates.extend(_candidates(output, chunk))
        log.info("map_done", filing_id=filing.id, chunks=len(chunks), candidates=len(candidates))

        prompt = reduce_prompt(
            candidates,
            company=company.name,
            quarter=meta.quarter_label,
            call_date=meta.call_date.isoformat() if meta.call_date else None,
        )
        merged = _with_unique_ids(
            await self._structured("reduce", REDUCE_SYSTEM, prompt, ReduceOutput, stats)
        )

        source, source_url, sources = await self._sources(filing)
        draft = ConcallSummary(
            filing_id=filing.id,
            company=company.name,
            scrip_code=company.bse_scrip_code,
            nse_symbol=company.nse_symbol,
            quarter=meta.quarter_label,
            call_date=meta.call_date,
            source=source,
            source_url=source_url,
            tldr=merged.tldr,
            tone=merged.tone,
            sources=sources,
            meta=SummaryMeta(
                model=self._llm.model,
                prompt_version=PROMPT_VERSION,
                chunk_count=len(chunks),
                llm_calls=stats.calls,
                cached_calls=stats.cached,
                transcript_sha256=hashlib.sha256(transcript.text.encode()).hexdigest(),
                tokens=stats.usage,
                thinking_levels=dict(self._thinking),
                models_used=stats.models_used(),
                calls=stats.records,
            ),
            **{section: getattr(merged, section) for section in SECTIONS},
        )
        verified, check = verify_summary(
            draft,
            transcript_text=transcript.text,
            turns=transcript.turns,
            min_score=self._min_score,
        )
        _log_verification(filing, check)
        final_meta = verified.meta.model_copy(
            update={"verification": check, "duration_seconds": round(time.monotonic() - started, 1)}
        )
        return verified.model_copy(update={"meta": final_meta})

    async def _structured(
        self, step: str, system: str, prompt: str, model: type[T], stats: _CallStats
    ) -> T:
        """One LLM call returning validated JSON: cache first; on invalid JSON retry once,
        feeding the validation error back; a second failure raises LLMOutputError."""
        request = LLMRequest(
            step=step,
            system=system,
            prompt=prompt,
            schema=llm_schema(model),
            thinking_level=self._thinking[step],
        )
        # Look up under the primary model only: an answer a fallback model gave during an outage
        # is stored under that model's name, so it is never replayed once the primary is back.
        cached = self._cache.get(self._llm.model, request)
        if cached is not None:
            try:
                parsed = model.model_validate_json(cached)
            except ValidationError:
                pass  # an old, incompatible answer: ask again
            else:
                stats.cached += 1
                stats.records.append(LLMCallRecord(step=step, model=self._llm.model, cached=True))
                log.info("llm_cache_hit", step=step)
                return parsed

        result = await self._call(request, stats)
        try:
            parsed = model.model_validate_json(result.text)
        except ValidationError as first_error:
            log.warning("llm_invalid_json", step=step, error=_short(first_error))
            retry = replace(request, prompt=request.prompt + _retry_note(first_error))
            result = await self._call(retry, stats)
            try:
                parsed = model.model_validate_json(result.text)
            except ValidationError as second_error:
                raise LLMOutputError(
                    f"{step}: the model returned invalid JSON twice ({_short(second_error)})"
                ) from second_error
        self._cache.put(result.model or self._llm.model, request, result.text)
        return parsed

    async def _call(self, request: LLMRequest, stats: _CallStats) -> LLMResult:
        result = await self._llm.generate(request)
        stats.calls += 1
        stats.usage = stats.usage + result.usage
        stats.records.append(
            LLMCallRecord(
                step=request.step, model=result.model or self._llm.model, tokens=result.usage
            )
        )
        return result

    async def _sources(self, filing: Filing) -> tuple[str, str | None, list[SummarySource]]:
        """Top-level source + URL (the assignment's fields) and every place it was published."""
        notes = {
            FilingStatus.DUPLICATE: "duplicate",
            FilingStatus.SUPERSEDED: "superseded older upload",
        }
        sources = [
            SummarySource(
                kind="exchange_filing",
                exchange=s.exchange,
                url=s.attachment_url,
                filing_id=s.filing_id,
                note="" if s.is_canonical else notes.get(s.status, s.status.lower()),
            )
            for s in await self._repo.get_sources(filing.id)
        ]
        document = await self._repo.get_document(filing.id)
        if document is not None and document.source is DocumentSource.COMPANY_WEBSITE:
            label = f"company_website (linked from {filing.exchange} filing)"
            sources.append(
                SummarySource(
                    kind="company_website",
                    url=document.source_url,
                    filing_id=filing.id,
                    note=f"linked from {filing.exchange} filing",
                )
            )
            return label, document.source_url, sources
        return filing.exchange.value, filing.attachment_url, sources

    def _write_files(
        self, company: Company, filing: Filing, summary: ConcallSummary, markdown: str
    ) -> None:
        folder = self._summaries_dir / (
            company.nse_symbol or company.bse_scrip_code or company.isin
        )
        stem = _file_stem(summary) or f"filing-{filing.id}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{stem}.json").write_text(
            json.dumps(summary.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (folder / f"{stem}.md").write_text(markdown, encoding="utf-8")
        log.info("summary_written", filing_id=filing.id, path=str(folder / stem))

    async def _fail_attempt(self, filing: Filing, message: str, report: SummarizeReport) -> None:
        updated = await self._repo.record_failure(
            filing.id, message, max_attempts=self._max_attempts
        )
        report.failures.append(f"filing {filing.id}: {message}")
        log.warning(
            "summary_attempt_failed", filing_id=filing.id, attempts=updated.attempts, error=message
        )


def _candidates(output: MapOutput, chunk: Chunk) -> list[dict]:
    """Map items as reduce input: each gets a candidate id and its chunk's session."""
    rows = []
    for section in SECTIONS:
        for number, item in enumerate(getattr(output, section), start=1):
            data = item.model_dump(mode="json", exclude={"id"})
            if section == "notable_qa":
                data["session"] = chunk.session.value  # the chunk knows the session for sure
            rows.append(
                {
                    "cid": f"c{chunk.index + 1}.{ID_PREFIX[section]}{number}",
                    "section": section,
                    "session": chunk.session.value,
                    **data,
                }
            )
    return rows


def _with_unique_ids(output: ReduceOutput) -> ReduceOutput:
    """Ids must be unique for TL;DR references; fill in missing ones and rename repeats."""
    seen: set[str] = set()
    updates = {}
    for section in SECTIONS:
        items = []
        for number, item in enumerate(getattr(output, section), start=1):
            item_id = item.id.strip()
            if not item_id or item_id in seen:
                item_id = f"{ID_PREFIX[section]}{number}"
                while item_id in seen:
                    item_id += "x"
            seen.add(item_id)
            items.append(item.model_copy(update={"id": item_id}))
        updates[section] = items
    return output.model_copy(update=updates)


def _summarized_reason(filing: Filing, meta: SummaryMeta) -> str | None:
    """status_reason for a new summary, or None to keep the current note.

    A new note only when there is something to say: a fallback model wrote (part of) the
    summary, or an old note of ours ("summary postponed", "summarised with fallback ...") must
    not outlive what it described. Otherwise a note like "promoted to canonical: ..." stays.
    """
    fallbacks = [name for name in meta.models_used if name != meta.model]
    if fallbacks:
        names = ", ".join(fallbacks)
        return f"{_SUMMARISED_NOTE} with fallback model {names} ({meta.model} was unavailable)"
    if (filing.status_reason or "").startswith((POSTPONED_NOTE, _SUMMARISED_NOTE)):
        return f"{_SUMMARISED_NOTE} by {meta.model}"
    return None


def _file_stem(summary: ConcallSummary) -> str:
    """'Q2 FY27' -> 'FY27-Q2' (same naming as data/text/)."""
    if not summary.quarter:
        return ""
    quarter, fiscal_year = summary.quarter.split(" ")
    return f"{fiscal_year}-{quarter}"


def _retry_note(error: ValidationError) -> str:
    return (
        "\n\nYOUR PREVIOUS ANSWER WAS INVALID for the required JSON schema:\n"
        f"{_short(error, limit=1500)}\nReturn only valid JSON that matches the schema."
    )


def _short(error: ValidationError, limit: int = 300) -> str:
    return str(error).replace("\n", " ")[:limit]


def _log_verification(filing: Filing, check: VerificationStats) -> None:
    log.info(
        "summary_verified",
        filing_id=filing.id,
        kept=check.kept,
        dropped=check.dropped,
        flagged=check.flagged,
    )
    for issue in check.dropped_items:
        log.info(
            "summary_item_dropped",
            filing_id=filing.id,
            section=issue.section,
            item=issue.item,
            reason=issue.reason,
        )


def build_summarize_service(
    settings: Settings, repo: Repository, *, llm: LLMClient | None = None
) -> SummarizeService:
    """The real service (Gemini). Raises MissingApiKeyError if no key is configured."""
    if llm is None:
        if settings.gemini_api_key is None or not settings.gemini_api_key.get_secret_value():
            raise MissingApiKeyError(
                "GEMINI_API_KEY is not set. Add it to .env (see .env.example) to summarise."
            )
        llm = GeminiClient(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=settings.gemini_model,
            requests_per_minute=settings.gemini_requests_per_minute,
            max_attempts=settings.gemini_max_attempts,
            timeout_seconds=settings.gemini_timeout_seconds,
            fallback_models=settings.fallback_models,
        )
    return SummarizeService(
        repo,
        llm,
        ResponseCache(
            settings.llm_cache_dir,
            prompt_version=PROMPT_VERSION,
            enabled=settings.llm_cache_enabled,
        ),
        data_dir=settings.data_dir,
        summaries_dir=settings.summaries_dir,
        max_attempts=settings.max_attempts,
        chunk_tokens=settings.summary_chunk_tokens,
        overlap_chars=settings.summary_overlap_chars,
        min_score=settings.grounding_min_score,
        map_thinking=settings.gemini_map_thinking_level,
        reduce_thinking=settings.gemini_reduce_thinking_level,
    )
