"""The Gemini free-tier request budget: how many requests each model may still get today.

The free tier allows a fixed number of requests per model per "quota day", which ends at
midnight US Pacific (13:30 IST in winter). Failed requests count too. So:
  - every request sent is counted in the database (`llm_usage`, per model and quota day), and
    a model at its cap is not asked again until the reset (GeminiClient checks before sending);
  - before a summary starts, its calls are estimated (map chunks + 1 reduce) and it only runs
    on a model whose remaining budget, minus a reserve kept for retries, fits the estimate
    (`choose_model`); otherwise it waits for the reset.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime

from concalliq.logging import get_logger
from concalliq.models import LLMBudgetStatus, utcnow
from concalliq.storage import Repository
from concalliq.timeutils import next_quota_reset, quota_day

log = get_logger(__name__)


class CallBudget:
    def __init__(
        self,
        repo: Repository,
        *,
        daily_limit: int = 20,
        limits: Mapping[str, int] | None = None,
        reserve: int = 2,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._repo = repo
        self._daily_limit = daily_limit
        self._limits = dict(limits or {})
        self.reserve = reserve
        self._now = now

    def limit(self, model: str) -> int:
        return self._limits.get(model, self._daily_limit)

    def quota_day(self) -> date:
        return quota_day(self._now())

    def resets_at(self) -> datetime:
        """When today's budgets start again (midnight US Pacific), in UTC."""
        return next_quota_reset(self._now())

    async def status(self, models: Sequence[str]) -> list[LLMBudgetStatus]:
        """Today's budget of each model (for `summarize --plan` and the health endpoint)."""
        day = self.quota_day()
        usage = await self._repo.get_llm_usage(day)
        statuses = []
        for model in models:
            limit = self.limit(model)
            today = usage.get(model)
            used = limit if today and today.exhausted else (today.calls if today else 0)
            remaining = max(limit - used, 0)
            statuses.append(
                LLMBudgetStatus(
                    model=model,
                    quota_day=day,
                    limit=limit,
                    reserve=self.reserve,
                    used=min(used, limit),
                    failed=today.failed_calls if today else 0,
                    remaining=remaining,
                    plannable=max(remaining - self.reserve, 0),
                    resets_at=self.resets_at(),
                )
            )
        return statuses

    async def remaining(self, model: str) -> int:
        """Requests that may still be sent to `model` today (the hard cap)."""
        [status] = await self.status([model])
        return status.remaining

    async def plannable(self, models: Sequence[str]) -> dict[str, int]:
        """model -> requests new summaries may be planned with today (reserve kept back)."""
        return {s.model: s.plannable for s in await self.status(models)}

    async def record(self, model: str, *, ok: bool) -> None:
        await self._repo.record_llm_call(model, self.quota_day(), ok=ok)

    async def mark_exhausted(self, model: str) -> None:
        """Gemini says the quota is spent, whatever our count says (another machine, say)."""
        await self._repo.mark_llm_quota_exhausted(model, self.quota_day())
        log.warning("llm_quota_exhausted", model=model, resets_at=self.resets_at().isoformat())


def estimate_calls(chunks: int) -> int:
    """Requests a summary needs: one map call per chunk plus one reduce call (retries are what
    the reserve is for)."""
    return chunks + 1


def choose_model(estimate: int, chain: Sequence[str], plannable: Mapping[str, int]) -> str | None:
    """The first model in the chain (primary first) with room for the whole summary, or None
    if none has: then the summary waits for the reset rather than stopping halfway."""
    return next((model for model in chain if plannable.get(model, 0) >= estimate), None)
