"""Markdown rendering, checked against a stored snapshot.

To update the snapshot after an intended change: UPDATE_SNAPSHOTS=1 uv run pytest tests/summarize
"""

import os
from pathlib import Path

from concalliq.models import CallSession, KeyMetric
from concalliq.summarize.markdown import render_markdown
from tests.factories import make_summary

SNAPSHOT = Path(__file__).parents[1] / "fixtures" / "summary_snapshot.md"


def test_markdown_matches_snapshot() -> None:
    rendered = render_markdown(make_summary())
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        SNAPSHOT.write_text(rendered, encoding="utf-8")
    assert rendered == SNAPSHOT.read_text(encoding="utf-8")


def test_empty_sections_are_left_out() -> None:
    rendered = render_markdown(make_summary(guidance=[], risks=[], tone=None))
    assert (
        "## Guidance" not in rendered and "## Risks" not in rendered and "## Tone" not in rendered
    )


def test_table_cells_escape_pipes() -> None:
    metric = KeyMetric(id="km1", metric="Revenue | net", value="₹1,234 crore", evidence=[])
    rendered = render_markdown(make_summary(key_metrics=[metric]))
    assert "| Revenue \\| net | ₹1,234 crore |" in rendered


def test_media_call_questions_are_labelled() -> None:
    summary = make_summary()
    qa = summary.notable_qa[0].model_copy(
        update={"session": CallSession.MEDIA_CALL, "asked_by": "Meghna Sen (CNBC-TV18)"}
    )
    rendered = render_markdown(summary.model_copy(update={"notable_qa": [qa]}))
    assert "**Q — Meghna Sen (CNBC-TV18) (media call):**" in rendered
