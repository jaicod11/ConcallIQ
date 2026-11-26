"""Prompt helpers: the sector checklist the map step looks for."""

import pytest

from concalliq.summarize.prompts import REDUCE_SYSTEM, sector_checklist


@pytest.mark.parametrize(
    ("sector", "expected"),
    [
        ("Banking", "NIM"),
        ("IT Services", "attrition"),
        ("Pharmaceuticals", "R&D"),
        ("Telecom", "ARPU"),
        ("Automobiles", "volumes"),
        ("Engineering & Construction", "order book"),
    ],
)
def test_every_watchlist_sector_has_a_checklist(sector: str, expected: str) -> None:
    checklist = sector_checklist(sector)
    assert checklist is not None and expected in checklist


def test_unknown_sector_has_no_checklist() -> None:
    assert sector_checklist("Tea Plantations") is None
    assert sector_checklist(None) is None


def test_reduce_keeps_guidance_and_metrics_from_either_session() -> None:
    assert "never drop them for their session" in REDUCE_SYSTEM
