"""Shared network layer: polite HTTP (rate limit, retries, circuit breaker) and PDF downloads.

Not a pipeline stage: ingest, extract and summarize may all use it.
"""
