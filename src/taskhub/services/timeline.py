"""Computed plan-vs-actual timeline for the Gantt view.

The schema carries no planned start/end dates: only ``due_at`` (a deadline),
``started_at``/``done_at`` (actuals) and ``estimate_hours``. The timeline is
therefore *computed*:

* finished work is drawn from its real timestamps;
* open work is laid out back-to-back from ``now`` by one virtual worker, in
  topological order (a blocked task never starts before its blocker ends) and,
  among ready tasks, by priority.

The result is a plan, not a promise: every computed row is marked
``planned: true`` so a reader can tell the two apart. The whole thing is
deterministic -- same rows in, same dates out -- which the tests rely on.
"""

from __future__ import annotations

import heapq
from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import (
    Dependency,
    DependencyType,
    Project,
    WorkItem,
    WorkItemType,
    WorkStatus,
)

#: Calendar hours one working day holds when the project does not override it.
DEFAULT_HOURS_PER_DAY = 8.0
#: Minimum width of an unestimated open bar, in days.
DEFAULT_OPEN_DAYS = 0.5
#: A finished item without distinct timestamps still needs a visible bar.
DEFAULT_DONE_DAYS = 1.0
#: Statuses whose work is over; their bars come from real timestamps.
CLOSED_STATUSES = frozenset({WorkStatus.done, WorkStatus.cancelled, WorkStatus.archived})


def _midnight(value: datetime) -> datetime:
    """Drop the time component so bars align to whole days."""

    return datetime.combine(value.date(), time.min)


def _hours_per_day(project: Project) -> float:
    """Working hours in a day: ``config.timeline.hours_per_day`` or 8."""

    raw = (project.config or {}).get("timeline")
    if isinstance(raw, dict):
        try:
            value = float(raw.get("hours_per_day", DEFAULT_HOURS_PER_DAY))
        except (TypeError, ValueError):
            return DEFAULT_HOURS_PER_DAY
        if value > 0:
            return value
    return DEFAULT_HOURS_PER_DAY


def _duration_days(item: WorkItem, hours_per_day: float) -> float:
    """Bar width for an open item: its estimate, or a small placeholder."""

    if item.estimate_hours and item.estimate_hours > 0:
        return max(0.25, item.estimate_hours / hours_per_day)
    return DEFAULT_OPEN_DAYS


async def _load_items(session: AsyncSession, project: Project) -> list[WorkItem]:
    """Every live, executable row: requirements are reference nodes, not work."""

    result = await session.execute(
        select(WorkItem).where(
            WorkItem.project_id == project.id,
            WorkItem.archived_at.is_(None),
            WorkItem.type != WorkItemType.requirement,
        )
    )
    return list(result.scalars().all())


async def _load_edges(session: AsyncSession, ids: set[str]) -> list[Dependency]:
    """Precedence edges (``blocks`` / ``blocked_by``) between the given items."""

    if not ids:
        return []
    result = await session.execute(
        select(Dependency).where(
            Dependency.type.in_([DependencyType.blocks, DependencyType.blocked_by]),
            Dependency.from_id.in_(ids),
            Dependency.to_id.in_(ids),
        )
    )
    return list(result.scalars().all())


def _closed_span(item: WorkItem) -> tuple[datetime, datetime]:
    """Real dates of a finished item; a missing stamp falls back to creation."""

    end = _midnight(item.done_at or item.started_at or item.created_at)
    begin = _midnight(item.started_at or item.created_at)
    if begin > end:
        begin = end
    if end <= begin:
        end = begin + timedelta(days=DEFAULT_DONE_DAYS)
    return begin, end


def _schedule_open(
    items: list[WorkItem],
    blockers: dict[str, list[str]],
    done_finish: dict[str, datetime],
    now: datetime,
    hours_per_day: float,
) -> tuple[dict[str, datetime], dict[str, datetime]]:
    """Lay open items out back-to-back from ``now`` for one virtual worker.

    Topological order keeps a blocked task after its blocker; a priority heap
    decides the order among ready tasks. The ``cursor`` advances past every bar
    so independent work never overlaps -- the result reads as "when this gets
    worked on if we follow the queue".
    """

    open_ids = {item.id for item in items}
    by_id = {item.id: item for item in items}
    indegree = {item.id: 0 for item in items}
    dependents: dict[str, list[str]] = defaultdict(list)
    for item in items:
        for blocker in blockers.get(item.id, []):
            if blocker in open_ids:
                indegree[item.id] += 1
                dependents[blocker].append(item.id)

    start: dict[str, datetime] = {}
    finish: dict[str, datetime] = dict(done_finish)

    ready: list[tuple[int, float, float, str]] = []
    for item in items:
        if indegree[item.id] == 0:
            created = item.created_at.timestamp() if item.created_at else 0.0
            heapq.heappush(ready, (item.priority, item.order_index, created, item.id))

    cursor = now
    while ready:
        _, _, _, item_id = heapq.heappop(ready)
        item = by_id[item_id]
        begin = max([now, cursor, *(finish[b] for b in blockers.get(item.id, []) if b in finish)])
        end = begin + timedelta(days=_duration_days(item, hours_per_day))
        start[item.id] = begin
        finish[item.id] = end
        cursor = max(cursor, end)
        for child in dependents.get(item.id, []):
            indegree[child] -= 1
            if indegree[child] == 0:
                child_item = by_id[child]
                created = child_item.created_at.timestamp() if child_item.created_at else 0.0
                heapq.heappush(ready, (child_item.priority, child_item.order_index, created, child))

    # A cycle never reaches indegree zero. Lay the remainder out after the rest
    # so the view stays complete instead of silently dropping work.
    for item in (row for row in items if row.id not in start):
        begin = max([cursor, *(finish[b] for b in blockers.get(item.id, []) if b in finish)])
        end = begin + timedelta(days=_duration_days(item, hours_per_day))
        start[item.id] = begin
        finish[item.id] = end
        cursor = max(cursor, end)

    return start, finish


async def build_timeline(
    session: AsyncSession,
    project: Project,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the plan-vs-actual rows and the dependency edges for a project.

    Args:
        session: Active database session.
        project: The project to schedule.
        now: Anchor date for the plan; defaults to the current UTC day.

    Returns:
        ``{project, generated_at, now, hours_per_day, items, edges}`` where every
        item carries ``start``/``end`` ISO dates, ``due_at`` and a ``planned``
        flag that separates computed rows from real history.
    """

    now_dt = _midnight(now or datetime.now(UTC).replace(tzinfo=None))
    hours_per_day = _hours_per_day(project)
    items = await _load_items(session, project)
    ids = {item.id for item in items}
    edges = await _load_edges(session, ids)

    blockers: dict[str, list[str]] = defaultdict(list)
    for edge in edges:
        if edge.to_id in ids and edge.from_id in ids:
            blockers[edge.to_id].append(edge.from_id)

    closed = [item for item in items if item.status in CLOSED_STATUSES]
    open_items = [item for item in items if item.status not in CLOSED_STATUSES]

    start: dict[str, datetime] = {}
    finish: dict[str, datetime] = {}
    for item in closed:
        begin, end = _closed_span(item)
        start[item.id] = begin
        finish[item.id] = end

    open_start, open_finish = _schedule_open(open_items, blockers, finish, now_dt, hours_per_day)
    start.update(open_start)
    finish.update(open_finish)

    def sort_key(item: WorkItem) -> tuple[datetime, int, float, datetime]:
        return (start[item.id], item.priority, item.order_index, item.created_at)

    rows = [
        {
            "id": item.id,
            "title": item.title,
            "status": item.status.value,
            "type": item.type.value,
            "parent_id": item.parent_id,
            "estimate_hours": item.estimate_hours,
            "start": start[item.id].date().isoformat(),
            "end": finish[item.id].date().isoformat(),
            "due_at": item.due_at.isoformat() if item.due_at else None,
            "planned": item.id in open_start,
        }
        for item in sorted(items, key=sort_key)
    ]
    return {
        "project": project.slug,
        "generated_at": now_dt.isoformat(),
        "now": now_dt.date().isoformat(),
        "hours_per_day": hours_per_day,
        "items": rows,
        "edges": [
            {"from": edge.from_id, "to": edge.to_id, "type": edge.type.value} for edge in edges
        ],
    }
