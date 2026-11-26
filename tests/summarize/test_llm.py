"""The Gemini client against a stand-in for the SDK (no network), the cache, and the fake."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors, types

from concalliq.models import TokenUsage
from concalliq.summarize.llm import (
    FakeLLMClient,
    GeminiClient,
    LLMRequest,
    LLMUnavailableError,
    ResponseCache,
)
from tests.factories import FakeSleep

REQUEST = LLMRequest(
    step="map", system="rules", prompt="the chunk", schema={"type": "object"}, thinking_level="low"
)


def response(text: str = '{"ok": true}') -> SimpleNamespace:
    usage = SimpleNamespace(
        prompt_token_count=1200,
        candidates_token_count=300,
        thoughts_token_count=150,
        total_token_count=1650,
    )
    return SimpleNamespace(text=text, usage_metadata=usage)


class FakeModels:
    """Stands in for `client.aio.models`: replays outcomes and records each call."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, *, model: str, contents: str, config: Any) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def client(
    models: FakeModels, sleep: FakeSleep | None = None, max_attempts: int = 3
) -> GeminiClient:
    return GeminiClient(
        api_key="unused",
        model="gemini-3.8-flash",
        requests_per_minute=6000,
        max_attempts=max_attempts,
        timeout_seconds=30,
        sdk_client=SimpleNamespace(aio=SimpleNamespace(models=models)),
        sleep=sleep or FakeSleep(),
    )


def quota_error(delay: str | None = "17s") -> errors.ClientError:
    details = (
        [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]
        if delay
        else []
    )
    return errors.ClientError(429, {"error": {"code": 429, "message": "quota", "details": details}})


async def test_request_config_temperature_schema_and_thinking_level() -> None:
    models = FakeModels(response())

    result = await client(models).generate(REQUEST)

    [call] = models.calls
    config = call["config"]
    assert call["model"] == "gemini-3.8-flash" and call["contents"] == "the chunk"
    assert config.temperature == 0
    assert config.system_instruction == "rules"
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == {"type": "object"}
    assert config.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert result.text == '{"ok": true}'
    assert result.usage == TokenUsage(prompt=1200, output=300, thinking=150, total=1650)


async def test_reduce_uses_its_own_thinking_level() -> None:
    models = FakeModels(response())
    await client(models).generate(
        LLMRequest(step="reduce", system="", prompt="x", schema={}, thinking_level="medium")
    )
    assert models.calls[0]["config"].thinking_config.thinking_level == types.ThinkingLevel.MEDIUM


async def test_429_waits_for_the_suggested_delay_then_succeeds() -> None:
    sleep = FakeSleep()
    models = FakeModels(quota_error("17s"), response())

    result = await client(models, sleep).generate(REQUEST)

    assert result.text == '{"ok": true}'
    assert 17.0 in sleep.calls  # honoured the API's retryDelay


async def test_503_backs_off_exponentially() -> None:
    sleep = FakeSleep()
    overloaded = errors.ServerError(503, {"error": {"code": 503, "message": "overloaded"}})
    models = FakeModels(overloaded, overloaded, response())
    await client(models, sleep).generate(REQUEST)
    backoffs = [s for s in sleep.calls if s > 0.1]
    assert len(backoffs) == 2


async def test_gives_up_after_max_attempts_with_a_clear_error() -> None:
    models = FakeModels(quota_error(), quota_error(), quota_error())
    with pytest.raises(LLMUnavailableError, match="map: Gemini call failed"):
        await client(models, max_attempts=3).generate(REQUEST)
    assert len(models.calls) == 3


async def test_bad_request_is_not_retried() -> None:
    bad = errors.ClientError(400, {"error": {"code": 400, "message": "invalid schema"}})
    models = FakeModels(bad)
    with pytest.raises(LLMUnavailableError):
        await client(models).generate(REQUEST)
    assert len(models.calls) == 1


async def test_missing_usage_metadata_counts_zero() -> None:
    models = FakeModels(SimpleNamespace(text="{}", usage_metadata=None))
    result = await client(models).generate(REQUEST)
    assert result.usage == TokenUsage()


def test_cache_round_trip_and_key(tmp_path: Path) -> None:
    cache = ResponseCache(tmp_path, prompt_version="v1")
    assert cache.get("m", REQUEST) is None
    cache.put("m", REQUEST, '{"a": 1}')
    assert cache.get("m", REQUEST) == '{"a": 1}'

    other_chunk = LLMRequest(**{**REQUEST.__dict__, "prompt": "another chunk"})
    assert cache.get("m", other_chunk) is None  # chunk is part of the key
    assert cache.get("other-model", REQUEST) is None
    assert ResponseCache(tmp_path, prompt_version="v2").get("m", REQUEST) is None


def test_disabled_cache_stores_nothing(tmp_path: Path) -> None:
    cache = ResponseCache(tmp_path, prompt_version="v1", enabled=False)
    cache.put("m", REQUEST, "{}")
    assert cache.get("m", REQUEST) is None and not list(tmp_path.iterdir())


async def test_fake_client_records_requests() -> None:
    fake = FakeLLMClient(queue={"map": ["one", "two"]})
    assert (await fake.generate(REQUEST)).text == "one"
    assert (await fake.generate(REQUEST)).text == "two"
    assert len(fake.calls("map")) == 2
