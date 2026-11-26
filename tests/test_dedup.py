from datetime import date, datetime

from concalliq.dedup import (
    QuarterAction,
    decide_by_quarter,
    find_audio_recordings,
    find_metadata_duplicate,
    hash_match_reason,
    metadata_match_reason,
)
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


# ---------------------------------------------------------------- same exchange, before download


def test_same_exchange_never_matches_by_metadata() -> None:
    """A second NSE upload a day later may be a correction: download it, compare by quarter."""
    reupload = make_filing(
        id=2, exchange=Exchange.NSE, announced_at=datetime(2026, 10, 29, 10, 0, tzinfo=IST)
    )
    assert metadata_match_reason(reupload, NSE_COPY, window_days=2) is None


# ---------------------------------------------------------------------- after extraction (quarter)


def test_first_transcript_of_a_quarter_is_kept() -> None:
    assert decide_by_quarter(NSE_COPY, "Q2 FY27", []).action is QuarterAction.KEEP
    # The filing itself in the list (e.g. on a re-run) is not a competitor.
    assert decide_by_quarter(NSE_COPY, "Q2 FY27", [NSE_COPY]).action is QuarterAction.KEEP


def test_same_quarter_other_exchange_is_a_duplicate() -> None:
    decision = decide_by_quarter(bse_copy(), "Q2 FY27", [NSE_COPY])
    assert decision.action is QuarterAction.DUPLICATE
    assert decision.other is NSE_COPY
    assert "same company and quarter (Q2 FY27) as NSE filing 1" in decision.reason


def test_same_quarter_same_exchange_newer_supersedes() -> None:
    corrected = make_filing(
        id=3, exchange=Exchange.NSE, announced_at=datetime(2026, 10, 29, 10, 0, tzinfo=IST)
    )
    decision = decide_by_quarter(corrected, "Q2 FY27", [NSE_COPY])
    assert decision.action is QuarterAction.SUPERSEDES
    assert decision.other is NSE_COPY
    assert "newer NSE upload for Q2 FY27 (filing 3)" in decision.reason


def test_same_quarter_same_exchange_older_is_superseded() -> None:
    """The older copy may be extracted last (e.g. its download failed at first)."""
    newer = make_filing(
        id=3, exchange=Exchange.NSE, announced_at=datetime(2026, 10, 29, 10, 0, tzinfo=IST)
    )
    decision = decide_by_quarter(NSE_COPY, "Q2 FY27", [newer])
    assert decision.action is QuarterAction.SUPERSEDED
    assert decision.other is newer


def test_same_timestamp_later_row_wins() -> None:
    twin = make_filing(id=9, exchange=Exchange.NSE, announced_at=NSE_COPY.announced_at)
    assert decide_by_quarter(twin, "Q2 FY27", [NSE_COPY]).action is QuarterAction.SUPERSEDES


def test_audio_recording_is_linked_to_its_calls_transcript() -> None:
    transcript = make_filing(id=10, announced_at=datetime(2026, 10, 29, 18, 0, tzinfo=IST))
    recording = make_filing(
        id=9,
        classification=Classification.AUDIO_ONLY,
        announced_at=datetime(2026, 10, 27, 19, 0, tzinfo=IST),
    )
    older_call = make_filing(  # an earlier quarter's recording
        id=8,
        classification=Classification.AUDIO_ONLY,
        announced_at=datetime(2026, 7, 20, 19, 0, tzinfo=IST),
    )
    matches = find_audio_recordings(transcript, date(2026, 10, 27), [recording, older_call], 10)
    [(audio, reason)] = matches
    assert audio.id == 9
    assert "audio recording of the call" in reason and "filing 10" in reason


def test_audio_before_the_call_date_is_not_its_recording() -> None:
    transcript = make_filing(id=10, announced_at=datetime(2026, 10, 29, 18, 0, tzinfo=IST))
    earlier = make_filing(
        id=9,
        classification=Classification.AUDIO_ONLY,
        announced_at=datetime(2026, 10, 25, 19, 0, tzinfo=IST),  # before the 27 Oct call
    )
    assert find_audio_recordings(transcript, date(2026, 10, 27), [earlier], 10) == []
    assert len(find_audio_recordings(transcript, None, [earlier], 10)) == 1  # date unknown
