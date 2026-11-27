from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from concalliq.models import (
    ACTIVE_STATUSES,
    ALLOWED_TRANSITIONS,
    Classification,
    DiscoveredFiling,
    Document,
    FilingStatus,
    InvalidTransitionError,
    SummaryMeta,
    check_transition,
    initial_status,
    isin_check_digit_ok,
)
from tests.factories import IST, make_company, make_discovered_filing


@pytest.mark.parametrize("isin", ["INE009A01021", "INE040A01034", "US0378331005"])  # last = Apple
def test_isin_check_digit_accepts_real_isins(isin: str) -> None:
    assert isin_check_digit_ok(isin)


@pytest.mark.parametrize("isin", ["INE009A01022", "INE040A01035", "US0378331006"])
def test_isin_check_digit_catches_typos(isin: str) -> None:
    assert not isin_check_digit_ok(isin)


def test_company_requires_an_exchange_code() -> None:
    with pytest.raises(ValidationError, match="at least one of"):
        make_company(nse_symbol=None, bse_scrip_code=None)


def test_every_status_has_a_transition_entry() -> None:
    assert set(ALLOWED_TRANSITIONS) == set(FilingStatus)


def test_happy_path_is_allowed() -> None:
    path = [
        FilingStatus.DISCOVERED,
        FilingStatus.DOWNLOADED,
        FilingStatus.EXTRACTED,
        FilingStatus.SUMMARIZED,
    ]
    for current, new in zip(path, path[1:], strict=False):
        check_transition(current, new)  # does not raise


@pytest.mark.parametrize(
    ("current", "new"),
    [
        (FilingStatus.DISCOVERED, FilingStatus.EXTRACTED),  # can't skip a stage
        (FilingStatus.DISCOVERED, FilingStatus.SUMMARIZED),
        (FilingStatus.EXTRACTED, FilingStatus.DOWNLOADED),  # no going backwards
        (FilingStatus.SUMMARIZED, FilingStatus.DISCOVERED),
        (FilingStatus.FAILED, FilingStatus.SUMMARIZED),  # reset must restart from DISCOVERED
        (FilingStatus.DISCOVERED, FilingStatus.DISCOVERED),
    ],
)
def test_illegal_transitions_raise(current: FilingStatus, new: FilingStatus) -> None:
    with pytest.raises(InvalidTransitionError):
        check_transition(current, new)


@pytest.mark.parametrize(
    "terminal",
    [
        FilingStatus.SKIPPED,
        FilingStatus.SUPERSEDED,
    ],
)
def test_terminal_statuses_have_no_way_out(terminal: FilingStatus) -> None:
    assert ALLOWED_TRANSITIONS[terminal] == frozenset()


def test_audio_only_can_only_be_linked_to_its_transcript() -> None:
    assert ALLOWED_TRANSITIONS[FilingStatus.AUDIO_ONLY] == frozenset({FilingStatus.SUPERSEDED})


def test_every_active_status_can_be_classified_or_failed() -> None:
    for status in ACTIVE_STATUSES:
        assert {FilingStatus.SKIPPED, FilingStatus.AUDIO_ONLY, FilingStatus.FAILED} <= (
            ALLOWED_TRANSITIONS[status]
        )


def test_timestamps_are_normalised_to_utc() -> None:
    filing = make_discovered_filing(
        company_id=1, announced_at=datetime(2026, 10, 20, 18, 30, tzinfo=IST)
    )

    assert filing.announced_at == datetime(2026, 10, 20, 13, 0, tzinfo=UTC)
    assert filing.announced_at.tzinfo is UTC


def test_discovered_filing_requires_timezone_aware_timestamp() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        make_discovered_filing(company_id=1, announced_at=datetime(2026, 10, 20, 18, 30))


def test_discovered_filing_requires_announcement_id() -> None:
    with pytest.raises(ValidationError):
        make_discovered_filing(company_id=1, exchange_announcement_id="")
    assert isinstance(make_discovered_filing(company_id=1), DiscoveredFiling)


def test_document_sha256_must_be_lowercase_hex() -> None:
    with pytest.raises(ValidationError):
        Document(filing_id=1, path="pdfs/a.pdf", sha256="NOT-A-HASH", size_bytes=10)


def test_duplicate_can_only_go_back_to_the_queue() -> None:
    """A copy is promoted (back to DISCOVERED) if its canonical filing is lost."""
    assert ALLOWED_TRANSITIONS[FilingStatus.DUPLICATE] == frozenset({FilingStatus.DISCOVERED})


def test_duplicate_reachable_from_every_active_stage() -> None:
    for status in ACTIVE_STATUSES:
        check_transition(status, FilingStatus.DUPLICATE)  # does not raise


def test_skipped_and_duplicate_are_different_statuses() -> None:
    assert FilingStatus.SKIPPED is not FilingStatus.DUPLICATE


@pytest.mark.parametrize(
    ("classification", "status"),
    [
        (Classification.TRANSCRIPT, FilingStatus.DISCOVERED),
        (Classification.AUDIO_ONLY, FilingStatus.AUDIO_ONLY),
        (Classification.NOT_RELEVANT, FilingStatus.SKIPPED),
    ],
)
def test_initial_status_per_classification(
    classification: Classification, status: FilingStatus
) -> None:
    assert initial_status(classification) is status


def test_older_summary_meta_is_read_with_the_model_that_wrote_it() -> None:
    """Before 27 Nov 2026 `model` held the configured primary, even for a fallback's summary."""
    stored = {
        "model": "gemini-3.8-flash",
        "prompt_version": "v3",
        "chunk_count": 1,
        "llm_calls": 2,
        "transcript_sha256": "0" * 64,
        "models_used": ["gemini-3.6-flash"],
        "calls": [
            {"step": "map", "model": "gemini-3.6-flash"},
            {"step": "reduce", "model": "gemini-3.6-flash"},
        ],
    }

    meta = SummaryMeta.model_validate(stored)

    assert (meta.model, meta.primary_model) == ("gemini-3.6-flash", "gemini-3.8-flash")
    assert SummaryMeta.model_validate(meta.model_dump(mode="json")) == meta  # read back as is
    by_primary = SummaryMeta.model_validate({**stored, "models_used": [], "calls": []})
    assert (by_primary.model, by_primary.primary_model) == ("gemini-3.8-flash", "gemini-3.8-flash")
