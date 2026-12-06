"""SQLite engine pragmas: WAL and ``busy_timeout``.

Why. The TaskHub database is a single file touched by several processes: the MCP
server (stdio inside the IDE or the HTTP daemon) and the CLI (``taskhub
list-projects``, ``taskhub backup``). By default SQLite uses the ``delete``
journal and waits zero milliseconds for a lock, so two writers fail instantly
with ``database is locked``. WAL unblocks readers from the writer and
``busy_timeout`` turns that instant error into a wait.

These tests check the engine itself (``taskhub.db.get_engine``) rather than the
``session`` fixture from ``conftest`` — that fixture builds its own engine and
never touches the pragmas.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from taskhub import db


@pytest.fixture
async def file_engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    """Engine over a file-backed database (WAL does not apply to ``:memory:``)."""

    engine = db.get_engine(f"sqlite+aiosqlite:///{tmp_path / 'pragmas.db'}")
    try:
        yield engine
    finally:
        await db.dispose_engine()


async def test_file_backed_sqlite_uses_wal(file_engine: AsyncEngine) -> None:
    """Journal mode is WAL: readers do not block the writer."""

    async with file_engine.connect() as conn:
        mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar_one()

    assert str(mode).lower() == "wal"


async def test_busy_timeout_is_configured(file_engine: AsyncEngine) -> None:
    """A second writer waits for the lock instead of failing at once."""

    async with file_engine.connect() as conn:
        timeout = (await conn.execute(text("PRAGMA busy_timeout"))).scalar_one()

    assert int(timeout) >= 30000


async def test_synchronous_is_normal_in_wal(file_engine: AsyncEngine) -> None:
    """WAL plus ``synchronous=NORMAL``: fsync on commit, no corruption on crash."""

    async with file_engine.connect() as conn:
        level = (await conn.execute(text("PRAGMA synchronous"))).scalar_one()

    assert int(level) == 1


async def test_memory_database_skips_file_pragmas() -> None:
    """File-journal pragmas are skipped for ``:memory:``, but the engine works."""

    engine = db.get_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await db.dispose_engine()
