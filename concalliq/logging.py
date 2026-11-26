"""Structured logging setup (structlog on top of the standard library `logging`).

WHY route everything through stdlib logging: third-party libraries (uvicorn, httpx, sqlalchemy)
log via stdlib. Installing one stdlib handler with structlog's ProcessorFormatter makes *their*
lines come out in the same format (console or JSON) as ours, instead of two mixed styles.

Note: this module is `concalliq.logging`; the `import logging` below is still the standard
library because Python 3 imports are absolute.
"""

import logging
import sys

import structlog

from concalliq.config import LogFormat, LogLevel

# Libraries that are chatty at INFO (httpx logs every request line). Keep them at WARNING.
_NOISY_LOGGERS = ("httpx", "httpcore", "aiosqlite", "sqlalchemy.engine")


def configure_logging(level: LogLevel = "INFO", fmt: LogFormat = "console") -> None:
    """Configure structlog + stdlib logging once at startup. Safe to call again (e.g. in tests)."""
    # Processors applied to every event, whether it came from structlog or a stdlib logger.
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,  # values from bind_contextvars(filing_id=...)
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]

    if fmt == "json":
        # format_exc_info turns exception info into a string field so it fits on one JSON line.
        renderers: list[structlog.types.Processor] = [
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ]
    else:
        renderers = [structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())]

    structlog.configure(
        processors=[*shared_processors, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,  # applied to records from plain stdlib loggers
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, *renderers],
    )
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]  # replace, so calling this twice doesn't duplicate every line
    root.setLevel(level)
    # Noisy libraries log at WARNING or above, or at our level if that is stricter (e.g. ERROR).
    noisy_level = max(logging.WARNING, logging.getLevelNamesMapping()[level])
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(noisy_level)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a structured logger: `log.info("filing_discovered", filing_id=3, exchange="NSE")`."""
    return structlog.get_logger(name)
