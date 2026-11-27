"""Markdown rendering, checked against a stored snapshot.

To update the snapshot after an intended change: UPDATE_SNAPSHOTS=1 uv run pytest tests/summarize
"""

import os
from pathlib import Path

import pytest

from concalliq.models import CallSession, KeyMetric
from concalliq.summarize.markdown import render_markdown, value_with_unit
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


def test_footer_names_the_model_and_calls_out_a_fallback() -> None:
    summary = make_summary()
    primary = summary.meta.model
    assert f"*AI-generated summary ({primary}, prompt" in render_markdown(summary)

    fell_back = summary.meta.model_copy(update={"models_used": [primary, "gemini-3.5-flash-lite"]})
    rendered = render_markdown(summary.model_copy(update={"meta": fell_back}))
    assert (
        f"({primary}, gemini-3.5-flash-lite: fallback because {primary} was unavailable, prompt"
        in rendered
    )


def test_footer_counts_answers_served_from_the_cache() -> None:
    summary = make_summary()
    cached = summary.meta.model_copy(update={"llm_calls": 0, "cached_calls": 3})
    rendered = render_markdown(summary.model_copy(update={"meta": cached}))
    assert "2 chunks, 3 LLM calls, 3 from cache)" in rendered


@pytest.mark.parametrize(
    ("value", "unit", "shown"),
    [
        ("5.2", "$ bn", "| 5.2 $ bn |"),  # Infosys: the unit only in `unit`
        ("21%", "%", "| 21% |"),  # already in the value: not repeated
        ("₹1,234 crore", "₹ crore", "| ₹1,234 crore |"),  # said, just not side by side
        ("19.32", "INR", "| 19.32 INR |"),
        ("1.74", "%", "| 1.74% |"),  # never a space before %
        ("INR8.3", "INR per share", "| INR8.3 per share |"),  # only the part not said yet
        ("Rs 90,000 crores", "Rs crore", "| Rs 90,000 crores |"),  # crores = crore, Rs = ₹
        ("₹5,000 Cr", "₹ crore", "| ₹5,000 Cr |"),
        ("$928 mn", "$ million", "| $928 mn |"),
        ("4.18 per cent", "%", "| 4.18 per cent |"),
        ("60,900", "Rs. Crores", "| 60,900 Rs. Crores |"),
        ("44 basis points", "bps", "| 44 basis points |"),  # HDFC Bank: not "... bps"
        ("1.74", "", "| 1.74 |"),
    ],
)
def test_metric_values_show_their_unit_once(value: str, unit: str, shown: str) -> None:
    metric = KeyMetric(id="km1", metric="X", value=value, unit=unit, evidence=[])
    assert shown in render_markdown(make_summary(key_metrics=[metric]))


def test_flagged_items_carry_a_marker_and_the_reason() -> None:
    summary = make_summary()
    point = summary.risks[0].model_copy(update={"flags": ["term(s) NIM not in its evidence"]})
    metric = summary.key_metrics[0].model_copy(update={"flags": ["metric name 'X' not backed"]})
    rendered = render_markdown(
        summary.model_copy(update={"risks": [point], "key_metrics": [metric]})
    )
    assert (
        "- Export slowdown could weigh on volumes. ⚠ *(check: term(s) NIM not in its evidence)*"
        in rendered
    )
    assert "| Revenue ⚠ | ₹1,234 crore |" in rendered  # marker in the table...
    assert "- **Revenue** ⚠ *(check: metric name 'X' not backed)*" in rendered  # ...reason below


@pytest.mark.parametrize(
    ("value", "unit", "shown"),
    [
        ("44 basis points", "bps", "44 basis points"),
        ("40 bps", "basis points", "40 bps"),
        ("1.74", "%", "1.74%"),
        ("10.5%", "percent", "10.5%"),
        ("5.2", "$ bn", "5.2 $ bn"),
        ("1,234", "", "1,234"),
    ],
)
def test_value_with_unit(value: str, unit: str, shown: str) -> None:
    assert value_with_unit(value, unit) == shown
