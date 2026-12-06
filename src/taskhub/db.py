"""Async database engine, session factory and schema bootstrap helpers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from taskhub.config import get_settings
from taskhub.models import Base

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None

#: How long a writer waits for the write lock, ms. Without it the second writer
#: fails with ``database is locked`` immediately: SQLite does not wait by default.
SQLITE_BUSY_TIMEOUT_MS = 30_000


def sqlite_file_path(db_url: str) -> Path | None:
    """Return the filesystem path of a file-backed SQLite URL, else ``None``."""

    prefix = "sqlite+aiosqlite:///"
    if not db_url.startswith(prefix):
        return None
    rest = db_url[len(prefix) :]
    if rest in ("", ":memory:") or rest.startswith("file::memory:"):
        return None
    return Path(rest)


def ensure_db_parent(db_url: str) -> None:
    """Create the parent directory of a file-backed SQLite database."""

    path = sqlite_file_path(db_url)
    if path is not None:
        path.expanduser().parent.mkdir(parents=True, exist_ok=True)


def _install_sqlite_pragmas(engine: AsyncEngine) -> None:
    """Enable WAL, ``busy_timeout`` and ``synchronous=NORMAL`` on every connection.

    ``journal_mode=WAL`` stops readers from blocking the writer and
    ``busy_timeout`` turns the instant ``database is locked`` into a wait, which
    is what lets the MCP daemon and the CLI share one file-backed database.
    ``synchronous=NORMAL`` is the recommended companion of WAL: fsync on commit,
    no corruption on process crash.
    """

    @event.listens_for(engine.sync_engine, "connect")
    def _set_pragmas(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


def get_engine(db_url: str | None = None) -> AsyncEngine:
    """Return the process-wide async engine, creating it on first use."""

    global _engine
    if _engine is None:
        url = db_url or get_settings().db_url
        ensure_db_parent(url)
        if sqlite_file_path(url) is not None:
            # aiosqlite прокидывает timeout в sqlite3.connect — второй уровень
            # защиты поверх PRAGMA busy_timeout.
            _engine = create_async_engine(
                url,
                echo=False,
                future=True,
                connect_args={"timeout": SQLITE_BUSY_TIMEOUT_MS / 1000},
            )
            _install_sqlite_pragmas(_engine)
        else:
            _engine = create_async_engine(url, echo=False, future=True)
    return _engine


def get_sessionmaker(db_url: str | None = None) -> async_sessionmaker[AsyncSession]:
    """Return the process-wide session factory."""

    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(get_engine(db_url), expire_on_commit=False)
    return _sessionmaker


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Open a session, roll back on error and always close it."""

    async with get_sessionmaker()() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def init_db(db_url: str | None = None) -> None:
    """Create all tables (used by tests and the early CLI).

    The full-text index for notes is created as well: it is optional, so
    a backend without FTS5 simply does without it.
    """

    engine = get_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await ensure_note_index()


async def ensure_note_index() -> bool:
    """Create the note full-text index when the backend supports it.

    Returns:
        True when the index exists after the call.
    """
    from taskhub.services.fts import ensure_index

    async with session_scope() as session:
        return await ensure_index(session)


async def dispose_engine() -> None:
    """Dispose the engine and reset the global state (tests, shutdown)."""

    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None
