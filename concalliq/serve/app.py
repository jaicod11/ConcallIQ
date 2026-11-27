"""The FastAPI app: REST API, WebSocket feed and (once built) the frontend, in ONE process with
the pipeline.

The lifespan opens the Phase 4 pipeline (database, exchange clients, Gemini with its daily
budget), starts the watcher + workers in the background and stops them gracefully when the
server shuts down (uvicorn turns Ctrl-C / SIGTERM into that). WATCHER_ENABLED=false keeps the
workers but skips polling (tests, UI work). Tests pass their own `pipeline_factory`.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from concalliq import __version__
from concalliq.config import Settings, get_settings
from concalliq.logging import get_logger
from concalliq.pipeline import Pipeline, open_pipeline
from concalliq.serve.api import router as api_router
from concalliq.serve.errors import install_error_handlers
from concalliq.serve.feed import SummaryFeed
from concalliq.serve.jobs import BackfillJobs
from concalliq.serve.static import mount_frontend
from concalliq.serve.websocket import router as ws_router

log = get_logger(__name__)

PipelineFactory = Callable[[Settings], AbstractAsyncContextManager[Pipeline]]


def create_app(
    settings: Settings | None = None, *, pipeline_factory: PipelineFactory | None = None
) -> FastAPI:
    settings = settings or get_settings()
    factory = pipeline_factory or open_pipeline

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with factory(settings) as pipeline:
            feed = SummaryFeed(
                pipeline.bus,
                pipeline.repo,
                primary_model=settings.gemini_model,
                queue_size=settings.event_queue_size,
            )
            jobs = BackfillJobs(pipeline)
            app.state.settings = settings
            app.state.pipeline = pipeline
            app.state.repo = pipeline.repo
            app.state.feed = feed
            app.state.jobs = jobs
            await feed.start()  # subscribe before the pipeline publishes anything
            stop = asyncio.Event()
            runner = asyncio.create_task(
                pipeline.run(stop, watch=settings.watcher_enabled), name="pipeline"
            )
            runner.add_done_callback(_log_if_crashed)
            log.info("server_started", watcher_enabled=settings.watcher_enabled)
            try:
                yield
            finally:
                stop.set()  # no new polls; steps in progress finish or are checkpointed
                with contextlib.suppress(Exception):
                    await runner
                await jobs.stop()
                await feed.stop()
                log.info("server_stopped")

    app = FastAPI(
        title="ConcallIQ",
        version=__version__,
        description="Concall transcripts from NSE/BSE, summarised as they are filed.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    install_error_handlers(app)
    app.include_router(api_router, prefix="/api")
    app.include_router(ws_router)
    mount_frontend(app, settings.frontend_dist_dir)  # last: its catch-all route goes last
    return app


def _log_if_crashed(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("pipeline_crashed", error=repr(task.exception()))
