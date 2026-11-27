"""Serve stage: the REST API, the WebSocket feed of new summaries and (once built) the
frontend, served by FastAPI in the same process as the pipeline (`python -m concalliq run`).

Like every stage it uses the shared models and the Repository; it talks to the running
pipeline (the orchestrator) for live state: its event bus, health and the LLM budget.
"""

from concalliq.serve.app import create_app

__all__ = ["create_app"]
