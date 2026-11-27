"""The REST API against a seeded database (see tests/serve/helpers.py)."""

import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from concalliq.models import SummaryUpgrade
from concalliq.serve.views import is_fallback
from tests.factories import make_summary
from tests.serve.helpers import Seed, seeded_app, settings_for
from tests.summarize.gemini_stub import LITE, PRIMARY


@pytest.fixture
def seed() -> Seed:
    return Seed()


@pytest.fixture
def client(tmp_path: Path, seed: Seed) -> Iterator[TestClient]:
    with TestClient(seeded_app(settings_for(tmp_path), seed)) as test_client:
        yield test_client


def assert_error(response, status: int, code: str) -> dict:  # noqa: ANN001
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"} and body["error"]["code"] == code
    return body["error"]


def test_health_shows_pipeline_state_and_llm_budget(client: TestClient) -> None:
    body = client.get("/api/health").json()

    assert body["status"] == "ok" and body["watcher_enabled"] is False
    assert body["started_at"] is not None
    assert [e["exchange"] for e in body["exchanges"]] == ["NSE", "BSE"]
    assert body["exchanges"][0]["last_poll_at"] is None  # watcher disabled: never polled
    assert body["filings_by_status"] == {
        "SUMMARIZED": 2,
        "DUPLICATE": 2,
        "EXTRACTED": 1,
        "SKIPPED": 2,
    }
    assert body["postponed_summaries"] == 1 and body["pending_upgrades"] == 1
    assert set(body["queue"]) == {"queued_companies", "running_companies"}
    primary, *others = body["llm_budget"]
    assert primary["model"] == PRIMARY and [b["model"] for b in others] == [LITE]
    assert (primary["limit"], primary["used"], primary["failed"]) == (20, 5, 0)
    assert (primary["remaining"], primary["plannable"]) == (15, 13)
    assert primary["resets_at_ist"].startswith(("13:30 IST on", "12:30 IST on"))


def test_companies_with_their_latest_summary(client: TestClient, seed: Seed) -> None:
    body = client.get("/api/companies").json()

    by_symbol = {c["nse_symbol"]: c for c in body}
    infy = by_symbol["INFY"]
    assert (infy["summary_count"], infy["latest_summary_id"]) == (1, seed.ids["nse"])
    assert (infy["latest_quarter"], infy["latest_tone"]) == ("Q2 FY27", "positive")
    assert infy["last_call_date"] == "2026-10-20"
    assert by_symbol["TCS"]["summary_count"] == 1


def test_a_company_without_summary_says_why(client: TestClient, seed: Seed) -> None:
    """Maruti only files a cover letter; its NSE copy is a duplicate of that letter."""
    maruti = next(c for c in client.get("/api/companies").json() if c["nse_symbol"] == "MARUTI")

    assert maruti["summary_count"] == 0 and maruti["latest_summary_id"] is None
    latest = maruti["latest_filing"]
    assert latest["id"] == seed.ids["letter"]  # the canonical filing, not its copy
    assert latest["status"] == "SKIPPED"
    assert latest["status_reason"].startswith("transcript only on company website")


def test_company_summaries_newest_first_and_404(client: TestClient, seed: Seed) -> None:
    assert seed.infy is not None
    items = client.get(f"/api/companies/{seed.infy.id}/summaries").json()

    [item] = items
    assert item["id"] == seed.ids["nse"]
    assert item["models_used"] == [LITE] and item["upgrade_pending"] is True
    assert item["verification"] == {"kept": 8, "dropped": 1, "flagged": 0}
    assert item["tldr"][0]["text"].startswith("Revenue grew")

    error = assert_error(client.get("/api/companies/999/summaries"), 404, "not_found")
    assert "999" in error["message"]
    too_small = client.get(f"/api/companies/{seed.infy.id}/summaries?limit=0")
    assert_error(too_small, 422, "validation_error")


def test_summary_json_carries_models_upgrade_verification_and_flags(
    client: TestClient, seed: Seed
) -> None:
    body = client.get(f"/api/summaries/{seed.ids['nse']}").json()

    assert body["id"] == seed.ids["nse"] and body["filing_status"] == "SUMMARIZED"
    assert seed.infy is not None and body["company_id"] == seed.infy.id
    assert body["meta"]["models_used"] == [LITE]
    assert body["upgrade_pending"] is True
    assert "429 daily quota spent" in body["upgrade"]["reason"]
    assert "IST on" in body["upgrade"]["due_at_ist"]
    assert body["meta"]["verification"]["kept"] == 8
    assert body["risks"][0]["flags"] == ["term(s) NIM not in its evidence"]  # the UI shows ⚠
    assert body["key_metrics"][0]["flags"] == []

    tcs = client.get(f"/api/summaries/{seed.ids['tcs']}").json()
    assert tcs["upgrade_pending"] is False and tcs["upgrade"] is None
    assert_error(client.get("/api/summaries/999"), 404, "not_found")


def test_summary_markdown(client: TestClient, seed: Seed) -> None:
    response = client.get(f"/api/summaries/{seed.ids['tcs']}/markdown")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert response.text.startswith("# Tata Consultancy Services Ltd")
    assert_error(client.get("/api/summaries/999/markdown"), 404, "not_found")


def test_filings_explain_duplicates_postponed_and_skipped(client: TestClient, seed: Seed) -> None:
    rows = {f["id"]: f for f in client.get("/api/filings").json()}

    assert len(rows) == 7
    duplicate = rows[seed.ids["bse"]]
    assert (duplicate["status"], duplicate["canonical_id"]) == ("DUPLICATE", seed.ids["nse"])
    assert duplicate["status_reason"] == "same call on BSE"
    assert (duplicate["exchange"], duplicate["source_url"]) == (
        "BSE",
        "https://example.invalid/bse.pdf",
    )
    postponed = rows[seed.ids["new"]]
    assert postponed["status"] == "EXTRACTED" and postponed["postponed"] is True
    assert postponed["status_reason"].startswith(
        ("postponed: daily LLM budget", "summary postponed")
    )
    assert rows[seed.ids["nse"]]["has_summary"] is True
    assert rows[seed.ids["nse"]]["document_source"] == "exchange"
    assert rows[seed.ids["skip"]]["status"] == "SKIPPED"
    assert "presentation" in rows[seed.ids["skip"]]["classification_reason"]


def test_filings_filters(client: TestClient, seed: Seed) -> None:
    duplicates = client.get("/api/filings?status=DUPLICATE").json()
    assert {f["id"] for f in duplicates} == {seed.ids["bse"], seed.ids["copy"]}
    tcs = client.get("/api/filings?company=tcs").json()  # symbol, case-insensitive
    assert {f["id"] for f in tcs} == {seed.ids["tcs"], seed.ids["skip"]}
    assert client.get("/api/filings?company=532540").json() == tcs  # BSE scrip code
    newest_first = client.get("/api/filings?company=INFY").json()
    assert newest_first[0]["id"] == seed.ids["new"]

    assert_error(client.get("/api/filings?status=NOPE"), 422, "validation_error")
    assert_error(client.get("/api/filings?company=NOPE"), 404, "not_found")


def test_backfill_is_accepted_and_runs_in_the_background(client: TestClient) -> None:
    response = client.post("/api/backfill", json={"company": "INFY", "quarters": 1})

    assert response.status_code == 202
    job = response.json()
    assert job["company"] == "INFY" and job["status"] == "running"
    for _ in range(50):  # the fake exchanges answer at once; wait for the worker queue
        status = client.get(f"/api/backfill/{job['job_id']}").json()
        if status["status"] != "running":
            break
        time.sleep(0.05)
    assert status["status"] == "done" and status["new"] == 0


def test_a_failing_backfill_job_reports_the_error_and_the_server_stays_up(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exchange_down(*args: object) -> None:
        raise RuntimeError("NSE unreachable")

    monkeypatch.setattr(client.app.state.pipeline, "backfill", exchange_down)
    job = client.post("/api/backfill", json={"company": "INFY", "days": 5}).json()
    for _ in range(50):
        status = client.get(f"/api/backfill/{job['job_id']}").json()
        if status["status"] != "running":
            break
        time.sleep(0.05)

    assert status["status"] == "failed"
    assert status["errors"] == ["RuntimeError('NSE unreachable')"]
    assert status["finished_at"] is not None
    assert client.get("/api/health").status_code == 200


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"company": "INFY", "quarters": 1, "days": 5}, 422, "validation_error"),
        ({"company": "INFY"}, 422, "validation_error"),
        ({"company": "INFY", "days": 0}, 422, "validation_error"),
        ({"company": "NOPE", "days": 5}, 404, "not_found"),
    ],
)
def test_backfill_is_validated(client: TestClient, body: dict, status: int, code: str) -> None:
    assert_error(client.post("/api/backfill", json=body), status, code)


def test_unknown_routes_and_jobs_use_the_same_error_format(client: TestClient) -> None:
    assert_error(client.get("/api/nope"), 404, "not_found")
    assert_error(client.get("/api/backfill/nope"), 404, "not_found")
    assert_error(client.delete("/api/companies"), 405, "method_not_allowed")


def test_cors_allows_the_vite_dev_server(client: TestClient) -> None:
    response = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_fallback_is_marked_on_summaries_and_companies(client: TestClient, seed: Seed) -> None:
    infy = client.get(f"/api/summaries/{seed.ids['nse']}").json()
    tcs = client.get(f"/api/summaries/{seed.ids['tcs']}").json()
    assert (infy["fallback"], infy["primary_model"]) == (True, PRIMARY)
    assert tcs["fallback"] is False
    by_symbol = {c["nse_symbol"]: c for c in client.get("/api/companies").json()}
    assert by_symbol["INFY"]["latest_fallback"] is True
    assert by_symbol["TCS"]["latest_fallback"] is False
    assert seed.infy is not None
    [item] = client.get(f"/api/companies/{seed.infy.id}/summaries").json()
    assert item["fallback"] is True


@pytest.mark.parametrize(
    ("model", "models_used", "upgrade", "fallback"),
    [
        (PRIMARY, [PRIMARY], False, False),
        (PRIMARY, [LITE], False, True),  # an automatic fallback
        (LITE, [LITE], False, True),  # made while lite was configured (GEMINI_MODEL override)
        (PRIMARY, [PRIMARY], True, True),  # an upgrade is queued
        (PRIMARY, [], False, False),  # old summaries without models_used
    ],
)
def test_is_fallback(model: str, models_used: list[str], upgrade: bool, fallback: bool) -> None:
    summary = make_summary()
    summary = summary.model_copy(
        update={
            "meta": summary.meta.model_copy(update={"model": model, "models_used": models_used})
        }
    )
    queued = SummaryUpgrade(filing_id=1, due_at=datetime.now(UTC), reason="x") if upgrade else None
    assert is_fallback(summary, queued, PRIMARY) is fallback
