"""Run-scoped lifecycle for imported ITSF nodes (M17).

A run is imported as one set of nodes (`itsf:<run-id>:*`). Two runs of the same
idea produce two id sets, so switching runs needs an explicit policy: the new
run takes over, the old one is archived **as a whole** — requirements and work
alike. Archiving only the requirements would leave the stale tasks competing in
`get_next_item` with the new run's tasks.

The archive is deliberately not routed through `change_status`: that service
rejects requirements on purpose (a reference node is edited upstream) and runs
per-item gate checks, while a takeover is one administrative action. The
invariant still holds — `status=archived` **and** `archived_at` together (M29) —
and every archived node gets an audit note.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import NoteKind, WorkItem, WorkStatus
from taskhub.repo.notes import add_note


def _run_filter(run_id: str) -> ColumnElement[bool]:
    """Match ``meta.run_id`` through JSON extraction.

    SQLAlchemy renders ``.as_string()`` as `JSON_EXTRACT` on SQLite (JSON1 is
    built into the stdlib module) and as `->>` on PostgreSQL, so the same query
    works on both without a dedicated column.
    """

    return cast(ColumnElement[bool], WorkItem.meta["run_id"].as_string() == run_id)


async def run_items(session: AsyncSession, project_id: str, run_id: str) -> list[WorkItem]:
    """Every node imported from one run, archived ones included."""

    stmt = select(WorkItem).where(
        WorkItem.project_id == project_id,
        _run_filter(run_id),
    )
    return list((await session.execute(stmt)).scalars().all())


async def supersede_run(
    session: AsyncSession,
    project_id: str,
    run_id: str,
    *,
    by_run: str | None = None,
    dry_run: bool = False,
) -> list[WorkItem]:
    """Archive every node of a superseded run.

    Args:
        session: Open session; the caller commits.
        project_id: Project the run was imported into.
        run_id: ``meta.run_id`` of the superseded run (``itsf:<run-id>:*``).
        by_run: The run that replaced it, recorded in the audit note.
        dry_run: Return what would change without touching the rows.

    Returns:
        The nodes that are (or would be) archived.
    """

    pending = [
        item
        for item in await run_items(session, project_id, run_id)
        if item.archived_at is None or item.status is not WorkStatus.archived
    ]
    if dry_run or not pending:
        return pending

    now = datetime.now(UTC).replace(tzinfo=None)
    reason = f"superseded by run {by_run}" if by_run else "superseded by a newer run"
    for item in pending:
        previous = item.status
        item.status = WorkStatus.archived
        item.archived_at = now
        await add_note(
            session,
            project_id=project_id,
            work_item_id=item.id,
            kind=NoteKind.decision,
            content=f"{reason}: {item.title}",
            author="itsf-import",
            meta={
                "from": previous.value,
                "to": WorkStatus.archived.value,
                "run_id": run_id,
                "superseded_by": by_run,
            },
        )
    await session.flush()
    return pending
