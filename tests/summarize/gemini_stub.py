"""A stand-in for the google-genai SDK client, so the real GeminiClient runs without the network.

`FakeModels` replays a fixed list of outcomes (for retry tests); `ModelsByName` decides per
model name (for fallback-chain tests). Both record every call.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from google.genai import errors

from concalliq.summarize.budget import CallBudget
from concalliq.summarize.llm import GeminiClient, LLMRequest
from tests.factories import FakeSleep

REQUEST = LLMRequest(
    step="map", system="rules", prompt="the chunk", schema={"type": "object"}, thinking_level="low"
)

PRIMARY = "gemini-3.8-flash"
FALLBACK = "gemini-3.7-flash"
FLASH = "gemini-3.6-flash"  # a full Flash model between the primary and lite
LITE = "gemini-3.5-flash-lite"


def response(text: str = '{"ok": true}') -> SimpleNamespace:
    usage = SimpleNamespace(
        prompt_token_count=1200,
        candidates_token_count=300,
        thoughts_token_count=150,
        total_token_count=1650,
    )
    return SimpleNamespace(text=text, usage_metadata=usage)


def overloaded() -> errors.ServerError:
    """What Gemini returned live on 2026-11-26 when a model was out of capacity."""
    message = "This model is currently experiencing high demand. Please try again later."
    return errors.ServerError(
        503, {"error": {"code": 503, "message": message, "status": "UNAVAILABLE"}}
    )


def quota_error(delay: str | None = "17s") -> errors.ClientError:
    details = (
        [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]
        if delay
        else []
    )
    return errors.ClientError(429, {"error": {"code": 429, "message": "quota", "details": details}})


class FakeModels:
    """Stands in for `client.aio.models`: replays outcomes in order and records each call."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, *, model: str, contents: str, config: Any) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def models_called(self) -> list[str]:
        return [call["model"] for call in self.calls]


class ModelsByName(FakeModels):
    """Per model: an exception to raise on every call, or `answer(config) -> response`."""

    def __init__(self, behaviour: dict[str, Exception | Callable[[Any], Any]]) -> None:
        super().__init__()
        self.behaviour = behaviour

    async def generate_content(self, *, model: str, contents: str, config: Any) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.behaviour[model]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome(config)


class Clock:
    """A settable 'now' for GeminiClient (quota reset times)."""

    def __init__(self, now: datetime = datetime(2026, 11, 26, 13, 30, tzinfo=UTC)) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def gemini_client(
    models: FakeModels,
    *,
    fallbacks: list[str] | None = None,
    sleep: FakeSleep | None = None,
    max_attempts: int = 3,
    clock: Clock | None = None,
    budget: CallBudget | None = None,
) -> GeminiClient:
    return GeminiClient(
        api_key="unused",
        model=PRIMARY,
        requests_per_minute=6000,
        max_attempts=max_attempts,
        timeout_seconds=30,
        fallback_models=fallbacks or [],
        sdk_client=SimpleNamespace(aio=SimpleNamespace(models=models)),
        sleep=sleep or FakeSleep(),
        now=clock or Clock(),
        budget=budget,
    )
