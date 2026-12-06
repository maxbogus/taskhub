"""Tests for work item selection, dependencies and claims."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import Agent, WorkStatus
from taskhub.repo.claims import claim_item
from taskhub.repo.projects import create_project
from taskhub.repo.work_items import (
    add_dependency,
    apply_patch,
    create_item,
    list_items_by_ids,
    next_item,
    resolve_item,
)


async def test_get_next_item_returns_highest_priority(session: AsyncSession) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    await create_item(session, project_id=project.id, title="Low", priority=4)
    first = await create_item(session, project_id=project.id, title="First", priority=1)
    await session.commit()

    result = await next_item(session, project.id)

    assert result is not None
    assert result.id == first.id


async def test_get_next_item_skips_blocked_items(session: AsyncSession) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    blocker = await create_item(session, project_id=project.id, title="Blocker", priority=2)
    await create_item(
        session,
        project_id=project.id,
        title="Blocked",
        priority=1,
        status=WorkStatus.ready,
    )
    # Find the blocked item id through the dependency target.
    blocked = await next_item(session, project.id)
    assert blocked is not None
    # Block the highest-priority item, so the blocker must be returned instead.
    from sqlalchemy import select

    from taskhub.models import WorkItem

    blocked_item = (
        await session.execute(select(WorkItem).where(WorkItem.title == "Blocked"))
    ).scalar_one()
    await add_dependency(session, from_id=blocker.id, to_id=blocked_item.id)
    await session.commit()

    result = await next_item(session, project.id)

    assert result is not None
    assert result.id == blocker.id


async def test_get_next_item_skips_active_claims(session: AsyncSession) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(session, project_id=project.id, title="Claimed")
    agent = Agent(name="agent-1")
    session.add(agent)
    await session.flush()
    await claim_item(session, work_item_id=item.id, agent_id=agent.id)
    await session.commit()

    result = await next_item(session, project.id)

    assert result is None


async def test_apply_patch_merges_meta_and_reports_changed_fields(
    session: AsyncSession,
) -> None:
    """A patch touches only the named fields and merges ``meta`` in place."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(session, project_id=project.id, title="Task", meta={"rice": {"R": 1}})
    await session.commit()

    changed = apply_patch(item, {"priority": 1, "estimate_hours": 2.0, "meta": {"phase": "M2"}})

    assert changed == ["priority", "estimate_hours", "meta"]
    assert item.priority == 1
    assert item.estimate_hours == 2.0
    assert item.meta == {"rice": {"R": 1}, "phase": "M2"}


async def test_apply_patch_accepts_an_iso_due_date(session: AsyncSession) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(session, project_id=project.id, title="Task")
    await session.commit()

    apply_patch(item, {"due_at": "2026-12-31T18:00:00"})

    assert item.due_at == datetime(2026, 12, 31, 18, 0)


async def test_apply_patch_rejects_unknown_fields_before_mutating(
    session: AsyncSession,
) -> None:
    """A typo must be an error, not a silent no-op."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(session, project_id=project.id, title="Task")
    await session.commit()

    with pytest.raises(ValueError, match="unknown field"):
        apply_patch(item, {"priority": 1, "pririty": 2})

    assert item.priority == 3, "nothing may change when the patch is rejected"


async def test_apply_patch_rejects_non_finite_order_index(session: AsyncSession) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(session, project_id=project.id, title="Task")
    await session.commit()

    with pytest.raises(ValueError, match="finite"):
        apply_patch(item, {"order_index": float("nan")})


async def test_list_items_by_ids_keeps_the_order_and_skips_unknown(
    session: AsyncSession,
) -> None:
    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    first = await create_item(session, project_id=project.id, title="First")
    second = await create_item(session, project_id=project.id, title="Second")
    await session.commit()

    rows = await list_items_by_ids(
        session, [second.id, "00000000-0000-0000-0000-000000000000", first.id]
    )

    assert [row.id for row in rows] == [second.id, first.id]


async def test_resolve_item_reads_a_books_side_id(session: AsyncSession) -> None:
    """``PM-A2`` is what the prose says; a UUID-only lookup burned a turn per typo."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    item = await create_item(
        session,
        project_id=project.id,
        title="Plan item",
        external_ref="docs/backlog/run-001/PM-A2.md",
        meta={"external_id": "PM-A2"},
    )
    await session.commit()

    assert (await resolve_item(session, "PM-A2")) is not None
    assert (await resolve_item(session, "run-001/PM-A2.md")).id == item.id
    assert (await resolve_item(session, item.id)).id == item.id
    assert await resolve_item(session, "PM-999") is None


async def test_resolve_item_prefers_the_live_copy_of_a_duplicate(
    session: AsyncSession,
) -> None:
    """M29: a duplicate ``external_id`` resolves to the row that is still visible."""

    project = await create_project(session, slug="p", name="P", root_path="/tmp/p")
    archived = await create_item(
        session,
        project_id=project.id,
        title="Old copy",
        external_ref="docs/backlog/PM-A2.md",
        meta={"external_id": "PM-A2"},
    )
    archived.status = WorkStatus.archived
    archived.archived_at = datetime.now(UTC).replace(tzinfo=None)
    live = await create_item(
        session,
        project_id=project.id,
        title="Live copy",
        external_ref="docs/backlog/run-002/PM-A2.md",
        meta={"external_id": "PM-A2"},
    )
    await session.commit()

    resolved = await resolve_item(session, "PM-A2")

    assert resolved is not None
    assert resolved.id == live.id
