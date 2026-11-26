"""Errors from the shared network layer (HTTP fetching and PDF downloads)."""


class NetError(Exception):
    """Base class: fetching something over the network did not give us what we needed."""


class FetchError(NetError):
    """An HTTP request did not produce a usable response (after retries)."""


class RetryableStatusError(FetchError):
    """The server answered with a status worth retrying (429 / 5xx)."""

    def __init__(self, url: str, status_code: int, retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status_code} from {url}")
        self.status_code = status_code
        # Seconds the server asked us to wait (Retry-After header), if it said.
        self.retry_after = retry_after


class CircuitOpenError(FetchError):
    """We stopped calling this host for a while because it kept failing."""


class NotAPdfError(NetError):
    """The 'PDF' we downloaded isn't one (often an HTML error or bot-protection page)."""
