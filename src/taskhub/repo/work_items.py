"""Work item and dependency repository."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import (
    DEPENDENCY_SOURCE_MANUAL,
    Claim,
    Dependency,
    DependencyType,
    WorkItem,
    WorkItemType,
    WorkStatus,
)

#: How many rows one bulk call may touch. A batch larger than this is a plan to
#: import, not a queue to walk; the cap keeps one call's error list readable.
MAX_BATCH_ITEMS = 100

#: Fields a patch may name. The same allowlist serves the single ``update_task``
#: path and every bulk write, so a bulk call can never write a field the single
#: call refuses.
PATCHABLE_FIELDS: tuple[str, ...] = (
    "title",
    "description",
    "priority",
    "estimate_hours",
    "due_at",
    "required_skill",
    "acceptance_criteria",
    "meta",
    "order_index",
)


def apply_patch(item: WorkItem, patch: Mapping[str, Any]) -> list[str]:
    """Apply a validated patch in memory and return the changed field names.

    ``None`` means "not provided" — the same rule the single ``update_task``
    uses — so a patch cannot erase a description. Unknown field names raise
    **before** anything mutates: a typo must surface as an error, not as a
    silent no-op.

    Args:
        item: The row to mutate (not flushed).
        patch: Field names mapped to new values.

    Returns:
        The names of the fields that actually changed.

    Raises:
        ValueError: If the patch is not a mapping or names an unknown field.
    """

    if not isinstance(patch, Mapping):
        raise ValueError("patch must be a mapping of field names to values")
    unknown = sorted(set(patch) - set(PATCHABLE_FIELDS))
    if unknown:
        allowed = ", ".join(PATCHABLE_FIELDS)
        raise ValueError(f"unknown field(s): {', '.join(unknown)} (allowed: {allowed})")

    changed: list[str] = []
    for name in PATCHABLE_FIELDS:
        if name not in patch:
            continue
        value = patch[name]
        if name == "meta":
            if value is None:
                continue
            if not isinstance(value, Mapping):
                raise ValueError("meta must be a mapping")
            merged = dict(item.meta or {})
            merged.update(value)
            item.meta = merged
        elif name == "due_at":
            if value is None:
                continue
            item.due_at = _coerce_datetime(value)
        elif name == "order_index":
            if value is None:
                continue
            item.order_index = _coerce_order_index(value)
        else:
            if value is None:
                continue
            setattr(item, name, value)
        changed.append(name)
    return changed


def _coerce_datetime(value: Any) -> datetime:
    """Accept an ISO string or a ``datetime`` for a patch value."""

    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"due_at is not an ISO datetime: {value}") from exc
    raise ValueError("due_at must be an ISO datetime string")


def _coerce_order_index(value: Any) -> float:
    """Order keys must be finite: ``NaN`` makes the queue sort undefined."""

    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("order_index must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError("order_index must be a finite number")
    return number


async def create_item(
    session: AsyncSession,
    *,
    project_id: str,
    title: str,
    type: WorkItemType = WorkItemType.task,
    description: str | None = None,
    parent_id: str | None = None,
    priority: int = 3,
    estimate_hours: float | None = None,
    due_at: datetime | None = None,
    required_skill: str | None = None,
    acceptance_criteria: str | None = None,
    external_ref: str | None = None,
    meta: dict[str, Any] | None = None,
    status: WorkStatus = WorkStatus.backlog,
    order_index: float = 1000.0,
) -> WorkItem:
    item = WorkItem(
        project_id=project_id,
        title=title,
        type=type,
        description=description,
        parent_id=parent_id,
        priority=priority,
        estimate_hours=estimate_hours,
        due_at=due_at,
        required_skill=required_skill,
        acceptance_criteria=acceptance_criteria,
        external_ref=external_ref,
        meta=meta or {},
        status=status,
        order_index=order_index,
    )
    session.add(item)
    await session.flush()
    return item


async def get_item(session: AsyncSession, item_id: str) -> WorkItem | None:
    return await session.get(WorkItem, item_id)


async def list_items_by_ids(session: AsyncSession, ids: Sequence[str]) -> list[WorkItem]:
    """Fetch several items in the caller's order; unknown ids are skipped.

    One query instead of one round trip per id: six ``get_task`` calls cost six
    turns of a whole conversation context, one ``get_task(ids=[...])`` costs one.

    Args:
        session: Active database session.
        ids: Work item ids, duplicates allowed.

    Returns:
        The rows that exist, in the order the ids were given.
    """

    unique = list(dict.fromkeys(ids))
    if not unique:
        return []
    rows = (await session.execute(select(WorkItem).where(WorkItem.id.in_(unique)))).scalars().all()
    by_id = {row.id: row for row in rows}
    return [by_id[item_id] for item_id in unique if item_id in by_id]


def _lookup_key(item: WorkItem) -> tuple[bool, bool, float]:
    """Preference order for a duplicate ``meta.external_id`` (M29).

    Live rows win over archived ones, an active status wins over a closed one
    (``done``/``cancelled``/``archived``), and the newest row wins last. Without
    a fixed order the same reference could name different items between calls.
    """

    closed = {WorkStatus.done, WorkStatus.cancelled, WorkStatus.archived}
    stamp = item.created_at.timestamp() if item.created_at else 0.0
    return (item.archived_at is not None, item.status in closed, -stamp)


async def resolve_item(session: AsyncSession, ref: str) -> WorkItem | None:
    """Resolve an item by id, ``meta.external_id`` or the tail of ``external_ref``.

    Agents read the books-side id (``PM-A2``) in frontmatter and prose, so a
    lookup that only accepts a UUID sends them into an error-and-retry loop that
    costs a conversation turn per typo. The order is the M29 contract: exact id
    first, then ``meta.external_id``, then the historical path tail; duplicates
    are broken deterministically by :func:`_lookup_key`.

    Args:
        session: Active database session.
        ref: A UUID, an ``external_id`` (``PM-A2``) or a path tail
            (``T-047`` out of ``docs/backlog/T-047.md``).

    Returns:
        The resolved row, or ``None`` when nothing matches.
    """

    if not ref:
        return None
    item = await session.get(WorkItem, ref)
    if item is not None:
        return item

    by_meta = (
        (
            await session.execute(
                select(WorkItem).where(WorkItem.meta["external_id"].as_string() == ref)
            )
        )
        .scalars()
        .all()
    )
    if by_meta:
        return min(by_meta, key=_lookup_key)

    # ``contains`` escapes LIKE wildcards in the reference, so a ``%`` in it
    # cannot turn into a full-table scan.
    tails = (
        (
            await session.execute(
                select(WorkItem).where(WorkItem.external_ref.contains(ref, autoescape=True))
            )
        )
        .scalars()
        .all()
    )
    matches = [
        row for row in tails if (row.external_ref or "").endswith((":" + ref, "/" + ref, ref))
    ]
    return min(matches, key=_lookup_key) if matches else None


async def list_items(
    session: AsyncSession,
    project_id: str,
    *,
    status: WorkStatus | None = None,
    limit: int = 100,
    offset: int = 0,
    include_requirements: bool = False,
) -> list[WorkItem]:
    stmt = select(WorkItem).where(WorkItem.project_id == project_id, WorkItem.archived_at.is_(None))
    if not include_requirements:
        stmt = stmt.where(WorkItem.type != WorkItemType.requirement)
    if status is not None:
        stmt = stmt.where(WorkItem.status == status)
    stmt = (
        stmt.order_by(
            WorkItem.priority.asc(),
            WorkItem.order_index.asc(),
            WorkItem.created_at.asc(),
        )
        .offset(offset)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def next_item(
    session: AsyncSession,
    project_id: str,
    *,
    required_skill: str | None = None,
    now: datetime | None = None,
) -> WorkItem | None:
    """Return the highest-priority unclaimed, unblocked item.

    Filtering is intentionally done in Python for M1 clarity; a SQL-only
    query with NOT EXISTS is a follow-up optimisation for the 10k-item target.
    """

    now = now or datetime.now(UTC).replace(tzinfo=None)
    stmt = select(WorkItem).where(
        WorkItem.project_id == project_id,
        WorkItem.archived_at.is_(None),
        WorkItem.status.in_([WorkStatus.ready, WorkStatus.backlog]),
        # Only executable work: requirements are reference nodes, epics and
        # features are containers. Offering them as "next" would stall an agent.
        WorkItem.type.in_([WorkItemType.task, WorkItemType.subtask]),
    )
    if required_skill:
        stmt = stmt.where(WorkItem.required_skill == required_skill)
    stmt = stmt.order_by(
        WorkItem.priority.asc(),
        WorkItem.order_index.asc(),
        WorkItem.created_at.asc(),
    )
    candidates = list((await session.execute(stmt)).scalars().all())
    if not candidates:
        return None

    claimed_stmt = select(Claim.work_item_id).where(
        Claim.released_at.is_(None), Claim.expires_at > now
    )
    claimed = set((await session.execute(claimed_stmt)).scalars().all())

    blocked_stmt = (
        select(Dependency.to_id)
        .join(WorkItem, WorkItem.id == Dependency.from_id)
        .where(
            Dependency.type.in_([DependencyType.blocks, DependencyType.blocked_by]),
            # Finished work never holds the queue: done is closed, archived and
            # cancelled are out of the field of view (M29). Mirrors the gate in
            # services/gates.py — two copies of this rule drift apart otherwise.
            WorkItem.status.not_in([WorkStatus.done, WorkStatus.archived, WorkStatus.cancelled]),
            WorkItem.type != WorkItemType.requirement,
        )
    )
    blocked = set((await session.execute(blocked_stmt)).scalars().all())

    for item in candidates:
        if item.id in claimed or item.id in blocked:
            continue
        return item
    return None


async def add_dependency(
    session: AsyncSession,
    *,
    from_id: str,
    to_id: str,
    type: DependencyType = DependencyType.blocked_by,
) -> Dependency:
    """Create an edge on behalf of a human/MCP caller.

    The edge is marked ``manual`` so the backlog importer never reconciles it
    away: only edges the importer created itself are its to delete.
    """

    if from_id == to_id:
        raise ValueError("an item cannot depend on itself")
    dependency = Dependency(
        from_id=from_id, to_id=to_id, type=type, source=DEPENDENCY_SOURCE_MANUAL
    )
    session.add(dependency)
    await session.flush()
    return dependency
