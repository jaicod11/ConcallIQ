"""The LLM layer: a small protocol, the Gemini implementation, a disk cache and a fake for tests.

The rest of the summarize stage only sees `LLMClient.generate(LLMRequest) -> LLMResult`, so the
model can be swapped (or faked) without touching the map/reduce logic.
"""

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from concalliq.logging import get_logger
from concalliq.models import TokenUsage, utcnow
from concalliq.net.http import HostRateLimiter
from concalliq.summarize.budget import CallBudget
from concalliq.timeutils import format_ist

log = get_logger(__name__)

# Statuses worth retrying: rate limited, or the service is overloaded / briefly down.
_RETRYABLE_CODES = frozenset({429, 500, 502, 503, 504})
# Of those, the ones that mean "this model is overloaded": worth trying another model.
_OVERLOADED_CODES = frozenset({500, 502, 503, 504})
# Never sleep longer than this for one retry, even if the API asks for more.
_MAX_RETRY_DELAY_SECONDS = 90.0


class LLMError(Exception):
    """Base class for LLM failures."""


class LLMUnavailableError(LLMError):
    """The API could not answer (quota, outage, network) even after retries. Retry later."""


class ModelUnavailableError(LLMError):
    """One model can't answer right now (overloaded, or its daily quota is spent): the call
    moves on to the next model in the chain. `retry_after` (seconds) is known for quotas."""

    def __init__(self, reason: str, *, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class LLMOutputError(LLMError):
    """The model answered, but not with valid JSON for the schema (even after a retry)."""


@dataclass(frozen=True)
class LLMRequest:
    step: str  # "map" / "reduce": for logs, cache keys and thinking level
    system: str
    prompt: str
    schema: dict[str, Any]  # JSON schema the answer must follow
    thinking_level: str  # minimal / low / medium / high


@dataclass(frozen=True)
class LLMResult:
    text: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    model: str = ""  # the model that actually answered (a fallback, if the primary was down)
    fallback_reason: str = ""  # why the models before it were passed over, if any


class LLMClient(Protocol):
    model: str  # the primary model
    models: list[str]  # the whole chain, primary first

    async def generate(
        self, request: LLMRequest, *, models: Sequence[str] | None = None
    ) -> LLMResult:
        """Ask the chain `models` (default: all of them), in order. A summary may start further
        down the chain when the primary has no budget left, and an upgrade of a fallback
        summary passes [primary] only (falling back again would just spend another model's
        quota on another fallback summary)."""
        ...

    def available_at(self, model: str) -> datetime | None:
        """When `model` is expected to answer again (its quota resets), if it is known to be
        unavailable now; else None."""
        ...


# ---------------------------------------------------------------------- Gemini


class GeminiClient:
    """Gemini through the official google-genai SDK.

    temperature 0 and a JSON response schema (structured output); a client-side rate limiter for
    free-tier RPM limits; retries with exponential backoff on 429/5xx (honouring the delay the
    API suggests); token usage logged for every call.

    Fallback chain: the same call moves on to the next model in `fallback_models` when a model
      - is still overloaded (503 / 5xx / connection errors) after its retries, or
      - answers 429 with a retryDelay longer than we retry for (~90 s): its daily quota is
        spent, so it is out for the day. It is remembered as unavailable until the quota
        resets, so later calls skip it without spending a request.
    A short 429 (per-minute rate limit) never falls back: it backs off as Gemini asks.
    Each result says which model answered and why earlier ones were passed over.

    With a `budget` (CallBudget), every request sent is counted per model and quota day, failed
    ones too (the free tier counts them), and a model at its daily cap is skipped without a
    request, like one whose quota Gemini said is spent (that is recorded in the budget too).
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        requests_per_minute: int,
        max_attempts: int,
        timeout_seconds: float,
        fallback_models: Sequence[str] = (),
        sdk_client: Any = None,  # injected in tests; normally built from api_key
        sleep: Callable[[float], Any] = asyncio.sleep,
        now: Callable[[], datetime] = utcnow,
        budget: CallBudget | None = None,
    ) -> None:
        if sdk_client is None:
            from google import genai
            from google.genai import types

            sdk_client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=int(timeout_seconds * 1000)),
            )
        self.model = model  # the primary model
        self.models = [model, *[m for m in fallback_models if m != model]]
        self._client = sdk_client
        self._limiter = HostRateLimiter(60.0 / requests_per_minute, sleep=sleep)
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._now = now
        self._budget = budget
        self._backoff = wait_exponential_jitter(initial=2, max=60, jitter=2)
        # model -> when its daily quota resets (learnt from a 429's retryDelay).
        self._unavailable_until: dict[str, datetime] = {}

    def available_at(self, model: str) -> datetime | None:
        until = self._unavailable_until.get(model)
        return until if until is not None and until > self._now() else None

    async def generate(
        self, request: LLMRequest, *, models: Sequence[str] | None = None
    ) -> LLMResult:
        passed_over: list[str] = []  # "model: why", for the result and the final error
        for model in models or self.models:
            until = self.available_at(model)
            if until is not None:  # quota spent earlier: don't spend a request to hear it again
                passed_over.append(f"{model}: quota spent until {until:%Y-%m-%d %H:%M} UTC")
                continue
            try:
                result = await self._generate_with(model, request)
            except ModelUnavailableError as exc:
                passed_over.append(f"{model}: {exc.reason}")
                if exc.retry_after is not None:
                    reset = self._now() + timedelta(seconds=exc.retry_after)
                    self._unavailable_until[model] = reset
                    if self._budget is not None:
                        await self._budget.mark_exhausted(model)
                log.warning("llm_model_unavailable", step=request.step, model=model, why=exc.reason)
                continue
            if passed_over:
                log.warning("llm_fallback", step=request.step, model=model, passed_over=passed_over)
            return replace(result, fallback_reason="; ".join(passed_over))
        raise LLMUnavailableError(
            f"{request.step}: all Gemini models unavailable ({'; '.join(passed_over)})"
        )

    async def _generate_with(self, model: str, request: LLMRequest) -> LLMResult:
        """One model, with retries. Raises ModelUnavailableError if it stays overloaded or its
        daily quota is spent (the caller then tries the next model)."""
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=request.system,
            temperature=0,
            response_mime_type="application/json",
            response_json_schema=request.schema,
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel(request.thinking_level.upper())
            ),
        )
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_attempts),
            wait=self._wait_seconds,
            retry=retry_if_exception(_is_retryable),
            sleep=self._sleep,
            before_sleep=lambda state: _log_retry(request.step, state),
            reraise=True,
        )
        started = time.monotonic()
        try:
            async for attempt in retrying:
                with attempt:
                    await self._spend(model)  # every attempt is a request the quota counts
                    await self._limiter.wait("gemini")
                    try:
                        response = await self._client.aio.models.generate_content(
                            model=model, contents=request.prompt, config=config
                        )
                    except Exception:
                        await self._count(model, ok=False)
                        raise
                    await self._count(model, ok=True)
        except ModelUnavailableError:
            raise  # out of budget: the caller moves on to the next model
        except Exception as exc:
            if _quota_exhausted(exc):
                delay = _suggested_delay(exc) or 0.0
                reason = f"429 daily quota spent, retry in {delay / 3600:.1f} h"
                raise ModelUnavailableError(reason, retry_after=delay) from exc
            if _is_overloaded(exc):
                raise ModelUnavailableError(str(getattr(exc, "code", "connection error"))) from exc
            if _is_api_error(exc):  # a short 429 still failing after back-off, or another 4xx
                raise LLMUnavailableError(
                    f"{request.step}: Gemini call failed ({model}): {exc}"
                ) from exc
            raise

        usage = _usage(response)
        log.info(
            "llm_call",
            step=request.step,
            model=model,
            thinking_level=request.thinking_level,
            prompt_tokens=usage.prompt,
            output_tokens=usage.output,
            thinking_tokens=usage.thinking,
            total_tokens=usage.total,
            seconds=round(time.monotonic() - started, 1),
        )
        return LLMResult(text=response.text or "", usage=usage, model=model)

    async def _spend(self, model: str) -> None:
        """Refuse to send a request the daily budget doesn't allow (checked per attempt, so
        retries stop at the cap too)."""
        if self._budget is None:
            return
        if await self._budget.remaining(model) <= 0:
            limit = self._budget.limit(model)
            resets = format_ist(self._budget.resets_at())
            raise ModelUnavailableError(f"daily budget of {limit} requests used up until {resets}")

    async def _count(self, model: str, *, ok: bool) -> None:
        if self._budget is not None:
            await self._budget.record(model, ok=ok)

    def _wait_seconds(self, retry_state: RetryCallState) -> float:
        error = retry_state.outcome.exception() if retry_state.outcome else None
        suggested = _suggested_delay(error)
        if suggested is not None:
            return min(suggested, _MAX_RETRY_DELAY_SECONDS)
        return self._backoff(retry_state)


def _is_overloaded(error: BaseException | None) -> bool:
    """Server-side capacity problems (503 'high demand', other 5xx, dropped connections)."""
    if isinstance(error, httpx.TransportError):
        return True
    return _is_api_error(error) and getattr(error, "code", None) in _OVERLOADED_CODES


def _log_retry(step: str, state: RetryCallState) -> None:
    error = state.outcome.exception() if state.outcome else None
    log.warning(
        "llm_retry",
        step=step,
        attempt=state.attempt_number,
        wait_seconds=round(state.next_action.sleep, 1) if state.next_action else None,
        error=str(error)[:200],
    )


def _is_api_error(error: BaseException | None) -> bool:
    from google.genai import errors

    return isinstance(error, errors.APIError)


def _is_retryable(error: BaseException | None) -> bool:
    if isinstance(error, httpx.TransportError):  # timeouts, dropped connections
        return True
    if _quota_exhausted(error):
        return False  # retrying within minutes can only fail again
    return _is_api_error(error) and getattr(error, "code", None) in _RETRYABLE_CODES


def _quota_exhausted(error: BaseException | None) -> bool:
    """A 429 that asks for a longer wait than we retry for: a daily quota, not a per-minute one.
    (Seen live 2026-11-26: the free tier's 20 requests/day, retryDelay ~18 h.)"""
    delay = _suggested_delay(error)
    return (
        getattr(error, "code", None) == 429
        and delay is not None
        and (delay > _MAX_RETRY_DELAY_SECONDS)
    )


def _suggested_delay(error: BaseException | None) -> float | None:
    """Gemini's 429 errors carry a RetryInfo detail like {"retryDelay": "17s"}; use it."""
    details = getattr(error, "details", None)
    match = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', json.dumps(details, default=str))
    return float(match.group(1)) if match else None


def _usage(response: Any) -> TokenUsage:
    meta = getattr(response, "usage_metadata", None)

    def count(name: str) -> int:
        return int(getattr(meta, name, None) or 0)

    return TokenUsage(
        prompt=count("prompt_token_count"),
        output=count("candidates_token_count"),
        thinking=count("thoughts_token_count"),
        total=count("total_token_count"),
    )


# ---------------------------------------------------------------------- cache


class ResponseCache:
    """LLM answers on disk, keyed by everything that affects them.

    The key covers prompt version, model, step, thinking level, system prompt, prompt (which
    contains the chunk) and schema, so a re-run with the same inputs costs no quota, while any
    change (new prompt version, different chunk) misses the cache. Only answers that passed
    validation are stored, so a bad answer is never replayed.
    """

    def __init__(self, directory: Path, *, prompt_version: str, enabled: bool = True) -> None:
        self._directory = directory
        self._prompt_version = prompt_version
        self._enabled = enabled

    def key(self, model: str, request: LLMRequest) -> str:
        material = json.dumps(
            [
                self._prompt_version,
                model,
                request.step,
                request.thinking_level,
                request.system,
                request.prompt,
                request.schema,
            ],
            sort_keys=True,
        )
        return hashlib.sha256(material.encode()).hexdigest()

    def get(self, model: str, request: LLMRequest) -> str | None:
        if not self._enabled:
            return None
        path = self._directory / f"{self.key(model, request)}.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))["text"]

    def put(self, model: str, request: LLMRequest, text: str) -> None:
        if not self._enabled:
            return
        self._directory.mkdir(parents=True, exist_ok=True)
        path = self._directory / f"{self.key(model, request)}.json"
        path.write_text(json.dumps({"step": request.step, "text": text}), encoding="utf-8")


class NoKeyLLMClient:
    """Stands in when GEMINI_API_KEY is missing: every call is 'unavailable', so filings wait
    as EXTRACTED (with that reason) instead of failing, and the rest of the pipeline runs."""

    def __init__(self, model: str, fallback_models: Sequence[str] = ()) -> None:
        self.model = model
        self.models = [model, *[m for m in fallback_models if m != model]]

    async def generate(
        self, request: LLMRequest, *, models: Sequence[str] | None = None
    ) -> LLMResult:
        raise LLMUnavailableError(f"{request.step}: GEMINI_API_KEY is not set (see .env.example)")

    def available_at(self, model: str) -> datetime | None:
        return None


# ---------------------------------------------------------------------- fake (tests)


class FakeLLMClient:
    """Answers from a function of the request (or a fixed queue per step); records calls."""

    def __init__(
        self,
        answer: Callable[[LLMRequest], str] | None = None,
        *,
        queue: dict[str, list[str]] | None = None,
        model: str = "fake-model",
        fallback_models: Sequence[str] = (),
        usage: TokenUsage | None = None,
    ) -> None:
        self.model = model
        self.models = [model, *fallback_models]
        self._answer = answer
        self._queue = {step: list(answers) for step, answers in (queue or {}).items()}
        self._usage = usage or TokenUsage(prompt=100, output=50, thinking=10, total=160)
        self.requests: list[LLMRequest] = []
        self.chains: list[list[str]] = []  # the `models` each request was sent with

    async def generate(
        self, request: LLMRequest, *, models: Sequence[str] | None = None
    ) -> LLMResult:
        self.requests.append(request)
        self.chains.append(list(models or self.models))
        if self._answer is not None:
            text = self._answer(request)
        else:
            text = self._queue[request.step].pop(0)
        # Answers as the first model it was asked for (a summary planned on a fallback model).
        return LLMResult(text=text, usage=self._usage, model=(models or self.models)[0])

    def available_at(self, model: str) -> datetime | None:
        return None

    def calls(self, step: str) -> list[LLMRequest]:
        return [r for r in self.requests if r.step == step]
