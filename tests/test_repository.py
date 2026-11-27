from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import IntegrityError

from concalliq.models import (
    Classification,
    Company,
    Document,
    Exchange,
    Filing,
    FilingStatus,
    InvalidTransitionError,
)
from concalliq.storage import NotFoundError, Repository
from tests.factories import (
    IST,
    make_company,
    make_discovered_filing,
    make_summary,
    make_transcript,
)

SHA_A = "a" * 64
SHA_B = "b" * 64


# ---------------------------------------------------------------------- companies


async def test_upsert_company_inserts_and_assigns_id(repo: Repository) -> None:
    saved = await repo.upsert_company(make_company())

    assert saved.id is not None
    assert await repo.get_company_by_isin("INE009A01021") == saved


async def test_upsert_company_updates_existing_isin_instead_of_duplicating(
    repo: Repository,
) -> None:
    first = await repo.upsert_company(make_company(name="Infosys"))
    second = await repo.upsert_company(make_company(name="Infosys Ltd", sector="Technology"))

    assert second.id == first.id
    [only] = await repo.list_companies()
    assert only.name == "Infosys Ltd"
    assert only.sector == "Technology"


async def test_nse_symbol_is_unique_across_companies(repo: Repository) -> None:
    await repo.upsert_company(make_company())
    clash = make_company(isin="INE467B01029", bse_scrip_code="532540")  # different ISIN, same INFY

    with pytest.raises(IntegrityError):
        await repo.upsert_company(clash)


async def test_get_unknown_company_returns_none(repo: Repository) -> None:
    assert await repo.get_company_by_isin("INE467B01029") is None


# ---------------------------------------------------------------------- filings


async def test_add_filing_starts_as_discovered(repo: Repository, company: Company) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))

    assert filing is not None
    assert filing.status is FilingStatus.DISCOVERED
    assert filing.attempts == 0
    assert filing.last_error is None
    assert filing.canonical_id is None
    assert await repo.get_filing(filing.id) == filing


async def test_timestamps_round_trip_as_same_instant_in_utc(
    repo: Repository, company: Company
) -> None:
    assert company.id is not None
    discovered = make_discovered_filing(company.id)  # announced 18:30 IST
    added = await repo.add_filing(discovered)
    assert added is not None
    reloaded = await repo.get_filing(added.id)
    assert reloaded is not None

    # Same instant and same representation (UTC) whether it came straight back or from the DB.
    for filing in (added, reloaded):
        assert filing.announced_at == datetime(2026, 10, 20, 13, 0, tzinfo=UTC)
        assert filing.announced_at.tzinfo is UTC


async def test_same_announcement_twice_is_ignored(repo: Repository, company: Company) -> None:
    assert company.id is not None
    first = await repo.add_filing(make_discovered_filing(company.id))
    again = await repo.add_filing(make_discovered_filing(company.id, subject="re-polled"))

    assert first is not None
    assert again is None
    assert await repo.count_filings() == 1


async def test_same_announcement_id_on_other_exchange_is_a_new_filing(
    repo: Repository, company: Company
) -> None:
    assert company.id is not None
    nse = await repo.add_filing(make_discovered_filing(company.id, exchange=Exchange.NSE))
    bse = await repo.add_filing(make_discovered_filing(company.id, exchange=Exchange.BSE))

    assert nse is not None and bse is not None
    assert nse.id != bse.id


async def test_filing_for_unknown_company_violates_foreign_key(repo: Repository) -> None:
    with pytest.raises(IntegrityError):
        await repo.add_filing(make_discovered_filing(company_id=999))


async def test_list_filings_filters_by_status_newest_first(
    repo: Repository, company: Company
) -> None:
    assert company.id is not None
    older = await repo.add_filing(
        make_discovered_filing(
            company.id,
            exchange_announcement_id="old",
            announced_at=datetime(2026, 10, 20, tzinfo=IST),
        )
    )
    newer = await repo.add_filing(
        make_discovered_filing(
            company.id,
            exchange_announcement_id="new",
            announced_at=datetime(2026, 10, 25, tzinfo=IST),
        )
    )
    assert older is not None and newer is not None
    await repo.transition(older.id, FilingStatus.DOWNLOADED)

    assert [f.id for f in await repo.list_filings()] == [newer.id, older.id]
    assert [f.id for f in await repo.list_filings(status=FilingStatus.DISCOVERED)] == [newer.id]
    assert [f.id for f in await repo.list_filings(company_id=company.id, limit=1)] == [newer.id]


# ---------------------------------------------------------------------- status transitions


async def test_full_happy_path(repo: Repository, company: Company) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None

    for status in (FilingStatus.DOWNLOADED, FilingStatus.EXTRACTED, FilingStatus.SUMMARIZED):
        filing = await repo.transition(filing.id, status)
        assert filing.status is status

    assert filing.updated_at >= filing.created_at


async def test_illegal_transition_raises_and_leaves_status(
    repo: Repository, company: Company
) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None

    with pytest.raises(InvalidTransitionError):
        await repo.transition(filing.id, FilingStatus.SUMMARIZED)

    reloaded = await repo.get_filing(filing.id)
    assert reloaded is not None
    assert reloaded.status is FilingStatus.DISCOVERED


async def test_transition_unknown_filing(repo: Repository) -> None:
    with pytest.raises(NotFoundError):
        await repo.transition(42, FilingStatus.DOWNLOADED)


async def test_status_reason_can_be_noted_without_changing_status_or_attempts(
    repo: Repository, company: Company
) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None
    filing = await repo.transition(filing.id, FilingStatus.DOWNLOADED)

    noted = await repo.set_status_reason(filing.id, "summary postponed, will retry: 503")

    assert (noted.status, noted.attempts) == (FilingStatus.DOWNLOADED, 0)
    assert noted.status_reason == "summary postponed, will retry: 503"


async def test_failure_keeps_status_until_max_attempts(repo: Repository, company: Company) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None
    filing = await repo.transition(filing.id, FilingStatus.DOWNLOADED)

    filing = await repo.record_failure(filing.id, "PDF is encrypted", max_attempts=3)
    assert (filing.status, filing.attempts, filing.last_error) == (
        FilingStatus.DOWNLOADED,
        1,
        "PDF is encrypted",
    )

    filing = await repo.record_failure(filing.id, "still encrypted", max_attempts=3)
    assert (filing.status, filing.attempts) == (FilingStatus.DOWNLOADED, 2)

    filing = await repo.record_failure(filing.id, "gave up", max_attempts=3)
    assert (filing.status, filing.attempts, filing.last_error) == (
        FilingStatus.FAILED,
        3,
        "gave up",
    )


async def test_success_after_failure_resets_attempts(repo: Repository, company: Company) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None
    await repo.record_failure(filing.id, "timeout", max_attempts=3)

    moved = await repo.transition(filing.id, FilingStatus.DOWNLOADED)

    assert (moved.attempts, moved.last_error) == (0, None)


async def test_failed_filing_can_be_reset_to_discovered(repo: Repository, company: Company) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None
    failed = await repo.record_failure(filing.id, "boom", max_attempts=1)
    assert failed.status is FilingStatus.FAILED

    with pytest.raises(InvalidTransitionError):
        await repo.record_failure(filing.id, "again", max_attempts=3)  # FAILED isn't retried

    reset = await repo.transition(filing.id, FilingStatus.DISCOVERED)
    assert (reset.status, reset.attempts, reset.last_error) == (FilingStatus.DISCOVERED, 0, None)


async def test_long_error_messages_are_truncated(repo: Repository, company: Company) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None

    filing = await repo.record_failure(filing.id, "x" * 50_000, max_attempts=3)

    assert filing.last_error is not None
    assert len(filing.last_error) == 2000


async def _nse_and_bse_twins(repo: Repository, company: Company) -> tuple[Filing, Filing]:
    assert company.id is not None
    nse = await repo.add_filing(make_discovered_filing(company.id, exchange=Exchange.NSE))
    bse = await repo.add_filing(
        make_discovered_filing(
            company.id,
            exchange=Exchange.BSE,
            exchange_code="500209",
            attachment_url="https://www.bseindia.com/xml-data/corpfiling/AttachLive/x.pdf",
        )
    )
    assert nse is not None and bse is not None
    return nse, bse


async def test_mark_duplicate_sets_status_pointer_and_reason(
    repo: Repository, company: Company
) -> None:
    nse, bse = await _nse_and_bse_twins(repo, company)

    duplicate = await repo.mark_duplicate(bse.id, canonical_id=nse.id, reason="identical PDF")

    assert duplicate.status is FilingStatus.DUPLICATE
    assert duplicate.canonical_id == nse.id
    assert duplicate.status_reason == "identical PDF"


async def test_canonical_filing_exposes_duplicate_as_alternate_source(
    repo: Repository, company: Company
) -> None:
    nse, bse = await _nse_and_bse_twins(repo, company)
    await repo.mark_duplicate(bse.id, canonical_id=nse.id, reason="same call")

    sources = await repo.get_sources(nse.id)

    assert [(s.exchange, s.is_canonical) for s in sources] == [
        (Exchange.NSE, True),
        (Exchange.BSE, False),
    ]
    assert sources[1].attachment_url == bse.attachment_url
    assert await repo.get_sources(bse.id) == sources  # same answer from the duplicate's side


async def test_filing_without_duplicates_has_one_source(repo: Repository, company: Company) -> None:
    nse, _ = await _nse_and_bse_twins(repo, company)
    [only] = await repo.get_sources(nse.id)
    assert only.is_canonical and only.filing_id == nse.id


async def test_transition_refuses_duplicate_without_pointer(
    repo: Repository, company: Company
) -> None:
    nse, _ = await _nse_and_bse_twins(repo, company)
    with pytest.raises(ValueError, match="mark_duplicate"):
        await repo.transition(nse.id, FilingStatus.DUPLICATE)


async def test_duplicate_pointer_rules(repo: Repository, company: Company) -> None:
    nse, bse = await _nse_and_bse_twins(repo, company)

    with pytest.raises(ValueError, match="itself"):
        await repo.mark_duplicate(nse.id, canonical_id=nse.id, reason="x")
    with pytest.raises(NotFoundError):
        await repo.mark_duplicate(nse.id, canonical_id=999, reason="x")

    await repo.mark_duplicate(bse.id, canonical_id=nse.id, reason="x")
    assert company.id is not None
    third = await repo.add_filing(
        make_discovered_filing(company.id, exchange_announcement_id="ANN-3")
    )
    assert third is not None
    # Pointing at a duplicate follows it to the canonical filing: no chains.
    marked = await repo.mark_duplicate(third.id, canonical_id=bse.id, reason="x")
    assert marked.canonical_id == nse.id


async def test_duplicate_is_terminal(repo: Repository, company: Company) -> None:
    nse, bse = await _nse_and_bse_twins(repo, company)
    await repo.mark_duplicate(bse.id, canonical_id=nse.id, reason="x")

    with pytest.raises(InvalidTransitionError):
        await repo.transition(bse.id, FilingStatus.DOWNLOADED)


@pytest.mark.parametrize(
    ("classification", "expected_status"),
    [
        (Classification.TRANSCRIPT, FilingStatus.DISCOVERED),
        (Classification.AUDIO_ONLY, FilingStatus.AUDIO_ONLY),
        (Classification.NOT_RELEVANT, FilingStatus.SKIPPED),
    ],
)
async def test_initial_status_follows_classification(
    repo: Repository,
    company: Company,
    classification: Classification,
    expected_status: FilingStatus,
) -> None:
    assert company.id is not None
    filing = await repo.add_filing(
        make_discovered_filing(
            company.id, classification=classification, classification_reason="because"
        )
    )
    assert filing is not None
    assert filing.status is expected_status
    assert filing.classification_reason == "because"


async def test_raw_payload_and_extra_fields_round_trip(repo: Repository, company: Company) -> None:
    assert company.id is not None
    discovered = make_discovered_filing(
        company.id,
        description="long text",
        subcategory="Earnings Call Transcript",
        xbrl_url="https://example.invalid/x.xml",
        raw={"seq_id": "106870398", "nested": {"a": [1, 2]}},
    )
    stored = await repo.add_filing(discovered)
    assert stored is not None
    reloaded = await repo.get_filing(stored.id)
    assert reloaded is not None
    assert (
        reloaded.model_dump(include=set(type(discovered).model_fields)) == discovered.model_dump()
    )


async def test_list_canonical_transcripts_only_counts_downloaded_transcripts(
    repo: Repository, company: Company
) -> None:
    assert company.id is not None
    pending = await repo.add_filing(
        make_discovered_filing(company.id, exchange_announcement_id="p")
    )
    done = await repo.add_filing(make_discovered_filing(company.id, exchange_announcement_id="d"))
    await repo.add_filing(
        make_discovered_filing(
            company.id,
            exchange_announcement_id="n",
            classification=Classification.NOT_RELEVANT,
        )
    )
    assert pending is not None and done is not None
    await repo.transition(done.id, FilingStatus.DOWNLOADED)

    assert [f.id for f in await repo.list_canonical_transcripts(company.id)] == [done.id]


# ---------------------------------------------------------------------- documents & transcripts


async def _filing_id(repo: Repository, company: Company, announcement_id: str = "ANN-1") -> int:
    assert company.id is not None
    filing = await repo.add_filing(
        make_discovered_filing(company.id, exchange_announcement_id=announcement_id)
    )
    assert filing is not None
    return filing.id


async def test_save_and_find_document(repo: Repository, company: Company) -> None:
    filing_id = await _filing_id(repo, company)
    doc = Document(filing_id=filing_id, path="pdfs/1.pdf", sha256=SHA_A, size_bytes=1234)

    await repo.save_document(doc)

    assert await repo.get_document(filing_id) == doc
    assert await repo.find_document_by_sha256(SHA_A) == doc
    assert await repo.find_document_by_sha256(SHA_B) is None


async def test_same_pdf_bytes_for_two_filings_is_rejected(
    repo: Repository, company: Company
) -> None:
    first = await _filing_id(repo, company, "ANN-1")
    second = await _filing_id(repo, company, "ANN-2")
    await repo.save_document(Document(filing_id=first, path="a.pdf", sha256=SHA_A, size_bytes=1))

    with pytest.raises(IntegrityError):
        await repo.save_document(
            Document(filing_id=second, path="b.pdf", sha256=SHA_A, size_bytes=1)
        )


async def test_redownload_replaces_document_and_clears_old_transcript(
    repo: Repository, company: Company
) -> None:
    filing_id = await _filing_id(repo, company)
    await repo.save_document(
        Document(filing_id=filing_id, path="a.pdf", sha256=SHA_A, size_bytes=1)
    )
    await repo.save_transcript(make_transcript(filing_id))

    await repo.save_document(
        Document(filing_id=filing_id, path="b.pdf", sha256=SHA_B, size_bytes=2)
    )

    doc = await repo.get_document(filing_id)
    assert doc is not None and doc.sha256 == SHA_B
    assert await repo.get_transcript(filing_id) is None  # stale: belonged to the old PDF


async def test_transcript_round_trip_and_replace(repo: Repository, company: Company) -> None:
    filing_id = await _filing_id(repo, company)
    await repo.save_document(
        Document(filing_id=filing_id, path="a.pdf", sha256=SHA_A, size_bytes=1)
    )
    transcript = make_transcript(filing_id)

    await repo.save_transcript(transcript, text_path="text/INFY/FY27-Q2.txt")
    assert await repo.get_transcript(filing_id) == transcript
    assert await repo.get_transcript_path(filing_id) == "text/INFY/FY27-Q2.txt"

    replaced = make_transcript(filing_id, page_count=21)
    await repo.save_transcript(replaced)
    assert await repo.get_transcript(filing_id) == replaced
    assert await repo.get_transcript_path(filing_id) is None


async def test_transcript_needs_a_document(repo: Repository, company: Company) -> None:
    filing_id = await _filing_id(repo, company)
    with pytest.raises(NotFoundError):
        await repo.save_transcript(make_transcript(filing_id))
    with pytest.raises(ValueError, match="stored filings"):
        await repo.save_transcript(make_transcript(None))


async def _extracted(
    repo: Repository,
    company: Company,
    announcement_id: str,
    *,
    sha: str,
    quarter: int = 2,
    exchange: Exchange = Exchange.NSE,
) -> Filing:
    """A filing that went all the way to EXTRACTED for the given fiscal quarter of FY27."""
    assert company.id is not None
    filing = await repo.add_filing(
        make_discovered_filing(
            company.id, exchange=exchange, exchange_announcement_id=announcement_id
        )
    )
    assert filing is not None
    await repo.transition(filing.id, FilingStatus.DOWNLOADED)
    await repo.save_document(
        Document(filing_id=filing.id, path=f"{announcement_id}.pdf", sha256=sha, size_bytes=1)
    )
    metadata = make_transcript().metadata.model_copy(update={"fiscal_quarter": quarter})
    await repo.save_transcript(make_transcript(filing.id, metadata=metadata))
    return await repo.transition(filing.id, FilingStatus.EXTRACTED)


async def test_list_quarter_canonicals(repo: Repository, company: Company) -> None:
    q2 = await _extracted(repo, company, "q2", sha=SHA_A, quarter=2)
    await _extracted(repo, company, "q3", sha=SHA_B, quarter=3)
    assert company.id is not None

    assert [f.id for f in await repo.list_quarter_canonicals(company.id, 2027, 2)] == [q2.id]
    assert await repo.list_quarter_canonicals(company.id, 2027, 4) == []


async def test_mark_superseded_makes_newer_canonical_and_repoints_copies(
    repo: Repository, company: Company
) -> None:
    old = await _extracted(repo, company, "old", sha=SHA_A)
    assert company.id is not None
    bse_copy = await repo.add_filing(
        make_discovered_filing(company.id, exchange=Exchange.BSE, exchange_announcement_id="b")
    )
    assert bse_copy is not None
    await repo.mark_duplicate(bse_copy.id, canonical_id=old.id, reason="same call")
    new = await _extracted(repo, company, "new", sha=SHA_B)

    superseded = await repo.mark_superseded(old.id, newer_id=new.id, reason="corrected upload")

    assert (superseded.status, superseded.canonical_id) == (FilingStatus.SUPERSEDED, new.id)
    assert superseded.status_reason == "corrected upload"
    reloaded_copy = await repo.get_filing(bse_copy.id)
    assert reloaded_copy is not None and reloaded_copy.canonical_id == new.id  # re-pointed
    sources = await repo.get_sources(new.id)
    assert [(s.filing_id, s.is_canonical, s.status) for s in sources] == [
        (new.id, True, FilingStatus.EXTRACTED),  # the canonical filing first,
        (old.id, False, FilingStatus.SUPERSEDED),  # then everything pointing at it, oldest first
        (bse_copy.id, False, FilingStatus.DUPLICATE),
    ]
    assert [f.id for f in await repo.list_quarter_canonicals(company.id, 2027, 2)] == [new.id]


async def test_superseded_rules(repo: Repository, company: Company) -> None:
    a = await _extracted(repo, company, "a", sha=SHA_A)
    b = await _extracted(repo, company, "b", sha=SHA_B)
    with pytest.raises(ValueError, match="itself"):
        await repo.mark_superseded(a.id, newer_id=a.id, reason="x")
    await repo.mark_superseded(a.id, newer_id=b.id, reason="x")
    assert company.id is not None
    c = await repo.add_filing(make_discovered_filing(company.id, exchange_announcement_id="c"))
    assert c is not None
    await repo.transition(c.id, FilingStatus.DOWNLOADED)
    with pytest.raises(ValueError, match="can't be canonical"):
        await repo.mark_superseded(c.id, newer_id=a.id, reason="x")  # a is no longer canonical
    with pytest.raises(ValueError, match="mark_superseded"):
        await repo.transition(c.id, FilingStatus.SUPERSEDED)


async def test_summarized_filing_can_still_be_superseded(
    repo: Repository, company: Company
) -> None:
    a = await _extracted(repo, company, "a", sha=SHA_A)
    await repo.transition(a.id, FilingStatus.SUMMARIZED)
    b = await _extracted(repo, company, "b", sha=SHA_B)
    superseded = await repo.mark_superseded(a.id, newer_id=b.id, reason="corrected upload")
    assert superseded.status is FilingStatus.SUPERSEDED


async def test_mark_failed_gives_up_immediately(repo: Repository, company: Company) -> None:
    filing_id = await _filing_id(repo, company)
    await repo.transition(filing_id, FilingStatus.DOWNLOADED)

    failed = await repo.mark_failed(filing_id, "install tesseract")

    assert (failed.status, failed.attempts, failed.last_error) == (
        FilingStatus.FAILED,
        1,
        "install tesseract",
    )


async def test_transition_can_record_a_reason(repo: Repository, company: Company) -> None:
    filing_id = await _filing_id(repo, company)
    await repo.transition(filing_id, FilingStatus.DOWNLOADED)
    skipped = await repo.transition(filing_id, FilingStatus.SKIPPED, reason="cover letter")
    assert skipped.status_reason == "cover letter"


# ---------------------------------------------------------------------- summaries


async def test_summary_round_trip_and_replace(repo: Repository, company: Company) -> None:
    filing_id = await _filing_id(repo, company)
    v1 = make_summary(filing_id)
    v2 = make_summary(filing_id, tldr=[])

    await repo.save_summary(v1, "# One")
    assert await repo.get_summary(filing_id) == v1
    assert await repo.get_summary_markdown(filing_id) == "# One"

    await repo.save_summary(v2, "# Two")  # re-summarised: replaces, never two rows
    assert await repo.get_summary(filing_id) == v2
    assert await repo.get_summary_markdown(filing_id) == "# Two"


async def test_missing_summary_is_none(repo: Repository) -> None:
    assert await repo.get_summary(1) is None
    assert await repo.get_summary_markdown(1) is None


# ---------------------------------------------------------------------- promoting copies


async def _canonical_with_copies(repo: Repository, company: Company) -> tuple[Filing, ...]:
    """BSE canonical (downloaded) with three DUPLICATE copies: NSE older, NSE newer, BSE."""
    assert company.id is not None

    async def add(exchange: Exchange, announcement_id: str, hour: int) -> Filing:
        filing = await repo.add_filing(
            make_discovered_filing(
                company.id,
                exchange=exchange,
                exchange_announcement_id=announcement_id,
                announced_at=datetime(2026, 10, 20, hour, 0, tzinfo=IST),
            )
        )
        assert filing is not None
        return filing

    canonical = await add(Exchange.BSE, "canonical", 10)
    await repo.transition(canonical.id, FilingStatus.DOWNLOADED)
    nse_old = await add(Exchange.NSE, "nse-old", 11)
    nse_new = await add(Exchange.NSE, "nse-new", 12)
    bse_copy = await add(Exchange.BSE, "bse-copy", 9)  # older, but same exchange
    for copy in (nse_old, nse_new, bse_copy):
        await repo.mark_duplicate(copy.id, canonical_id=canonical.id, reason="same call")
    return canonical, nse_old, nse_new, bse_copy


async def test_skipped_canonical_promotes_other_exchange_copy_oldest_first(
    repo: Repository, company: Company
) -> None:
    canonical, nse_old, nse_new, bse_copy = await _canonical_with_copies(repo, company)

    await repo.transition(canonical.id, FilingStatus.SKIPPED, reason="cover letter")

    promoted = await repo.get_filing(nse_old.id)
    assert promoted is not None
    assert (promoted.status, promoted.canonical_id) == (FilingStatus.DISCOVERED, None)
    assert promoted.status_reason is not None
    assert f"filing {canonical.id} (BSE) ended SKIPPED (cover letter)" in promoted.status_reason
    for other in (nse_new, bse_copy):  # the rest now duplicate the promoted copy
        reloaded = await repo.get_filing(other.id)
        assert reloaded is not None
        assert (reloaded.status, reloaded.canonical_id) == (FilingStatus.DUPLICATE, nse_old.id)


async def test_failed_canonical_promotes_a_copy(repo: Repository, company: Company) -> None:
    canonical, nse_old, *_ = await _canonical_with_copies(repo, company)

    await repo.record_failure(canonical.id, "corrupt PDF", max_attempts=1)

    promoted = await repo.get_filing(nse_old.id)
    assert promoted is not None and promoted.status is FilingStatus.DISCOVERED
    assert "ended FAILED (corrupt PDF)" in (promoted.status_reason or "")


async def test_mark_failed_also_promotes(repo: Repository, company: Company) -> None:
    canonical, nse_old, *_ = await _canonical_with_copies(repo, company)
    await repo.mark_failed(canonical.id, "install tesseract")
    promoted = await repo.get_filing(nse_old.id)
    assert promoted is not None and promoted.status is FilingStatus.DISCOVERED


async def test_failure_below_max_attempts_promotes_nothing(
    repo: Repository, company: Company
) -> None:
    canonical, nse_old, *_ = await _canonical_with_copies(repo, company)
    await repo.record_failure(canonical.id, "timeout", max_attempts=3)
    still = await repo.get_filing(nse_old.id)
    assert still is not None and still.status is FilingStatus.DUPLICATE


async def test_second_promotion_prefers_the_other_exchange_again(
    repo: Repository, company: Company
) -> None:
    """BSE canonical lost -> NSE copy promoted. If that NSE copy is lost too, the preferred
    next copy is now on BSE (the other exchange relative to the filing that was lost)."""
    canonical, nse_old, nse_new, bse_copy = await _canonical_with_copies(repo, company)
    await repo.transition(canonical.id, FilingStatus.SKIPPED, reason="cover letter")
    await repo.transition(nse_old.id, FilingStatus.SKIPPED, reason="also a cover letter")

    reloaded_bse = await repo.get_filing(bse_copy.id)
    reloaded_nse_new = await repo.get_filing(nse_new.id)
    assert reloaded_bse is not None and reloaded_nse_new is not None
    assert reloaded_bse.status is FilingStatus.DISCOVERED  # promoted
    assert reloaded_nse_new.canonical_id == bse_copy.id  # and the last copy follows it


async def test_lost_filing_without_copies_is_simply_lost(
    repo: Repository, company: Company
) -> None:
    filing_id = await _filing_id(repo, company)
    skipped = await repo.transition(filing_id, FilingStatus.SKIPPED, reason="not a transcript")
    assert skipped.status is FilingStatus.SKIPPED


async def test_summaries_not_written_by_a_model_look_at_every_model_used(
    repo: Repository, company: Company
) -> None:
    """A summary another model wrote even part of (map by the primary, reduce by a fallback)
    is a candidate for an upgrade; one the primary wrote alone is not."""
    ids = []
    for tag, used in [("a", ["primary"]), ("b", ["primary", "flash"]), ("c", ["flash"])]:
        filing_id = await _filing_id(repo, company, tag)
        summary = make_summary(filing_id)
        meta = summary.meta.model_copy(
            update={"model": used[-1], "primary_model": "primary", "models_used": used}
        )
        await repo.save_summary(summary.model_copy(update={"meta": meta}), "md")
        ids.append(filing_id)

    assert sorted(await repo.list_summaries_not_written_by("primary")) == ids[1:]
