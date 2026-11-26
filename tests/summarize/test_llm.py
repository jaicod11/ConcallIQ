"""The Gemini client against a stand-in for the SDK (no network), the cache, and the fake."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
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
from tests.summarize.gemini_stub import (
    FALLBACK,
    LITE,
    PRIMARY,
    REQUEST,
    Clock,
    FakeModels,
    ModelsByName,
    gemini_client,
    overloaded,
    quota_error,
    response,
)


def client(
    models: FakeModels, sleep: FakeSleep | None = None, max_attempts: int = 3
) -> GeminiClient:
    return gemini_client(models, sleep=sleep, max_attempts=max_attempts)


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
    assert result.model == PRIMARY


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
    models = FakeModels(overloaded(), overloaded(), response())
    await client(models, sleep).generate(REQUEST)
    backoffs = [s for s in sleep.calls if s > 0.1]
    assert len(backoffs) == 2


async def test_gives_up_after_max_attempts_with_a_clear_error() -> None:
    models = FakeModels(quota_error(), quota_error(), quota_error())
    with pytest.raises(LLMUnavailableError, match="map: Gemini call failed"):
        await client(models, max_attempts=3).generate(REQUEST)
    assert len(models.calls) == 3


async def test_503_after_its_retries_falls_back_to_the_next_model() -> None:
    models = FakeModels(overloaded(), overloaded(), response())

    result = await gemini_client(models, fallbacks=[FALLBACK, LITE], max_attempts=2).generate(
        REQUEST
    )

    assert models.models_called() == [PRIMARY, PRIMARY, FALLBACK]  # retried first, then moved on
    assert result.model == FALLBACK and result.text == '{"ok": true}'


async def test_dropped_connections_also_fall_back() -> None:
    models = FakeModels(httpx.ConnectError("connection reset"), response())
    result = await gemini_client(models, fallbacks=[LITE], max_attempts=1).generate(REQUEST)
    assert models.models_called() == [PRIMARY, LITE] and result.model == LITE


async def test_429_backs_off_but_never_falls_back() -> None:
    """A rate limit is not an outage: another model would only spread the problem."""
    sleep = FakeSleep()
    models = FakeModels(quota_error("17s"), quota_error("17s"))

    with pytest.raises(LLMUnavailableError, match="429"):
        await gemini_client(models, fallbacks=[LITE], sleep=sleep, max_attempts=2).generate(REQUEST)

    assert models.models_called() == [PRIMARY, PRIMARY]  # LITE never tried
    assert 17.0 in sleep.calls  # it did back off as the API asked


async def test_daily_quota_falls_back_and_skips_the_model_until_its_reset() -> None:
    """Free tier, 20 requests/day: Gemini answers 429 with retryDelay ~18 h. Retrying can only
    fail again, so the call moves on at once, and later calls don't even ask until the reset."""
    clock = Clock()
    models = ModelsByName({PRIMARY: quota_error("65256s"), LITE: lambda config: response()})
    llm = gemini_client(models, fallbacks=[LITE], max_attempts=4, clock=clock)

    first = await llm.generate(REQUEST)

    assert models.models_called() == [PRIMARY, LITE]  # not retried 4 times
    assert first.model == LITE
    assert first.fallback_reason == f"{PRIMARY}: 429 daily quota spent, retry in 18.1 h"
    reset = clock.now + timedelta(seconds=65256)
    assert llm.available_at(PRIMARY) == reset

    second = await llm.generate(REQUEST)
    assert models.models_called() == [PRIMARY, LITE, LITE]  # primary skipped, no request
    assert second.model == LITE and "quota spent until" in second.fallback_reason

    clock.now = reset + timedelta(seconds=1)
    models.behaviour[PRIMARY] = lambda config: response()
    assert llm.available_at(PRIMARY) is None
    assert (await llm.generate(REQUEST)).model == PRIMARY  # back after the reset


async def test_without_fallback_only_the_primary_is_asked() -> None:
    """Upgrading a fallback summary must not just produce another fallback summary."""
    models = ModelsByName({PRIMARY: quota_error("3600s"), LITE: lambda config: response()})
    llm = gemini_client(models, fallbacks=[LITE])

    with pytest.raises(LLMUnavailableError, match="429 daily quota spent"):
        await llm.generate(REQUEST, models=[PRIMARY])
    assert models.models_called() == [PRIMARY]
    with pytest.raises(LLMUnavailableError, match="quota spent until"):
        await llm.generate(REQUEST, models=[PRIMARY])
    assert models.models_called() == [PRIMARY]  # known to be out: not asked again


async def test_a_rate_limited_fallback_stops_the_chain() -> None:
    models = FakeModels(overloaded(), quota_error())
    with pytest.raises(LLMUnavailableError, match="429"):
        await gemini_client(models, fallbacks=[FALLBACK, LITE], max_attempts=1).generate(REQUEST)
    assert models.models_called() == [PRIMARY, FALLBACK]


async def test_every_model_overloaded_names_them_all() -> None:
    models = FakeModels(*[overloaded() for _ in range(4)])
    with pytest.raises(
        LLMUnavailableError,
        match=rf"map: all Gemini models unavailable \({PRIMARY}: 503; {LITE}: 503\)",
    ):
        await gemini_client(models, fallbacks=[LITE], max_attempts=2).generate(REQUEST)
    assert models.models_called() == [PRIMARY, PRIMARY, LITE, LITE]


def test_the_chain_starts_with_the_primary_and_skips_repeats() -> None:
    llm = gemini_client(FakeModels(), fallbacks=[PRIMARY, LITE])
    assert llm.model == PRIMARY and llm.models == [PRIMARY, LITE]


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
    first = await fake.generate(REQUEST)
    assert (first.text, first.model) == ("one", "fake-model")
    assert (await fake.generate(REQUEST)).text == "two"
    assert len(fake.calls("map")) == 2
