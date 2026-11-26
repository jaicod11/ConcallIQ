"""Polite HTTP layer, shared by the exchange clients, company-website downloads and others.

Every GET goes through, in order:
  1. circuit breaker: if this host failed too often recently, fail fast instead of calling it;
  2. per-host rate limit: at most one request per `min_interval` seconds to each host;
  3. the request itself (browser-like headers, timeout);
  4. retries on timeouts / connection errors / 429 / 5xx, waiting either what the server asked
     for (Retry-After) or an exponential backoff with jitter.
Other statuses (200, 403, 404, ...) are returned to the caller, which decides what they mean.

`sleep` and `clock` are injectable so tests run instantly and deterministically.
"""

import asyncio
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, Self

import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from concalliq.config import Settings
from concalliq.logging import get_logger
from concalliq.net.errors import CircuitOpenError, FetchError, RetryableStatusError

log = get_logger(__name__)

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]

# Both exchanges reject obvious bots; a normal desktop browser identity is enough.
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    # No "br": decoding Brotli would need an extra package, and gzip is always offered too.
    "Accept-Encoding": "gzip, deflate",
}

RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# Honour Retry-After, but never park the whole poll for longer than this on one request.
MAX_RETRY_AFTER_SECONDS = 120.0


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds to wait from a Retry-After header: either "120" or an HTTP date. None if absent."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:  # HTTP dates are GMT by definition
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


class HostRateLimiter:
    """At most one request per `min_interval` seconds to each host."""

    def __init__(
        self, min_interval: float, *, clock: Clock = time.monotonic, sleep: Sleep = asyncio.sleep
    ) -> None:
        self._min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._next_slot: dict[str, float] = {}
        # One lock per host: concurrent callers queue up instead of all firing at once.
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def wait(self, host: str) -> None:
        async with self._locks[host]:
            delay = self._next_slot.get(host, 0.0) - self._clock()
            if delay > 0:
                await self._sleep(delay)
            self._next_slot[host] = self._clock() + self._min_interval


class CircuitBreaker:
    """Pause a host for `cooldown` seconds after `threshold` failed requests in a row.

    After the cooldown, the next request is let through as a trial. Success closes the circuit;
    another failure re-opens it straight away (the failure count is still at the threshold).
    A "failure" is a request that still failed after all its retries.
    """

    def __init__(self, threshold: int, cooldown: float, *, clock: Clock = time.monotonic) -> None:
        self._threshold = threshold
        self._cooldown = cooldown
        self._clock = clock
        self._failures: defaultdict[str, int] = defaultdict(int)
        self._open_until: dict[str, float] = {}

    def check(self, host: str) -> None:
        """Raise CircuitOpenError if the host is currently paused."""
        open_until = self._open_until.get(host)
        if open_until is not None and self._clock() < open_until:
            remaining = open_until - self._clock()
            raise CircuitOpenError(
                f"{host} paused for another {remaining:.0f}s after "
                f"{self._failures[host]} failed requests in a row"
            )

    def record_success(self, host: str) -> None:
        self._failures.pop(host, None)
        self._open_until.pop(host, None)

    def record_failure(self, host: str) -> None:
        self._failures[host] += 1
        if self._failures[host] >= self._threshold:
            self._open_until[host] = self._clock() + self._cooldown
            log.warning(
                "circuit_opened",
                host=host,
                failures=self._failures[host],
                cooldown_seconds=self._cooldown,
            )


class PoliteHttp:
    """A rate-limited, retrying, circuit-breaking wrapper around one httpx.AsyncClient."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        limiter: HostRateLimiter,
        breaker: CircuitBreaker,
        max_attempts: int,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._client = client
        self._limiter = limiter
        self._breaker = breaker
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._backoff = wait_exponential_jitter(initial=1, max=30, jitter=1)

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """GET with rate limiting and retries. Raises FetchError if it still fails."""
        host = httpx.URL(url).host
        self._breaker.check(host)
        try:
            response = await self._get_with_retries(host, url, params, headers)
        except FetchError:
            self._breaker.record_failure(host)
            raise
        self._breaker.record_success(host)
        return response

    async def _get_with_retries(
        self,
        host: str,
        url: str,
        params: Mapping[str, Any] | None,
        headers: Mapping[str, str] | None,
    ) -> httpx.Response:
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_attempts),
            wait=self._wait_seconds,
            retry=retry_if_exception_type((RetryableStatusError, httpx.TransportError)),
            sleep=self._sleep,
            before_sleep=self._log_retry,
            reraise=True,  # after the last attempt, raise the real error, not tenacity's wrapper
        )
        try:
            async for attempt in retrying:
                with attempt:
                    await self._limiter.wait(host)
                    response = await self._client.get(url, params=params, headers=headers)
                    if response.status_code in RETRYABLE_STATUSES:
                        retry_after = parse_retry_after(response.headers.get("Retry-After"))
                        raise RetryableStatusError(url, response.status_code, retry_after)
        except httpx.TransportError as exc:  # timeouts and connection errors, after all retries
            raise FetchError(f"network error calling {url}: {exc!r}") from exc
        return response

    def _wait_seconds(self, retry_state: RetryCallState) -> float:
        """Use the server's Retry-After if it sent one, otherwise exponential backoff + jitter."""
        error = retry_state.outcome.exception() if retry_state.outcome else None
        if isinstance(error, RetryableStatusError) and error.retry_after is not None:
            return min(error.retry_after, MAX_RETRY_AFTER_SECONDS)
        return self._backoff(retry_state)

    @staticmethod
    def _log_retry(retry_state: RetryCallState) -> None:
        error = retry_state.outcome.exception() if retry_state.outcome else None
        log.warning(
            "http_retry",
            attempt=retry_state.attempt_number,
            wait_seconds=round(retry_state.next_action.sleep, 1)
            if retry_state.next_action
            else None,
            error=str(error),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()


def build_http(settings: Settings, *, requests_per_minute: int) -> PoliteHttp:
    """A PoliteHttp for one exchange, configured from settings."""
    client = httpx.AsyncClient(
        headers=BROWSER_HEADERS, timeout=settings.http_timeout_seconds, follow_redirects=True
    )
    return PoliteHttp(
        client,
        limiter=HostRateLimiter(60.0 / requests_per_minute),
        breaker=CircuitBreaker(
            settings.circuit_breaker_threshold, settings.circuit_breaker_cooldown_seconds
        ),
        max_attempts=settings.http_max_attempts,
    )
