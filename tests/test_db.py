from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.dialects import sqlite

from concalliq.storage import create_engine, init_db
from concalliq.storage.tables import UTCDateTime


async def test_file_database_is_created_with_wal_and_foreign_keys(tmp_path: Path) -> None:
    """The real service uses a file db; check the pragmas it depends on are actually active."""
    db_file = tmp_path / "concalliq.db"
    engine = create_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    try:
        await init_db(engine)
        async with engine.connect() as conn:
            journal_mode = (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar()
            foreign_keys = (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar()
            tables = (
                await conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")
            ).scalars()
            table_names = set(tables)
    finally:
        await engine.dispose()

    assert db_file.exists()
    assert journal_mode == "wal"
    assert foreign_keys == 1
    assert {"companies", "filings", "documents", "summaries"} <= table_names


async def test_init_db_is_idempotent(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{(tmp_path / 'x.db').as_posix()}")
    try:
        await init_db(engine)
        await init_db(engine)  # second startup must not fail on existing tables
    finally:
        await engine.dispose()


def test_naive_datetime_is_refused_by_the_column_type() -> None:
    """Backstop for code that bypasses the pydantic models: naive times would be ambiguous."""
    with pytest.raises(ValueError, match="naive"):
        UTCDateTime().process_bind_param(datetime(2026, 1, 1, 12, 0), sqlite.dialect())
