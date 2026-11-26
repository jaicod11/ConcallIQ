"""Errors specific to the ingest stage (network errors live in concalliq.net.errors)."""


class IngestError(Exception):
    """Base class: exchange data could not be fetched or understood."""


class UnexpectedPayloadError(IngestError):
    """The exchange answered, but not in the shape we expect (their API may have changed)."""
