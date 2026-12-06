"""Contract tests for the task-graph MCP tools.

Two gaps made the queue unable to follow a plan: ``update_task`` could not move
a task inside its priority band (every imported item keeps the default
``order_index=1000``, so ``created_at`` decides), and there was no MCP way to add
a manual dependency edge. ``link_tasks`` is the manual counterpart of the
frontmatter ``depends_on``: the importer only reconciles the edges it created
itself, so an edge added here survives a re-import.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select

from taskhub.db import dispose_engine, init_db, session_scope
from taskhub.mcp import server, tools
from taskhub.models import Dependency, WorkItem, WorkStatus
from taskhub.repo.projects import create_project, get_project_by_slug
from taskhub.repo.work_items import create_item
from tests.mcp_helpers import tool_data


@pytest_asyncio.fixture
async def project(tmp_path: Path, monkeypatch) -> AsyncIterator[str]:
    """A throwaway database with one registered project."""

    db_file = tmp_path / "mcp-graph.db"
    monkeypatch.setenv("TASKHUB_DB_URL", f"sqlite+aiosqlite:///{db_file}")
    await dispose_engine()
    await init_db()
    async with session_scope() as session:
        await create_project(
            session,
            slug="graph",
            name="Graph",
            root_path=str(tmp_path / "graph"),
        )
        await session.commit()
    yield "graph"
    await dispose_engine()


async def _call(tool: str, arguments: dict[str, Any]) -> Any:
    result = await server.mcp.call_tool(tool, arguments)
    return tool_data(result)


async def _task(title: str, *, priority: int = 0, order_index: float = 1000.0) -> str:
    async with session_scope() as session:
        project = await get_project_by_slug(session, "graph")
        assert project is not None
        item = await create_item(
            session,
            project_id=project.id,
            title=title,
            priority=priority,
            order_index=order_index,
        )
        await session.commit()
        return item.id


async def _next_id() -> str | None:
    payload = await _call("get_next_item", {"project_slug": "graph"})
    item = payload["item"]
    return None if item is None else item["id"]


async def test_update_task_moves_item_inside_its_priority_band(project: str) -> None:
    """``order_index`` decides the tie, not the creation order."""

    older = await _task("Older")
    newer = await _task("Newer")
    assert await _next_id() == older

    payload = await _call("update_task", {"item_id": newer, "order_index": 10.0})

    assert payload["changed"] == ["order_index"]
    assert await _next_id() == newer
    async with session_scope() as session:
        stored = await session.get(WorkItem, newer)
        assert stored is not None
        assert stored.order_index == 10.0


async def test_order_index_does_not_override_priority(project: str) -> None:
    """A lower ``order_index`` inside P2 must not jump over P0."""

    await _task("Lower priority", priority=2, order_index=1.0)
    high = await _task("Higher priority", priority=0, order_index=900.0)

    assert await _next_id() == high


async def test_update_task_rejects_non_finite_order_index(project: str) -> None:
    """NaN/inf would make the sort order undefined."""

    item = await _task("Task")

    with pytest.raises(ValueError, match="finite"):
        await tools.update_task(item, order_index=float("inf"))


async def test_link_tasks_creates_a_manual_edge(project: str) -> None:
    """``to_id`` is blocked by ``from_id`` and the edge is owned by the caller."""

    blocker = await _task("Blocker")
    blocked = await _task("Blocked")

    edge = await _call("link_tasks", {"from_id": blocker, "to_id": blocked})

    assert edge["type"] == "blocked_by"
    assert edge["source"] == "manual"
    assert edge["created"] is True
    assert await _next_id() == blocker
    async with session_scope() as session:
        stored = await session.get(Dependency, edge["id"])
        assert stored is not None
        assert (stored.from_id, stored.to_id) == (blocker, blocked)


async def test_link_tasks_is_idempotent(project: str) -> None:
    """Repeating the same edge returns the existing one instead of failing."""

    blocker = await _task("Blocker")
    blocked = await _task("Blocked")

    first = await _call("link_tasks", {"from_id": blocker, "to_id": blocked})
    second = await _call("link_tasks", {"from_id": blocker, "to_id": blocked})

    assert second["id"] == first["id"]
    assert second["created"] is False
    async with session_scope() as session:
        edges = list((await session.execute(select(Dependency))).scalars().all())
    assert len(edges) == 1


async def test_link_tasks_rejects_self_edge(project: str) -> None:
    item = await _task("Task")

    with pytest.raises(ValueError, match="itself"):
        await tools.link_tasks(item, item)


async def test_link_tasks_rejects_unknown_type(project: str) -> None:
    blocker = await _task("Blocker")
    blocked = await _task("Blocked")

    with pytest.raises(ValueError, match="unknown dependency type"):
        await tools.link_tasks(blocker, blocked, type="kills")


async def test_link_tasks_rejects_missing_item(project: str) -> None:
    blocker = await _task("Blocker")

    with pytest.raises(ValueError, match="not found"):
        await tools.link_tasks(blocker, "00000000-0000-0000-0000-000000000000")


async def test_archived_blocker_frees_manual_edge_target(project: str) -> None:
    """Manual edges obey M29: an archived blocker no longer holds the queue."""

    blocker = await _task("Blocker")
    blocked = await _task("Blocked")
    await _call("link_tasks", {"from_id": blocker, "to_id": blocked})

    async with session_scope() as session:
        stored = await session.get(WorkItem, blocker)
        assert stored is not None
        stored.status = WorkStatus.archived
        await session.commit()

    assert await _next_id() == blocked


async def test_link_tasks_bulk_creates_edges_in_one_call(project: str) -> None:
    """A plan's edges travel in one call: ``[{from, to, type?}]``."""

    blocker = await _task("Blocker")
    first = await _task("First blocked")
    second = await _task("Second blocked")

    payload = await _call(
        "link_tasks",
        {
            "edges": [
                {"from": blocker, "to": first},
                {"from": blocker, "to": second, "type": "blocks"},
            ]
        },
    )

    assert payload["count"] == 2
    assert payload["created"] == 2
    assert payload["failed"] == 0
    assert {record["type"] for record in payload["links"]} == {"blocked_by", "blocks"}


async def test_link_tasks_bulk_is_idempotent_and_reports_per_edge_errors(
    project: str,
) -> None:
    blocker = await _task("Blocker")
    blocked = await _task("Blocked")

    first = await _call("link_tasks", {"edges": [{"from": blocker, "to": blocked}]})
    second = await _call(
        "link_tasks",
        {
            "edges": [
                {"from": blocker, "to": blocked},
                {"from": blocker, "to": "00000000-0000-0000-0000-000000000000"},
            ]
        },
    )

    assert first["created"] == 1
    assert second["links"][0]["created"] is False
    assert second["failed"] == 1
    assert "not found" in second["links"][1]["error"]
    async with session_scope() as session:
        edges = list((await session.execute(select(Dependency))).scalars().all())
    assert len(edges) == 1


async def test_link_tasks_resolves_a_books_side_id(project: str) -> None:
    """``from``/``to`` accept what the prose says, not only a UUID."""

    blocker = await _task("Blocker")
    blocked = await _task("Blocked")
    async with session_scope() as session:
        stored = await session.get(WorkItem, blocker)
        assert stored is not None
        stored.meta = {**(stored.meta or {}), "external_id": "PM-A1"}
        await session.commit()

    payload = await _call("link_tasks", {"edges": [{"from": "PM-A1", "to": blocked}]})

    assert payload["created"] == 1
    assert payload["links"][0]["from_id"] == blocker
