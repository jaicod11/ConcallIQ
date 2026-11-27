"""Serve the built React app (frontend/dist, Phase 6) at /, with single-page-app fallback.

A path that is a file in dist (index.html, /assets/app.js, /favicon.svg) is sent as is; any
other path that isn't API or WebSocket gets index.html, so the app's own router handles deep
links like /companies/3 after a reload. /api/* and /ws/* never fall back: an unknown API path
is a JSON 404. Without a build (development, with the Vite dev server) nothing is mounted.
"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from concalliq.logging import get_logger
from concalliq.serve.errors import ApiError

log = get_logger(__name__)


def mount_frontend(app: FastAPI, dist: Path) -> bool:
    """Add the catch-all route for the frontend. Call after every API route is added."""
    root = dist.resolve()
    index = root / "index.html"
    if not index.is_file():
        log.info("frontend_not_built", dist=str(dist))
        return False

    @app.get("/{path:path}", include_in_schema=False)
    async def frontend(path: str) -> FileResponse:
        if path.split("/", 1)[0] in ("api", "ws"):
            raise ApiError.not_found(f"no route /{path}")
        file = (root / path).resolve()
        # is_relative_to: "../../etc/passwd" must not leave the dist folder.
        if path and file.is_file() and file.is_relative_to(root):
            return FileResponse(file)
        return FileResponse(index)

    log.info("frontend_mounted", dist=str(dist))
    return True
