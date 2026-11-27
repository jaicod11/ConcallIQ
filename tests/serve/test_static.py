"""The built frontend at /, with SPA fallback; /api and /ws never fall back."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.serve.helpers import Seed, seeded_app, settings_for


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    folder = tmp_path / "dist"
    (folder / "assets").mkdir(parents=True)
    (folder / "index.html").write_text("<!doctype html><div id=root></div>")
    (folder / "assets" / "app.js").write_text("console.log('concalliq')")
    (tmp_path / "secret.txt").write_text("outside dist")
    return folder


@pytest.fixture
def client(tmp_path: Path, dist: Path) -> Iterator[TestClient]:
    app = seeded_app(settings_for(tmp_path, frontend_dist_dir=dist), Seed())
    with TestClient(app) as test_client:
        yield test_client


def test_index_and_assets_are_served(client: TestClient) -> None:
    assert "id=root" in client.get("/").text
    asset = client.get("/assets/app.js")
    assert asset.status_code == 200 and "concalliq" in asset.text


def test_app_routes_fall_back_to_index_html(client: TestClient) -> None:
    deep_link = client.get("/companies/3")
    assert deep_link.status_code == 200 and "id=root" in deep_link.text


def test_api_paths_never_fall_back(client: TestClient) -> None:
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"
    assert client.get("/api/health").status_code == 200  # the real API still wins


def test_files_outside_dist_are_not_reachable(client: TestClient) -> None:
    response = client.get("/..%2Fsecret.txt")
    assert "outside dist" not in response.text


def test_without_a_build_nothing_is_mounted(tmp_path: Path) -> None:
    app = seeded_app(settings_for(tmp_path), Seed())  # frontend_dist_dir has no index.html
    with TestClient(app) as client:
        assert client.get("/").status_code == 404
