"""Ingest stage: poll NSE/BSE announcements, classify, de-duplicate and download transcript PDFs."""

from concalliq.ingest.service import IngestReport, IngestService, open_ingest_service

__all__ = ["IngestReport", "IngestService", "open_ingest_service"]
