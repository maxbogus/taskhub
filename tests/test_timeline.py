"""Tests for the computed plan-vs-actual Gantt timeline."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import DependencyType, WorkItemType, WorkStatus
from taskhub.repo.projects import create_project
from taskhub.repo.work_items import add_dependency, create_item
from taskhub.services.timeline import build_timeline


async def test_closed_item_uses_real_dates(session: AsyncSession) -> None:
    """Finished work is drawn from its real timestamps, never from the plan."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    done = await create_item(
        session, project_id=project.id, title="Done", status=WorkStatus.done, estimate_hours=4.0
    )
    done.started_at = datetime(2026, 1, 1, 9)
    done.done_at = datetime(2026, 1, 3, 17)
    await session.flush()

    timeline = await build_timeline(session, project, now=datetime(2026, 2, 1))

    row = next(item for item in timeline["items"] if item["id"] == done.id)
    assert row["start"] == "2026-01-01"
    assert row["end"] == "2026-01-03"
    assert row["planned"] is False


async def test_blocked_item_starts_after_its_blocker(session: AsyncSession) -> None:
    """A ``blocked_by`` edge keeps the plan honest: the blocked bar comes later."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    blocker = await create_item(
        session, project_id=project.id, title="Blocker", estimate_hours=16.0
    )
    blocked = await create_item(session, project_id=project.id, title="Blocked", estimate_hours=8.0)
    await add_dependency(
        session, from_id=blocker.id, to_id=blocked.id, type=DependencyType.blocked_by
    )

    timeline = await build_timeline(session, project, now=datetime(2026, 3, 1))

    rows = {item["id"]: item for item in timeline["items"]}
    assert rows[blocked.id]["start"] >= rows[blocker.id]["end"]
    assert rows[blocker.id]["planned"] is True
    assert {"from": blocker.id, "to": blocked.id, "type": "blocked_by"} in timeline["edges"]


async def test_independent_open_items_are_laid_out_in_sequence(session: AsyncSession) -> None:
    """One virtual worker: unblocked work does not overlap, it queues up."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    first = await create_item(
        session, project_id=project.id, title="First", estimate_hours=8.0, priority=1
    )
    second = await create_item(
        session, project_id=project.id, title="Second", estimate_hours=8.0, priority=2
    )

    timeline = await build_timeline(session, project, now=datetime(2026, 4, 1))

    rows = {item["id"]: item for item in timeline["items"]}
    assert rows[first.id]["start"] == "2026-04-01"
    assert rows[second.id]["start"] >= rows[first.id]["end"]


async def test_requirements_are_not_scheduled(session: AsyncSession) -> None:
    """Reference nodes live outside the timeline, like everywhere else."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    await create_item(session, project_id=project.id, title="Task")
    await create_item(
        session,
        project_id=project.id,
        title="FR-1",
        type=WorkItemType.requirement,
    )

    timeline = await build_timeline(session, project, now=datetime(2026, 5, 1))

    titles = [item["title"] for item in timeline["items"]]
    assert titles == ["Task"]
