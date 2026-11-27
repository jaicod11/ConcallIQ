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
A summary that a fallback model wrote (all or part of) is queued for an upgrade
(Repository.schedule_summary_upgrade): once the primary model is expected back (its quota
resets), `upgrade()` redoes it and replaces it. An upgrade may only use models ranked above the
weakest one that wrote the summary: a lite summary may go to the primary or, if that is out, to
the full Flash model between them (gemini-3.6-flash); that one's own upgrade to the primary then
waits for the next quota reset. An upgrade never falls back to a model as weak as the original.

Free-tier budget (summarize/budget.py): before a summary starts, its calls are estimated (map
chunks + 1 reduce) and it runs on the first model of the chain whose remaining daily budget,
minus the reserve, fits. If none does it waits as EXTRACTED, "postponed: daily LLM budget
exhausted, resumes after <time IST>". Summaries run one at a time, so a plan stays valid while
it runs. `plan()` shows all this without calling the API (`summarize --plan`).
"""

import asyncio
import hashlib
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from concalliq.config import Settings
from concalliq.logging import get_logger
from concalliq.models import (
    Classification,
    Company,
    ConcallSummary,
    DocumentSource,
    ExtractedTranscript,
    Filing,
    FilingSource,
    FilingStatus,
    LLMBudgetStatus,
    LLMCallRecord,
    SummaryMeta,
    SummarySource,
    TokenUsage,
    VerificationStats,
    utcnow,
)
from concalliq.storage import Repository
from concalliq.summarize.budget import CallBudget, choose_model, estimate_calls
from concalliq.summarize.chunker import Chunk, chunk_turns
from concalliq.summarize.llm import (
    GeminiClient,
    LLMClient,
    LLMError,
    LLMOutputError,
    LLMRequest,
    LLMResult,
    LLMUnavailableError,
    NoKeyLLMClient,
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
from concalliq.timeutils import format_ist, next_quota_reset

log = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)

# status_reason of an EXTRACTED filing whose summary waits for the LLM API to come back,
# or (BUDGET_NOTE) for today's request budget to reset.
POSTPONED_NOTE = "summary postponed"
BUDGET_NOTE = "postponed: daily LLM budget exhausted"
_UNLIMITED = 10**9  # plannable requests without a budget (tests, a paid key)
_SUMMARISED_NOTE = "summarised"  # start of the notes this stage writes on success


class MissingApiKeyError(LLMError):
    """GEMINI_API_KEY is not configured."""


@dataclass
class SummarizeReport:
    summarized: list[ConcallSummary] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    api_unavailable: bool = False  # the run stopped early because the LLM API was down
    # filing id -> when it can run: waiting for the daily budget to reset (not a failure)
    postponed: dict[int, datetime] = field(default_factory=dict)


@dataclass(frozen=True)
class SummaryPlan:
    """What summarising one filing would take today, worked out without calling the API."""

    filing_id: int
    company: str
    quarter: str | None
    chunks: int
    calls: int  # estimated requests: chunks + 1 reduce
    model: str | None  # the model it would start on; None = postponed until `resumes_at`
    upgrade: bool = False  # redo with the primary only (a fallback model wrote it)
    resumes_at: datetime | None = None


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

    def writer(self) -> str | None:
        """The model that answered the last call (the reduce): the one that wrote the summary."""
        return self.records[-1].model if self.records else None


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
        key_terms: Sequence[str] = (),
        upgrade_retry_minutes: int = 60,
        budget: CallBudget | None = None,
        now: Callable[[], datetime] = utcnow,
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
        self._key_terms = tuple(key_terms)
        self._upgrade_retry = timedelta(minutes=upgrade_retry_minutes)
        self._now = now
        self._budget = budget
        # One summary at a time: a budget plan only holds if nothing else spends that budget.
        self._llm_lock = asyncio.Lock()

    @property
    def llm(self) -> LLMClient:
        return self._llm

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

    async def upgrade(self, filing: Filing, report: SummarizeReport) -> None:
        """Redo a summary a fallback model wrote with a better model, replacing the old one.

        Only models ranked above the weakest one that wrote it may answer (`_upgrade_chain`):
        falling back to an equally weak model would spend quota on an equally weak summary.
        If none of them is available, the old summary stays and the upgrade is re-queued.
        """
        await self.summarize(filing, report, again=True, upgrade=True)

    async def summarize(
        self,
        filing: Filing,
        report: SummarizeReport,
        *,
        again: bool = False,
        upgrade: bool = False,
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
        async with self._llm_lock:
            await self._summarize(filing, company, transcript, report, upgrade=upgrade)

    async def _summarize(
        self,
        filing: Filing,
        company: Company,
        transcript: ExtractedTranscript,
        report: SummarizeReport,
        *,
        upgrade: bool,
    ) -> None:
        chain = await self._upgrade_chain(filing) if upgrade else self._chain()
        [plan] = self._plan(
            [(filing, company, transcript)], chain, await self._plannable(chain), upgrade=upgrade
        )
        if plan.model is None:
            await self._postpone_for_budget(filing, plan, report)
            return
        try:
            draft = await self.build_draft(
                filing, company, transcript, models=chain[chain.index(plan.model) :]
            )
        except LLMOutputError as exc:
            # The model keeps answering in the wrong shape: retrying the same input won't help.
            if filing.status is FilingStatus.SUMMARIZED:
                # A re-run (--again / upgrade): the old summary stays; don't retry this upgrade.
                await self._repo.clear_summary_upgrade(filing.id)
            else:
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
            if upgrade:  # try again when the primary should be back
                await self._repo.schedule_summary_upgrade(
                    filing.id,
                    due_at=await self._primary_back_at(),
                    reason=f"upgrade postponed: {exc}",
                )
            report.api_unavailable = True
            report.failures.append(f"filing {filing.id}: {exc} (not counted; will retry)")
            log.warning("llm_unavailable", filing_id=filing.id, error=str(exc)[:200])
            return

        summary = self.verify(filing, draft, transcript)
        if filing.status is FilingStatus.SUMMARIZED and summary.meta.verification.kept == 0:
            # A re-run (upgrade / --again) whose items were all dropped would replace a real
            # summary with an empty one: the old one stays, as on invalid JSON.
            await self._repo.clear_summary_upgrade(filing.id)
            report.failures.append(
                f"filing {filing.id}: no item survived the check; kept the old summary"
            )
            log.warning("summary_not_replaced", filing_id=filing.id, reason="nothing kept")
            return
        markdown = render_markdown(summary)
        self._write_files(company, filing, summary, markdown, draft=draft)
        await self._repo.save_summary(summary, markdown)
        await self._queue_upgrade_if_needed(filing, summary.meta, upgrade=upgrade)
        reason = _summarized_reason(filing, summary.meta)
        if filing.status is FilingStatus.EXTRACTED:
            await self._repo.transition(filing.id, FilingStatus.SUMMARIZED, reason=reason)
        elif reason is not None:  # re-summarised: already SUMMARIZED, just update the note
            await self._repo.set_status_reason(filing.id, reason)
        report.summarized.append(summary)

    async def reverify(self, filing: Filing, report: SummarizeReport) -> None:
        """Re-run the grounding check (no LLM calls): after the verifier or the transcript text
        changed. It starts from the saved unverified draft (<stem>.draft.json), so re-running
        it is repeatable and an item dropped by an older, buggier check can come back. Without
        a draft (summaries older than drafts), the stored summary is checked instead."""
        summary = await self._repo.get_summary(filing.id)
        transcript = await self._repo.get_transcript(filing.id)
        company = await self._repo.get_company(filing.company_id)
        if summary is None or transcript is None or company is None:
            report.failures.append(f"filing {filing.id}: no stored summary to re-verify")
            return
        draft_path = self._draft_path(company, filing, summary)
        if draft_path.exists():
            draft = ConcallSummary.model_validate_json(draft_path.read_text(encoding="utf-8"))
        else:
            draft = summary
            log.warning("reverify_without_draft", filing_id=filing.id, path=str(draft_path))
        verified = self.verify(filing, draft, transcript)
        markdown = render_markdown(verified)
        self._write_files(company, filing, verified, markdown)
        await self._repo.save_summary(verified, markdown)
        report.summarized.append(verified)

    async def refresh_sources(self, filing: Filing) -> ConcallSummary | None:
        """Update a stored summary's `sources` (no LLM): a copy of the transcript turned up on
        the other exchange (or an audio-only announcement was linked) after it was summarised.
        Returns the updated summary, or None if nothing changed."""
        summary = await self._repo.get_summary(filing.id)
        company = await self._repo.get_company(filing.company_id)
        if summary is None or company is None:
            return None
        source, source_url, sources = await self._sources(filing)
        if sources == summary.sources:
            return None
        updated = summary.model_copy(
            update={"source": source, "source_url": source_url, "sources": sources}
        )
        markdown = render_markdown(updated)
        self._write_files(company, filing, updated, markdown)
        await self._repo.save_summary(updated, markdown)
        log.info("summary_sources_updated", filing_id=filing.id, sources=len(sources))
        return updated

    def verify(
        self, filing: Filing, draft: ConcallSummary, transcript: ExtractedTranscript
    ) -> ConcallSummary:
        """The grounding check (verify.py) applied to a draft; its stats go into meta."""
        verified, check = verify_summary(
            draft,
            transcript_text=transcript.text,
            turns=transcript.turns,
            min_score=self._min_score,
            key_terms=self._key_terms,
        )
        _log_verification(filing, check)
        meta = verified.meta.model_copy(
            update={
                "verification": check,
                "transcript_sha256": hashlib.sha256(transcript.text.encode()).hexdigest(),
            }
        )
        return verified.model_copy(update={"meta": meta})

    async def build_summary(
        self,
        filing: Filing,
        company: Company,
        transcript: ExtractedTranscript,
        *,
        models: Sequence[str] | None = None,
    ) -> ConcallSummary:
        """Draft (LLM) + grounding check (code): the verified summary, without saving it."""
        draft = await self.build_draft(filing, company, transcript, models=models)
        return self.verify(filing, draft, transcript)

    async def build_draft(
        self,
        filing: Filing,
        company: Company,
        transcript: ExtractedTranscript,
        *,
        models: Sequence[str] | None = None,
    ) -> ConcallSummary:
        """Map-reduce with the LLM: the merged summary as the model wrote it, not yet checked.
        `models`: the chain to ask (default: all of the client's models, primary first)."""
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
                chunk,
                company=company.name,
                quarter=meta.quarter_label,
                total_chunks=len(chunks),
                sector=company.sector,
            )
            output = await self._structured(
                "map", MAP_SYSTEM, prompt, MapOutput, stats, models=models
            )
            candidates.extend(_candidates(output, chunk))
        log.info("map_done", filing_id=filing.id, chunks=len(chunks), candidates=len(candidates))
        if not candidates:  # the reduce answer would be rejected as empty: don't spend on it
            raise LLMOutputError("map: the model found nothing to summarise in any chunk")

        prompt = reduce_prompt(
            candidates,
            company=company.name,
            quarter=meta.quarter_label,
            call_date=meta.call_date.isoformat() if meta.call_date else None,
        )
        merged = _with_unique_ids(
            await self._structured(
                "reduce", REDUCE_SYSTEM, prompt, ReduceOutput, stats, models=models
            )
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
                model=stats.writer() or self._llm.model,
                primary_model=self._llm.model,
                prompt_version=PROMPT_VERSION,
                chunk_count=len(chunks),
                llm_calls=stats.calls,
                cached_calls=stats.cached,
                transcript_sha256=hashlib.sha256(transcript.text.encode()).hexdigest(),
                tokens=stats.usage,
                thinking_levels=dict(self._thinking),
                models_used=stats.models_used(),
                calls=stats.records,
                duration_seconds=round(time.monotonic() - started, 1),
            ),
            **{section: getattr(merged, section) for section in SECTIONS},
        )
        return draft

    async def _structured(
        self,
        step: str,
        system: str,
        prompt: str,
        model: type[T],
        stats: _CallStats,
        *,
        models: Sequence[str] | None = None,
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

        result = await self._call(request, stats, models=models)
        try:
            parsed = model.model_validate_json(result.text)
        except ValidationError as first_error:
            log.warning("llm_invalid_json", step=step, error=_short(first_error))
            retry = replace(request, prompt=request.prompt + _retry_note(first_error))
            result = await self._call(retry, stats, models=models)
            try:
                parsed = model.model_validate_json(result.text)
            except ValidationError as second_error:
                raise LLMOutputError(
                    f"{step}: the model returned invalid JSON twice ({_short(second_error)})"
                ) from second_error
        self._cache.put(result.model or self._llm.model, request, result.text)
        return parsed

    async def _call(
        self, request: LLMRequest, stats: _CallStats, *, models: Sequence[str] | None
    ) -> LLMResult:
        result = await self._llm.generate(request, models=models)
        stats.calls += 1
        stats.usage = stats.usage + result.usage
        stats.records.append(
            LLMCallRecord(
                step=request.step,
                model=result.model or self._llm.model,
                tokens=result.usage,
                fallback_reason=result.fallback_reason,
            )
        )
        return result

    def _next_reset(self) -> datetime:
        return self._budget.resets_at() if self._budget else next_quota_reset(self._now())

    async def _primary_back_at(self) -> datetime:
        """When to try the primary model again: when its quota resets, if Gemini said so
        (retryDelay) or its daily budget is used up; otherwise after the configured wait (a 503
        gives no time)."""
        known = self._llm.available_at(self._llm.model)
        if known is not None:
            return known
        primary = self._llm.model
        if self._budget is not None and (await self._plannable([primary]))[primary] <= 0:
            return self._budget.resets_at()
        return self._now() + self._upgrade_retry

    # ------------------------------------------------------------------ the daily budget

    async def plan(
        self, filings: Sequence[Filing], *, upgrades: Sequence[Filing] = ()
    ) -> list[SummaryPlan]:
        """Which model each filing would run on with today's remaining budget, in queue order
        (each planned summary uses up its estimate): new summaries first, then upgrades (each
        on the models above its own, see `_upgrade_chain`) with what they leave, as the worker
        does. No API call."""
        chain = self._chain()
        plannable = await self._plannable(chain)
        new = self._plan(await self._load(filings), chain, plannable)
        redo: list[SummaryPlan] = []
        for item in await self._load(upgrades):
            upgrade_chain = await self._upgrade_chain(item[0])
            redo += self._plan([item], upgrade_chain, plannable, upgrade=True)
        return new + redo

    async def _load(
        self, filings: Sequence[Filing]
    ) -> list[tuple[Filing, Company, ExtractedTranscript]]:
        loaded = []
        for filing in filings:
            company = await self._repo.get_company(filing.company_id)
            transcript = await self._repo.get_transcript(filing.id)
            if company is not None and transcript is not None:
                loaded.append((filing, company, transcript))
        return loaded

    async def budget_status(self) -> list[LLMBudgetStatus]:
        """Today's budget per model of the chain; the hook for GET /api/health (Phase 5)."""
        if self._budget is None:
            return []
        return await self._budget.status(self._llm.models)

    def _plan(
        self,
        items: Sequence[tuple[Filing, Company, ExtractedTranscript]],
        chain: list[str],
        plannable: dict[str, int],
        *,
        upgrade: bool = False,
    ) -> list[SummaryPlan]:
        plans = []
        for filing, company, transcript in items:
            chunks = len(
                chunk_turns(
                    transcript.turns,
                    budget_tokens=self._chunk_tokens,
                    overlap_chars=self._overlap_chars,
                )
            )
            calls = estimate_calls(chunks)
            model = choose_model(calls, chain, plannable)
            if model is not None:
                plannable[model] -= calls  # the next filing in the queue gets what's left
            plans.append(
                SummaryPlan(
                    filing_id=filing.id,
                    company=company.name,
                    quarter=transcript.metadata.quarter_label,
                    chunks=chunks,
                    calls=calls,
                    model=model,
                    upgrade=upgrade,
                    resumes_at=None if model or self._budget is None else self._budget.resets_at(),
                )
            )
        return plans

    def _chain(self) -> list[str]:
        """The models a new summary may use: the whole chain, primary first."""
        return list(self._llm.models)

    async def _upgrade_chain(self, filing: Filing) -> list[str]:
        """The models an upgrade may use: those ranked above the weakest model that wrote the
        current summary. With the default chain a lite summary may go to gemini-3.8-flash or
        gemini-3.6-flash, a gemini-3.6-flash summary only to gemini-3.8-flash. A summary by a
        model outside the chain (an old GEMINI_MODEL) can only be redone by the primary."""
        chain = self._chain()
        summary = await self._repo.get_summary(filing.id)
        used = (summary.meta.models_used or [summary.meta.model]) if summary else []
        if not used or any(model not in chain for model in used):
            return chain[:1]
        weakest = max(chain.index(model) for model in used)
        return chain[:weakest] or chain[:1]

    async def _plannable(self, chain: Sequence[str]) -> dict[str, int]:
        if self._budget is None:
            return dict.fromkeys(chain, _UNLIMITED)
        return await self._budget.plannable(chain)

    async def _postpone_for_budget(
        self, filing: Filing, plan: SummaryPlan, report: SummarizeReport
    ) -> None:
        """Not enough budget on any model for this summary today: wait for the reset."""
        assert self._budget is not None  # without a budget every plan fits
        resumes_at = self._budget.resets_at()
        reason = f"{BUDGET_NOTE}, resumes after {format_ist(resumes_at)}"
        if plan.upgrade:
            await self._repo.schedule_summary_upgrade(
                filing.id, due_at=resumes_at, reason=f"upgrade {reason}"
            )
        elif filing.status is FilingStatus.EXTRACTED and filing.status_reason != reason:
            await self._repo.set_status_reason(filing.id, reason)
        report.postponed[filing.id] = resumes_at
        log.info(
            "summary_postponed_budget",
            filing_id=filing.id,
            calls=plan.calls,
            resumes_at=resumes_at.isoformat(),
        )

    async def _queue_upgrade_if_needed(
        self, filing: Filing, meta: SummaryMeta, *, upgrade: bool = False
    ) -> None:
        """A summary (partly) by a fallback model is queued to be redone with the primary;
        one written by the primary alone ends any queued upgrade."""
        fallbacks = [name for name in meta.models_used if name != meta.primary_model]
        if not fallbacks:
            await self._repo.clear_summary_upgrade(filing.id)
            return
        why = next((c.fallback_reason for c in meta.calls if c.fallback_reason), "")
        if not why and meta.primary_model not in meta.models_used:
            why = f"{meta.primary_model} had no daily budget left"
        if upgrade:
            # An upgrade that got a better model but not the primary (lite -> 3.6-flash while
            # 3.8-flash was out): good enough for today, so the last step up waits for the next
            # quota reset rather than spending the primary's requests on retries today.
            due_at = self._next_reset()
        else:
            due_at = await self._primary_back_at()
        await self._repo.schedule_summary_upgrade(
            filing.id,
            due_at=due_at,
            reason=f"written by {', '.join(fallbacks)}" + (f" ({why})" if why else ""),
        )
        log.info("summary_upgrade_queued", filing_id=filing.id, due_at=due_at.isoformat())

    async def _sources(self, filing: Filing) -> tuple[str, str | None, list[SummarySource]]:
        """Top-level source + URL (the assignment's fields) and every place it was published."""
        sources = [
            SummarySource(
                kind="exchange_filing",
                exchange=s.exchange,
                url=s.attachment_url,
                filing_id=s.filing_id,
                note="" if s.is_canonical else _source_note(s),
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

    def _summary_stem(self, company: Company, filing: Filing, summary: ConcallSummary) -> Path:
        """data/summaries/<company>/<FYxx-Qn> (without an extension)."""
        folder = self._summaries_dir / (
            company.nse_symbol or company.bse_scrip_code or company.isin
        )
        return folder / (_file_stem(summary) or f"filing-{filing.id}")

    def _draft_path(self, company: Company, filing: Filing, summary: ConcallSummary) -> Path:
        stem = self._summary_stem(company, filing, summary)
        return stem.with_name(f"{stem.name}.draft.json")

    def _write_files(
        self,
        company: Company,
        filing: Filing,
        summary: ConcallSummary,
        markdown: str,
        *,
        draft: ConcallSummary | None = None,
    ) -> None:
        """<stem>.json + <stem>.md, and the unverified <stem>.draft.json for --reverify."""
        stem = self._summary_stem(company, filing, summary)
        stem.parent.mkdir(parents=True, exist_ok=True)
        files = {stem.with_name(f"{stem.name}.json"): summary}
        if draft is not None:
            files[self._draft_path(company, filing, summary)] = draft
        for path, content in files.items():
            path.write_text(
                json.dumps(content.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        stem.with_name(f"{stem.name}.md").write_text(markdown, encoding="utf-8")
        log.info("summary_written", filing_id=filing.id, path=str(stem))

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


def _source_note(source: FilingSource) -> str:
    """Why a non-canonical filing is listed as a source of the summary."""
    if source.classification is Classification.AUDIO_ONLY:
        return "audio recording of the call"
    return {
        FilingStatus.DUPLICATE: "duplicate",
        FilingStatus.SUPERSEDED: "superseded older upload",
    }.get(source.status, source.status.lower())


def _summarized_reason(filing: Filing, meta: SummaryMeta) -> str | None:
    """status_reason for a new summary, or None to keep the current note.

    A new note only when there is something to say: a fallback model wrote (part of) the
    summary, or an old note of ours ("summary postponed", "summarised with fallback ...") must
    not outlive what it described. Otherwise a note like "promoted to canonical: ..." stays.
    """
    fallbacks = [name for name in meta.models_used if name != meta.primary_model]
    if fallbacks:
        names = ", ".join(fallbacks)
        return (
            f"{_SUMMARISED_NOTE} with fallback model {names} ({meta.primary_model} was unavailable)"
        )
    if (filing.status_reason or "").startswith((POSTPONED_NOTE, BUDGET_NOTE, _SUMMARISED_NOTE)):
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
    settings: Settings,
    repo: Repository,
    *,
    llm: LLMClient | None = None,
    require_key: bool = True,
) -> SummarizeService:
    """The real service (Gemini). Without GEMINI_API_KEY: raises MissingApiKeyError, or with
    require_key=False uses NoKeyLLMClient (summaries wait; re-verifying and --plan need no key).
    The daily request budget (CallBudget, counted in the DB) is shared by the Gemini client,
    which counts and caps requests, and the service, which plans summaries with it."""
    budget = CallBudget(
        repo,
        daily_limit=settings.gemini_daily_limit,
        limits=settings.gemini_daily_limits,
        reserve=settings.gemini_budget_reserve,
    )
    has_key = settings.gemini_api_key is not None and settings.gemini_api_key.get_secret_value()
    if llm is None and not has_key:
        if require_key:
            raise MissingApiKeyError(
                "GEMINI_API_KEY is not set. Add it to .env (see .env.example) to summarise."
            )
        llm = NoKeyLLMClient(settings.gemini_model, settings.fallback_models)
    if llm is None:
        assert settings.gemini_api_key is not None
        llm = GeminiClient(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=settings.gemini_model,
            requests_per_minute=settings.gemini_requests_per_minute,
            max_attempts=settings.gemini_max_attempts,
            timeout_seconds=settings.gemini_timeout_seconds,
            fallback_models=settings.fallback_models,
            budget=budget,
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
        key_terms=settings.grounding_key_terms,
        upgrade_retry_minutes=settings.summary_upgrade_retry_minutes,
        budget=budget,
    )
