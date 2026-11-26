"""Shared fixtures. Every test gets a fresh in-memory database and its own temp data dir."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from concalliq.config import Settings
from concalliq.models import Company
from concalliq.storage import Repository, create_engine, init_db, make_sessionmaker
from tests.factories import make_company

IN_MEMORY_DB = "sqlite+aiosqlite:///:memory:"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Let `@pytest.mark.live` tests open real sockets (pytest-socket blocks all other tests)."""
    for item in items:
        if item.get_closest_marker("live"):
            item.add_marker(pytest.mark.enable_socket)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove any ConcallIQ env vars from the developer's shell so tests are hermetic."""
    for field_name in Settings.model_fields:
        monkeypatch.delenv(field_name.upper(), raising=False)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


@pytest.fixture
def settings(data_dir: Path) -> Settings:
    # _env_file=None: never read the developer's real .env during tests.
    return Settings(_env_file=None, data_dir=data_dir, database_url=IN_MEMORY_DB)


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_engine(IN_MEMORY_DB)
    await init_db(engine)
    yield engine
    await engine.dispose()


@pytest.fixture
def repo(engine: AsyncEngine) -> Repository:
    return Repository(make_sessionmaker(engine))


@pytest.fixture
async def company(repo: Repository) -> Company:
    return await repo.upsert_company(make_company())
