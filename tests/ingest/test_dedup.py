from datetime import datetime

from concalliq.ingest.dedup import find_metadata_duplicate, hash_match_reason, metadata_match_reason
from concalliq.models import Classification, Exchange
from tests.factories import IST, make_filing

NSE_COPY = make_filing(
    id=1, exchange=Exchange.NSE, announced_at=datetime(2026, 10, 28, 17, 38, tzinfo=IST)
)


def bse_copy(**overrides: object):  # noqa: ANN201 - test helper
    fields: dict[str, object] = {
        "id": 2,
        "exchange": Exchange.BSE,
        "exchange_announcement_id": "guid",
        "announced_at": datetime(2026, 10, 28, 17, 41, tzinfo=IST),
    }
    fields.update(overrides)
    return make_filing(**fields)


def test_same_company_transcripts_on_same_day_match() -> None:
    reason = metadata_match_reason(bse_copy(), NSE_COPY, window_days=2)
    assert reason is not None
    assert "0 day(s) apart" in reason and "NSE filing 1" in reason


def test_window_is_inclusive() -> None:
    two_days_later = bse_copy(announced_at=datetime(2026, 10, 30, 23, 59, tzinfo=IST))
    three_days_later = bse_copy(announced_at=datetime(2026, 10, 31, 0, 1, tzinfo=IST))
    assert metadata_match_reason(two_days_later, NSE_COPY, window_days=2) is not None
    assert metadata_match_reason(three_days_later, NSE_COPY, window_days=2) is None


def test_window_is_counted_on_the_ist_calendar() -> None:
    """00:30 IST on 1 Oct and 10:00 IST on 3 Oct: 2 IST days apart, but 3 UTC days apart."""
    first = make_filing(id=1, announced_at=datetime(2026, 10, 1, 0, 30, tzinfo=IST))
    second = bse_copy(announced_at=datetime(2026, 10, 3, 10, 0, tzinfo=IST))
    assert (second.announced_at.date() - first.announced_at.date()).days == 3  # UTC dates
    assert metadata_match_reason(second, first, window_days=2) is not None


def test_different_company_never_matches() -> None:
    assert metadata_match_reason(bse_copy(company_id=99), NSE_COPY, window_days=2) is None


def test_only_transcripts_match() -> None:
    audio = bse_copy(classification=Classification.AUDIO_ONLY)
    assert metadata_match_reason(audio, NSE_COPY, window_days=2) is None
    assert metadata_match_reason(bse_copy(), audio, window_days=2) is None


def test_a_filing_does_not_match_itself() -> None:
    assert metadata_match_reason(NSE_COPY, NSE_COPY, window_days=2) is None


def test_find_returns_first_matching_candidate() -> None:
    far = make_filing(id=5, announced_at=datetime(2026, 7, 20, tzinfo=IST))
    match = find_metadata_duplicate(bse_copy(), [far, NSE_COPY], window_days=2)
    assert match is not None and match[0].id == 1
    assert find_metadata_duplicate(bse_copy(), [far], window_days=2) is None


def test_hash_reason_mentions_hash_and_canonical() -> None:
    reason = hash_match_reason("ab" * 32, NSE_COPY)
    assert "sha256 abababababab" in reason and "NSE filing 1" in reason
