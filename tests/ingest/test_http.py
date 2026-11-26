from datetime import UTC, datetime

import httpx
import pytest
import respx

from concalliq.ingest.errors import CircuitOpenError, FetchError, RetryableStatusError
from concalliq.ingest.http import (
    MAX_RETRY_AFTER_SECONDS,
    CircuitBreaker,
    HostRateLimiter,
    parse_retry_after,
)
from tests.factories import FakeClock, FakeSleep, make_http

URL = "https://api.example.invalid/data"


@respx.mock
async def test_retries_on_503_then_succeeds() -> None:
    route = respx.get(URL).mock(
        side_effect=[httpx.Response(503), httpx.Response(503), httpx.Response(200, json={"ok": 1})]
    )
    sleep = FakeSleep()
    http = make_http(max_attempts=4, sleep=sleep)

    response = await http.get(URL)

    assert response.json() == {"ok": 1}
    assert route.call_count == 3
    assert len(sleep.calls) == 2  # waited between attempts
    assert all(0 < s <= 31 for s in sleep.calls)  # exponential backoff + jitter, capped


@respx.mock
async def test_429_waits_for_retry_after() -> None:
    respx.get(URL).mock(
        side_effect=[httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)]
    )
    sleep = FakeSleep()

    response = await make_http(sleep=sleep).get(URL)

    assert response.status_code == 200
    assert sleep.calls == [7.0]


@respx.mock
async def test_huge_retry_after_is_capped() -> None:
    respx.get(URL).mock(
        side_effect=[httpx.Response(503, headers={"Retry-After": "86400"}), httpx.Response(200)]
    )
    sleep = FakeSleep()
    await make_http(sleep=sleep).get(URL)
    assert sleep.calls == [MAX_RETRY_AFTER_SECONDS]


@respx.mock
async def test_gives_up_after_max_attempts() -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(502))

    with pytest.raises(RetryableStatusError) as exc_info:
        await make_http(max_attempts=3).get(URL)

    assert route.call_count == 3
    assert exc_info.value.status_code == 502


@respx.mock
async def test_timeouts_are_retried_then_reported_as_fetch_error() -> None:
    route = respx.get(URL).mock(side_effect=httpx.ConnectTimeout("too slow"))

    with pytest.raises(FetchError, match="network error"):
        await make_http(max_attempts=2).get(URL)

    assert route.call_count == 2


@respx.mock
async def test_client_errors_are_returned_not_retried() -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(404))

    response = await make_http().get(URL)

    assert response.status_code == 404
    assert route.call_count == 1


@respx.mock
async def test_circuit_opens_after_repeated_failures_and_recovers_after_cooldown() -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(500))
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=2, cooldown=300, clock=clock)
    http = make_http(max_attempts=1, breaker=breaker)

    for _ in range(2):
        with pytest.raises(RetryableStatusError):
            await http.get(URL)
    with pytest.raises(CircuitOpenError, match="paused"):
        await http.get(URL)
    assert route.call_count == 2  # the paused request never hit the server

    clock.now += 301  # cooldown over: one trial request is let through
    route.mock(return_value=httpx.Response(200))
    assert (await http.get(URL)).status_code == 200
    assert (await http.get(URL)).status_code == 200  # circuit closed again


def test_failed_trial_after_cooldown_reopens_immediately() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=2, cooldown=60, clock=clock)
    breaker.record_failure("h")
    breaker.record_failure("h")
    clock.now += 61
    breaker.check("h")  # trial allowed

    breaker.record_failure("h")

    with pytest.raises(CircuitOpenError):
        breaker.check("h")


def test_breaker_is_per_host() -> None:
    breaker = CircuitBreaker(threshold=1, cooldown=60, clock=FakeClock())
    breaker.record_failure("www.nseindia.com")
    breaker.check("api.bseindia.com")  # other hosts unaffected
    with pytest.raises(CircuitOpenError):
        breaker.check("www.nseindia.com")


async def test_rate_limiter_spaces_requests_per_host() -> None:
    clock = FakeClock()
    sleep = FakeSleep(clock)
    limiter = HostRateLimiter(2.0, clock=clock, sleep=sleep)

    await limiter.wait("a")  # first request: no wait
    await limiter.wait("a")  # second: must wait 2 s
    await limiter.wait("b")  # other host: no wait
    clock.now += 0.5
    await limiter.wait("a")  # 1.5 s left of the 2 s gap

    assert sleep.calls == [2.0, 1.5]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("", None),
        ("12", 12.0),
        ("-3", 0.0),
        ("Thu, 26 Nov 2026 10:00:30 GMT", 30.0),
        ("not a date", None),
    ],
)
def test_parse_retry_after(header: str | None, expected: float | None) -> None:
    now = datetime(2026, 11, 26, 10, 0, 0, tzinfo=UTC)
    assert parse_retry_after(header, now=now) == expected
