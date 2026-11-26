"""Errors raised by the extract stage."""


class ExtractError(Exception):
    """Base class: the PDF could not be turned into text."""


class UnreadablePdfError(ExtractError):
    """Corrupt, encrypted or empty PDF. Worth a retry only after re-downloading."""


class OcrUnavailableError(ExtractError):
    """The PDF needs OCR but Tesseract isn't installed. Retrying won't help until it is."""
