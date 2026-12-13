"""Tests for workflow gates."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import Note, WorkItem, WorkStatus
from taskhub.repo.projects import create_project
from taskhub.repo.work_items import create_item
from taskhub.services.gates import (
    FlowError,
    change_status,
    change_status_batch,
    check_done_gate,
    check_ready_gate,
)


async def test_ready_gate_requires_estimate_and_rice(session: AsyncSession) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(session, project_id=project.id, title="Task")
    await session.commit()

    errors = await check_ready_gate(session, item)

    assert any("estimate_hours" in error for error in errors)
    assert any("meta.rice" in error for error in errors)
    assert any("acceptance_criteria" in error for error in errors)


async def test_ready_gate_passes_with_estimate_rice_and_acceptance(
    session: AsyncSession,
) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(
        session,
        project_id=project.id,
        title="Task",
        estimate_hours=4.0,
        meta={"rice": {"score": 60}},
        acceptance_criteria="- [ ] done",
    )
    await session.commit()

    errors = await check_ready_gate(session, item)

    assert errors == []


async def test_done_gate_requires_acceptance_criteria(session: AsyncSession) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(session, project_id=project.id, title="Task")
    await session.commit()

    errors = await check_done_gate(session, item)

    assert any("acceptance_criteria" in error for error in errors)


async def _project_with_items(session: AsyncSession, count: int) -> list[str]:
    """A project with ``count`` plain backlog tasks."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    items = [
        await create_item(session, project_id=project.id, title=f"Task {number}")
        for number in range(count)
    ]
    await session.commit()
    return [item.id for item in items]


def _ready(item_id: str, hours: float = 2.0) -> dict[str, object]:
    """One batch entry that satisfies the ``ready`` gate through its patch."""

    return {
        "item_id": item_id,
        "status": "ready",
        "patch": {
            "estimate_hours": hours,
            "meta": {"rice": {"R": 1}},
            "acceptance_criteria": "- [ ] done",
        },
    }


async def test_single_change_reports_allowed_next(session: AsyncSession) -> None:
    """The ack names the next targets, so no ``get_workflow`` call is needed."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(
        session,
        project_id=project.id,
        title="Ready task",
        estimate_hours=2.0,
        meta={"rice": {"R": 1}},
        acceptance_criteria="- [ ] done",
    )
    await session.commit()

    change = await change_status(session, item.id, "ready")

    assert change.to_status == "ready"
    assert change.allowed_next == ("blocked", "in_progress")


async def test_batch_patches_gate_fields_and_writes_one_note(
    session: AsyncSession,
) -> None:
    """``ready`` needs an estimate and RICE; the patch carries both in one call."""

    ids = await _project_with_items(session, 3)

    batch = await change_status_batch(session, [_ready(item_id) for item_id in ids])
    await session.commit()

    assert (batch.ok, batch.failed) == (3, 0)
    note_ids = {record["note_id"] for record in batch.results}
    assert len(note_ids) == 1, "one summary note for the whole batch"
    notes = list(
        (await session.execute(select(Note).where(Note.work_item_id.is_(None)))).scalars().all()
    )
    assert len(notes) == 1
    assert notes[0].content.startswith("bulk status change: 3 item(s)")
    for item_id in ids:
        stored = await session.get(WorkItem, item_id)
        assert stored is not None
        assert stored.status is WorkStatus.ready


async def test_batch_keeps_going_when_one_gate_fails(session: AsyncSession) -> None:
    """One item without an estimate must not discard the other two moves."""

    ids = await _project_with_items(session, 3)

    batch = await change_status_batch(
        session,
        [
            _ready(ids[0]),
            {"item_id": ids[1], "status": "ready"},
            _ready(ids[2], hours=3.0),
        ],
    )
    await session.commit()

    assert (batch.ok, batch.failed) == (2, 1)
    failed = [record for record in batch.results if "error" in record]
    assert failed[0]["item_id"] == ids[1]
    assert "estimate_hours" in failed[0]["error"]

    stored = await session.get(WorkItem, ids[1])
    assert stored is not None
    assert stored.status is WorkStatus.backlog, "the failed item keeps its status"


async def test_batch_dry_run_reports_without_writing(session: AsyncSession) -> None:
    """A dry run answers what the gates would say and leaves the rows alone."""

    ids = await _project_with_items(session, 1)

    batch = await change_status_batch(
        session,
        [_ready(ids[0])],
        dry_run=True,
    )

    assert batch.ok == 1
    assert batch.results[0]["dry_run"] is True
    assert batch.results[0]["to_status"] == "ready"

    stored = await session.get(WorkItem, ids[0])
    assert stored is not None
    assert stored.status is WorkStatus.backlog
    assert stored.estimate_hours is None, "the patch must not stick"
    notes = list((await session.execute(select(Note))).scalars().all())
    assert notes == [], "a dry run writes no notes"


async def test_batch_dry_run_reports_the_missing_gate_fields(session: AsyncSession) -> None:
    ids = await _project_with_items(session, 1)

    batch = await change_status_batch(
        session, [{"item_id": ids[0], "status": "ready"}], dry_run=True
    )

    assert batch.failed == 1
    assert "estimate_hours" in batch.results[0]["error"]


async def test_batch_atomic_aborts_the_whole_call(session: AsyncSession) -> None:
    ids = await _project_with_items(session, 2)

    with pytest.raises(FlowError, match="estimate_hours"):
        await change_status_batch(
            session,
            [_ready(ids[0]), {"item_id": ids[1], "status": "ready"}],
            atomic=True,
        )
    await session.rollback()

    stored = await session.get(WorkItem, ids[0])
    assert stored is not None
    assert stored.status is WorkStatus.backlog


async def test_batch_rejects_an_empty_or_oversized_batch(session: AsyncSession) -> None:
    with pytest.raises(FlowError, match="no updates"):
        await change_status_batch(session, [])
    with pytest.raises(FlowError, match="too many updates"):
        await change_status_batch(session, [{"item_id": "x", "status": "ready"}] * 101)


async def test_batch_reports_an_unknown_item_per_row(session: AsyncSession) -> None:
    ids = await _project_with_items(session, 1)

    batch = await change_status_batch(
        session,
        [_ready(ids[0]), {"item_id": "missing-id", "status": "ready"}],
    )

    assert (batch.ok, batch.failed) == (1, 1)
    assert "not found" in batch.results[1]["error"]
