"""Errors raised by the ingest stage. Callers catch IngestError and record a failure."""


class IngestError(Exception):
    """Base class: something went wrong fetching or handling exchange data."""


class FetchError(IngestError):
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


class UnexpectedPayloadError(IngestError):
    """The exchange answered, but not in the shape we expect (their API may have changed)."""


class NotAPdfError(IngestError):
    """The 'PDF' we downloaded isn't one (often an HTML error or bot-protection page)."""
