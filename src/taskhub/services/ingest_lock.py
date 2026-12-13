"""Singleton guard for Cline ingestion shared by the web and MCP servers.

Both servers may start on one machine and share a single SQLite file. The
ingest is idempotent, but two scans writing sessions/metrics at once are
pointless work and a claim-lease hazard. A cross-process file lock makes the
ingest a singleton: the first caller runs it, everyone else reports
``skipped``.

The lock lives in ``TASKHUB_HOME`` next to the database, so both servers agree
on the same file. ``fcntl.flock`` is POSIX; the daemon targets Linux anyway.
"""

from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from taskhub.config import get_settings
from taskhub.db import session_scope
from taskhub.services.metric_ingest import ingest_cline_tasks

#: Lock file name placed next to the database in ``TASKHUB_HOME``.
LOCK_FILENAME = "ingest.lock"


class IngestBusyError(RuntimeError):
    """Another process already holds the ingest lock."""


def lock_path() -> Path:
    """Path of the cross-process ingest lock (``TASKHUB_HOME/ingest.lock``)."""

    return get_settings().home / LOCK_FILENAME


@contextmanager
def ingest_lock(path: Path | None = None) -> Iterator[None]:
    """Hold the ingest lock; raise :class:`IngestBusyError` when another run has it.

    A fresh ``open()`` per acquisition means two threads in one process conflict
    as well, so the guard covers both same-process and cross-process callers.

    Args:
        path: Lock file to use; defaults to :func:`lock_path`.

    Raises:
        IngestBusyError: The lock is already held by someone else.
    """

    target = path or lock_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = target.open("w")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise IngestBusyError("another ingest is running") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


async def run_ingest_once(
    *,
    project_slug: str | None = None,
    tasks_root: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run one Cline ingest under the singleton lock.

    Args:
        project_slug: Restrict the ingest to one project.
        tasks_root: Override the Cline task-folder root.
        limit: Stop after this many tasks.
        dry_run: Report what would happen without writing rows.

    Returns:
        The ingest report with ``status="ok"``, or ``{"status": "skipped",
        "reason": ...}`` when another ingest already holds the lock. A dry run
        takes the lock too: it reads the same folders and must not race a real
        run.
    """

    try:
        with ingest_lock():
            async with session_scope() as session:
                report = await ingest_cline_tasks(
                    session,
                    project_slug=project_slug,
                    tasks_root=Path(tasks_root).expanduser() if tasks_root else None,
                    limit=limit,
                    dry_run=dry_run,
                )
    except IngestBusyError:
        return {"status": "skipped", "reason": "another ingest is running"}
    payload = report.to_dict()
    payload["status"] = "ok"
    payload["dry_run"] = dry_run
    return payload
