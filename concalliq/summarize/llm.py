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
from dataclasses import dataclass, field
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
from concalliq.models import TokenUsage
from concalliq.net.http import HostRateLimiter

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


class LLMClient(Protocol):
    model: str

    async def generate(self, request: LLMRequest) -> LLMResult: ...


# ---------------------------------------------------------------------- Gemini


class GeminiClient:
    """Gemini through the official google-genai SDK.

    temperature 0 and a JSON response schema (structured output); a client-side rate limiter for
    free-tier RPM limits; retries with exponential backoff on 429/5xx (honouring the delay the
    API suggests); token usage logged for every call.

    Fallback chain: if a model is still overloaded (503 / 5xx / connection errors) after its
    retries, the same call is tried with the next model in `fallback_models`. A 429 (rate limit /
    quota) never falls back: another model would only spread the problem, so it just backs off
    and then reports the API as unavailable. Each result says which model answered.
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
        self._backoff = wait_exponential_jitter(initial=2, max=60, jitter=2)

    async def generate(self, request: LLMRequest) -> LLMResult:
        overloaded: list[str] = []
        for model in self.models:
            try:
                return await self._generate_with(model, request)
            except LLMOverloadedError as exc:
                overloaded.append(f"{model}: {exc.code}")
                if model != self.models[-1]:
                    log.warning(
                        "llm_fallback", step=request.step, overloaded=model, error=str(exc)[:160]
                    )
        raise LLMUnavailableError(
            f"{request.step}: all Gemini models unavailable ({', '.join(overloaded)})"
        )

    async def _generate_with(self, model: str, request: LLMRequest) -> LLMResult:
        """One model, with retries. Raises LLMOverloadedError if it stays overloaded."""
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
                    await self._limiter.wait("gemini")
                    response = await self._client.aio.models.generate_content(
                        model=model, contents=request.prompt, config=config
                    )
        except Exception as exc:
            if _is_overloaded(exc):
                raise LLMOverloadedError(getattr(exc, "code", "connection"), str(exc)) from exc
            if _is_api_error(exc):  # 429 after back-off, or another 4xx
                raise LLMUnavailableError(
                    f"{request.step}: Gemini call failed ({model}): {_explain(exc)}"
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

    def _wait_seconds(self, retry_state: RetryCallState) -> float:
        error = retry_state.outcome.exception() if retry_state.outcome else None
        suggested = _suggested_delay(error)
        if suggested is not None:
            return min(suggested, _MAX_RETRY_DELAY_SECONDS)
        return self._backoff(retry_state)


class LLMOverloadedError(LLMError):
    """One model stayed overloaded after its retries (internal: triggers the fallback)."""

    def __init__(self, code: object, message: str) -> None:
        super().__init__(message)
        self.code = code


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


def _explain(error: BaseException) -> str:
    if _quota_exhausted(error):
        hours = (_suggested_delay(error) or 0) / 3600
        return f"quota exhausted, Gemini asks to wait {hours:.1f} h: {error}"
    return str(error)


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


# ---------------------------------------------------------------------- fake (tests)


class FakeLLMClient:
    """Answers from a function of the request (or a fixed queue per step); records calls."""

    def __init__(
        self,
        answer: Callable[[LLMRequest], str] | None = None,
        *,
        queue: dict[str, list[str]] | None = None,
        model: str = "fake-model",
        usage: TokenUsage | None = None,
    ) -> None:
        self.model = model
        self._answer = answer
        self._queue = {step: list(answers) for step, answers in (queue or {}).items()}
        self._usage = usage or TokenUsage(prompt=100, output=50, thinking=10, total=160)
        self.requests: list[LLMRequest] = []

    async def generate(self, request: LLMRequest) -> LLMResult:
        self.requests.append(request)
        if self._answer is not None:
            text = self._answer(request)
        else:
            text = self._queue[request.step].pop(0)
        return LLMResult(text=text, usage=self._usage, model=self.model)

    def calls(self, step: str) -> list[LLMRequest]:
        return [r for r in self.requests if r.step == step]
