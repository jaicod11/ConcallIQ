"""The real-time pipeline: a watcher polls NSE/BSE, a worker pool runs every new transcript
through download -> extract -> summarize, and an event bus announces what happened.

Not a stage itself: it is the orchestrator that calls the ingest, extract and summarize
stages (which still never import each other) and connects them through the database.
"""

from concalliq.pipeline.events import Event, EventBus, EventType, Subscription
from concalliq.pipeline.service import Pipeline, build_pipeline, open_pipeline
from concalliq.pipeline.watcher import PollReport, Watcher
from concalliq.pipeline.worker import Worker

__all__ = [
    "Event",
    "EventBus",
    "EventType",
    "Pipeline",
    "PollReport",
    "Subscription",
    "Watcher",
    "Worker",
    "build_pipeline",
    "open_pipeline",
]
