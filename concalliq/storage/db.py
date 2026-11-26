"""Async engine / session setup for SQLite (via aiosqlite)."""

from sqlalchemy import event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry, StaticPool

from concalliq.storage.tables import Base


def create_engine(database_url: str) -> AsyncEngine:
    """Create the async engine, with the SQLite settings this app relies on."""
    if ":memory:" in database_url:
        # WHY StaticPool: every new connection to ":memory:" is a brand-new empty database.
        # One shared connection means all sessions (and tests) see the same in-memory db.
        engine = create_async_engine(database_url, poolclass=StaticPool)
    else:
        engine = create_async_engine(database_url)

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_conn: DBAPIConnection, _record: ConnectionPoolEntry) -> None:
        cursor = dbapi_conn.cursor()
        # SQLite ignores FOREIGN KEY constraints unless this is switched on, per connection.
        cursor.execute("PRAGMA foreign_keys=ON")
        # WAL lets the API read while the pipeline writes, instead of "database is locked" errors.
        # (In-memory databases ignore it, which is fine.)
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    return engine


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: after commit, objects keep their loaded values instead of
    # trying to lazy-reload them (which fails outside an async context).
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_db(engine: AsyncEngine) -> None:
    """Create any missing tables.

    WHY no migration tool (Alembic): single SQLite file, no production data to preserve yet.
    If the schema changes during development, delete data/concalliq.db and restart.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
