"""Workflow transitions, gates and role permissions (M5)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import (
    AgentRole,
    Dependency,
    DependencyType,
    Note,
    NoteKind,
    Project,
    WorkItem,
    WorkItemType,
    WorkStatus,
)
from taskhub.repo.work_items import MAX_BATCH_ITEMS, apply_patch, get_item, resolve_item

ROLE_TRANSITIONS: dict[AgentRole, dict[WorkStatus, set[WorkStatus]]] = {
    AgentRole.agent: {
        WorkStatus.backlog: {WorkStatus.ready},
        WorkStatus.ready: {WorkStatus.in_progress, WorkStatus.blocked},
        WorkStatus.in_progress: {WorkStatus.review, WorkStatus.blocked},
        WorkStatus.blocked: {WorkStatus.in_progress},
        WorkStatus.review: set(),
        WorkStatus.done: set(),
        WorkStatus.cancelled: set(),
        WorkStatus.archived: set(),
    },
    AgentRole.reviewer: {
        WorkStatus.in_progress: {WorkStatus.review},
        WorkStatus.review: {WorkStatus.done, WorkStatus.in_progress},
        WorkStatus.done: {WorkStatus.archived},
        WorkStatus.archived: {WorkStatus.ready},
        WorkStatus.backlog: set(),
        WorkStatus.ready: set(),
        WorkStatus.blocked: set(),
        WorkStatus.cancelled: set(),
    },
    AgentRole.human: {
        WorkStatus.backlog: {WorkStatus.ready, WorkStatus.cancelled},
        WorkStatus.ready: {
            WorkStatus.in_progress,
            WorkStatus.blocked,
            WorkStatus.backlog,
            WorkStatus.cancelled,
        },
        WorkStatus.in_progress: {
            WorkStatus.review,
            WorkStatus.blocked,
            WorkStatus.cancelled,
        },
        WorkStatus.blocked: {WorkStatus.in_progress, WorkStatus.cancelled},
        WorkStatus.review: {
            WorkStatus.done,
            WorkStatus.in_progress,
            WorkStatus.cancelled,
        },
        WorkStatus.done: {
            WorkStatus.archived,
            WorkStatus.ready,
            WorkStatus.in_progress,
        },
        WorkStatus.cancelled: {WorkStatus.archived, WorkStatus.backlog},
        WorkStatus.archived: {WorkStatus.ready, WorkStatus.backlog},
    },
}


class FlowError(ValueError):
    """Raised when a transition or gate fails."""


@dataclass(frozen=True)
class StatusChange:
    item_id: str
    from_status: str
    to_status: str
    note_id: str | None
    #: Targets the same role may move the item to next. Carrying them in the ack
    #: removes the ``get_workflow`` call an agent otherwise needs after a move.
    allowed_next: tuple[str, ...] = ()


@dataclass(frozen=True)
class BatchChange:
    """Outcome of a bulk transition: one row per item, never an all-or-nothing blob."""

    results: list[dict[str, Any]]
    ok: int
    failed: int

    def to_dict(self) -> dict[str, Any]:
        """Render the reply: per-item outcomes plus the counters."""

        return {"results": self.results, "ok": self.ok, "failed": self.failed}


def _flow_config(project: Project) -> dict[str, Any]:
    config = project.config or {}
    flow = config.get("flow")
    return flow if isinstance(flow, dict) else {}


def _auto_close_enabled(project: Project) -> bool:
    """Whether the project lets an agent close ``review -> done`` on evidence."""

    return bool(_flow_config(project).get("auto_close_review"))


def _verification_satisfied(item: WorkItem) -> bool:
    """Whether ``meta.verification`` proves the acceptance criteria are met.

    The contract is deliberately explicit and deterministic: ``passed`` must be
    ``True`` and ``refs`` must name at least one piece of evidence (a test run,
    a metric id, an artifact). Prose alone is not evidence, so a missing or
    empty list fails the gate.
    """

    verification = (item.meta or {}).get("verification")
    if not isinstance(verification, Mapping):
        return False
    if verification.get("passed") is not True:
        return False
    refs = verification.get("refs")
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        return False
    return len(refs) > 0


def _auto_close_transition(
    project: Project, role: AgentRole, item: WorkItem, target: WorkStatus
) -> bool:
    """Whether ``role`` may reach ``target`` as an evidence-gated auto-close."""

    return (
        role is AgentRole.agent
        and item.status is WorkStatus.review
        and target is WorkStatus.done
        and _auto_close_enabled(project)
    )


def allowed_targets(project: Project, role: AgentRole, current: WorkStatus) -> set[WorkStatus]:
    """Return roles' allowed target statuses, with project overrides."""

    roles = _flow_config(project).get("roles")
    if isinstance(roles, dict):
        raw = roles.get(role.value)
        if isinstance(raw, list):
            result: set[WorkStatus] = set()
            for pair in raw:
                if not isinstance(pair, str) or "->" not in pair:
                    continue
                source, target = pair.split("->", 1)
                if source.strip() != current.value:
                    continue
                try:
                    result.add(WorkStatus(target.strip()))
                except ValueError:
                    continue
            return result
    return ROLE_TRANSITIONS.get(role, {}).get(current, set())


async def blocking_items(session: AsyncSession, item_id: str) -> list[str]:
    """Return ids of unfinished items that block ``item_id``."""

    stmt = (
        select(Dependency.from_id)
        .join(WorkItem, WorkItem.id == Dependency.from_id)
        .where(
            Dependency.to_id == item_id,
            Dependency.type.in_([DependencyType.blocks, DependencyType.blocked_by]),
            # Finished work never blocks: done is closed, while archived and
            # cancelled are out of the field of view (M29). Without this, the
            # required archive of a finished prerequisite would freeze every
            # dependent task.
            WorkItem.status.not_in([WorkStatus.done, WorkStatus.archived, WorkStatus.cancelled]),
            WorkItem.type != WorkItemType.requirement,
        )
    )
    return list((await session.execute(stmt)).scalars().all())


async def gate_errors(
    session: AsyncSession,
    item: WorkItem,
    target: WorkStatus,
    *,
    project: Project | None = None,
    role: AgentRole | None = None,
) -> list[str]:
    """Return human-readable gate failures for a target status.

    ``project`` and ``role`` are optional so the backwards-compatible helpers
    keep their two-argument form; the auto-close gate needs them to know whether
    a project opted in and whether the caller is the agent being auto-closed.
    """

    if item.type is WorkItemType.requirement:
        # Requirements are reference data: no estimate, RICE or acceptance
        # criteria are required to keep them in the graph.
        return []
    errors: list[str] = []
    if target in (
        WorkStatus.ready,
        WorkStatus.in_progress,
        WorkStatus.review,
        WorkStatus.done,
    ):
        blocked = await blocking_items(session, item.id)
        if blocked:
            errors.append(f"blocked by: {', '.join(blocked)}")
    if target is WorkStatus.ready:
        if item.estimate_hours is None or item.estimate_hours <= 0:
            errors.append("estimate_hours must be set before moving to ready")
        if not (item.meta or {}).get("rice"):
            errors.append("meta.rice must be set before moving to ready")
        if not item.acceptance_criteria:
            errors.append("acceptance_criteria must be set before ready")
    if target is WorkStatus.review and item.started_at is None:
        errors.append("item must be started before review")
    if target is WorkStatus.done:
        if not item.acceptance_criteria:
            errors.append("acceptance_criteria must be set before done")
        if (
            role is AgentRole.agent
            and item.status is WorkStatus.review
            and project is not None
            and _auto_close_enabled(project)
            and not _verification_satisfied(item)
        ):
            errors.append(
                "meta.verification (passed=true + refs) must prove acceptance "
                "before auto-closing review -> done"
            )
    return errors


async def check_ready_gate(session: AsyncSession, item: WorkItem) -> list[str]:
    """Backwards-compatible helper for the ready gate."""

    return await gate_errors(session, item, WorkStatus.ready)


async def check_done_gate(session: AsyncSession, item: WorkItem) -> list[str]:
    """Backwards-compatible helper for the done gate."""

    return await gate_errors(session, item, WorkStatus.done)


async def _resolve_target(
    session: AsyncSession, item: WorkItem, target_status: str, role: str
) -> tuple[WorkStatus, AgentRole, Project]:
    """Parse the target status and role, and load the owning project."""

    try:
        target = WorkStatus(target_status)
    except ValueError as exc:
        raise FlowError(f"unknown status: {target_status}") from exc
    try:
        role_enum = AgentRole(role)
    except ValueError as exc:
        raise FlowError(f"unknown role: {role}") from exc
    project = await session.get(Project, item.project_id)
    if project is None:
        raise FlowError(f"project '{item.project_id}' not found")
    return target, role_enum, project


def _assert_transition(
    project: Project, role_enum: AgentRole, item: WorkItem, target: WorkStatus
) -> None:
    """Raise when the role may not move the item away from its current status."""

    if target in allowed_targets(project, role_enum, item.status):
        return
    if _auto_close_transition(project, role_enum, item, target):
        return
    raise FlowError(
        f"transition {item.status.value} -> {target.value} "
        f"is not allowed for role {role_enum.value}"
    )


def _allowed_sorted(project: Project, role_enum: AgentRole, status: WorkStatus) -> tuple[str, ...]:
    """Sorted names of the statuses a role may reach from ``status``."""

    return tuple(sorted(entry.value for entry in allowed_targets(project, role_enum, status)))


def _shadow(item: WorkItem) -> WorkItem:
    """A detached copy used to dry-run gates with a patch applied.

    The copy keeps :func:`apply_patch` the only place that knows how a patch
    touches a row: a dry run exercises the same rules without adding a dirty
    object to the session.
    """

    return WorkItem(
        id=item.id,
        project_id=item.project_id,
        type=item.type,
        title=item.title,
        status=item.status,
        priority=item.priority,
        order_index=item.order_index,
        estimate_hours=item.estimate_hours,
        due_at=item.due_at,
        required_skill=item.required_skill,
        acceptance_criteria=item.acceptance_criteria,
        external_ref=item.external_ref,
        meta=dict(item.meta or {}),
        created_at=item.created_at,
        started_at=item.started_at,
        done_at=item.done_at,
        archived_at=item.archived_at,
    )


async def change_status(
    session: AsyncSession,
    item_id: str,
    target_status: str,
    *,
    role: str = "agent",
    actor: str = "mcp-client",
    note: str | None = None,
    audit: bool = True,
) -> StatusChange:
    """Validate a role-aware transition, apply gates and write an audit note.

    ``audit=False`` skips the per-item note because the caller writes one
    summary note for a whole batch; the transition itself is unchanged.
    """

    item = await get_item(session, item_id)
    if item is None:
        raise FlowError(f"work item '{item_id}' not found")
    if item.type is WorkItemType.requirement:
        raise FlowError(
            f"requirement '{item_id}' is a reference node; edit the requirement artifact instead"
        )
    target, role_enum, project = await _resolve_target(session, item, target_status, role)

    if target is item.status:
        return StatusChange(
            item_id=item.id,
            from_status=item.status.value,
            to_status=target.value,
            note_id=None,
            allowed_next=_allowed_sorted(project, role_enum, target),
        )

    _assert_transition(project, role_enum, item, target)

    errors = await gate_errors(session, item, target, project=project, role=role_enum)
    if errors:
        raise FlowError("; ".join(errors))

    previous = item.status
    now = datetime.now(UTC).replace(tzinfo=None)
    item.status = target
    if target is WorkStatus.in_progress and item.started_at is None:
        item.started_at = now
    if target is WorkStatus.done:
        item.done_at = now
    elif target is not WorkStatus.archived:
        item.done_at = None
    if target is WorkStatus.archived:
        item.archived_at = now
    else:
        item.archived_at = None

    note_id: str | None = None
    if audit:
        note_row = Note(
            project_id=item.project_id,
            work_item_id=item.id,
            kind=NoteKind.comment,
            content=note or f"status: {previous.value} -> {target.value}",
            author=actor,
            meta={
                "from": previous.value,
                "to": target.value,
                "role": role_enum.value,
            },
        )
        session.add(note_row)
        await session.flush()
        note_id = note_row.id

    return StatusChange(
        item_id=item.id,
        from_status=previous.value,
        to_status=target.value,
        note_id=note_id,
        allowed_next=_allowed_sorted(project, role_enum, target),
    )


async def workflow_info(session: AsyncSession, item_id: str, role: str = "agent") -> dict[str, Any]:
    """Describe the current status, allowed targets and gate errors."""

    item = await get_item(session, item_id)
    if item is None:
        raise FlowError(f"work item '{item_id}' not found")
    try:
        role_enum = AgentRole(role)
    except ValueError as exc:
        raise FlowError(f"unknown role: {role}") from exc
    project = await session.get(Project, item.project_id)
    if project is None:
        raise FlowError(f"project '{item.project_id}' not found")

    allowed = set(allowed_targets(project, role_enum, item.status))
    if _auto_close_transition(project, role_enum, item, WorkStatus.done):
        allowed.add(WorkStatus.done)
    gates: dict[str, list[str]] = {}
    for target in sorted(allowed, key=lambda status: status.value):
        gates[target.value] = await gate_errors(
            session, item, target, project=project, role=role_enum
        )

    return {
        "item_id": item.id,
        "status": item.status.value,
        "role": role_enum.value,
        "allowed": sorted(target.value for target in allowed),
        "gates": gates,
    }


def _parse_update(entry: Any, index: int) -> dict[str, Any]:
    """Validate one bulk update entry; raise before anything is written."""

    if not isinstance(entry, Mapping):
        raise FlowError(f"update {index}: each entry must be a mapping")
    ref = entry.get("item_id") or entry.get("id")
    status = entry.get("status") or entry.get("target_status")
    if not isinstance(ref, str) or not ref:
        raise FlowError(f"update {index}: item_id is required")
    if not isinstance(status, str) or not status:
        raise FlowError(f"update {index}: status is required")
    patch = entry.get("patch")
    if patch is not None and not isinstance(patch, Mapping):
        raise FlowError(f"update {index}: patch must be a mapping")
    note = entry.get("note")
    if note is not None and not isinstance(note, str):
        raise FlowError(f"update {index}: note must be a string")
    return {"item_id": ref, "status": status, "patch": patch, "note": note}


async def _change_one(
    session: AsyncSession,
    entry: Mapping[str, Any],
    *,
    role: str,
    actor: str,
    dry_run: bool,
    note_per_item: bool,
    default_note: str | None,
) -> tuple[dict[str, Any], str]:
    """Move one item of a batch; returns its record and its project id."""

    item = await resolve_item(session, str(entry["item_id"]))
    if item is None:
        raise FlowError(f"work item '{entry['item_id']}' not found")
    if item.type is WorkItemType.requirement:
        raise FlowError(
            f"requirement '{item.id}' is a reference node; edit the requirement artifact instead"
        )
    patch = entry.get("patch")

    if dry_run:
        shadow = _shadow(item)
        if patch:
            apply_patch(shadow, patch)
        target, role_enum, project = await _resolve_target(
            session, item, str(entry["status"]), role
        )
        if target is not item.status:
            _assert_transition(project, role_enum, item, target)
            errors = await gate_errors(session, shadow, target, project=project, role=role_enum)
            if errors:
                raise FlowError("; ".join(errors))
        record: dict[str, Any] = {
            "item_id": item.id,
            "from_status": item.status.value,
            "to_status": target.value,
            "dry_run": True,
        }
        return record, item.project_id

    if patch:
        apply_patch(item, patch)
        await session.flush()
    change = await change_status(
        session,
        item.id,
        str(entry["status"]),
        role=role,
        actor=actor,
        note=entry["note"] or (default_note if note_per_item else None),
        audit=note_per_item,
    )
    record = {
        "item_id": change.item_id,
        "from_status": change.from_status,
        "to_status": change.to_status,
        "note_id": change.note_id,
    }
    return record, item.project_id


async def change_status_batch(
    session: AsyncSession,
    updates: Sequence[Mapping[str, Any]],
    *,
    role: str = "agent",
    actor: str = "mcp-client",
    note: str | None = None,
    note_per_item: bool = False,
    dry_run: bool = False,
    atomic: bool = False,
) -> BatchChange:
    """Move many items in one call and report one outcome per item.

    Best-effort by default: each item runs inside its own savepoint, so a gate
    that fails on one row (a missing ``meta.rice``) leaves the other rows
    applied instead of discarding the whole batch. ``atomic=True`` drops the
    savepoints and lets the first failure abort the call.

    Audit trail: one summary note per project for the batch, and every record
    points at it. ``note_per_item=True`` restores the per-item note the single
    call writes. ``dry_run`` runs the same transitions — patch included —
    without writing anything.
    """

    parsed = [_parse_update(entry, index) for index, entry in enumerate(updates)]
    if not parsed:
        raise FlowError("no updates given")
    if len(parsed) > MAX_BATCH_ITEMS:
        raise FlowError(f"too many updates: {len(parsed)} (max {MAX_BATCH_ITEMS} per call)")

    results: list[dict[str, Any]] = []
    by_project: dict[str, list[dict[str, Any]]] = {}

    for entry in parsed:
        try:
            if atomic:
                record, project_id = await _change_one(
                    session,
                    entry,
                    role=role,
                    actor=actor,
                    dry_run=dry_run,
                    note_per_item=note_per_item,
                    default_note=note,
                )
            else:
                async with session.begin_nested():
                    record, project_id = await _change_one(
                        session,
                        entry,
                        role=role,
                        actor=actor,
                        dry_run=dry_run,
                        note_per_item=note_per_item,
                        default_note=note,
                    )
        except (FlowError, ValueError) as exc:
            if atomic:
                raise
            results.append({"item_id": entry["item_id"], "error": str(exc)})
            continue
        results.append(record)
        if not dry_run and record["from_status"] != record["to_status"]:
            record["_project_id"] = project_id
            by_project.setdefault(project_id, []).append(record)

    if not dry_run and not note_per_item and by_project:
        summary_ids = await _write_summary_notes(session, by_project, note=note, actor=actor)
        for record in results:
            project_id = record.pop("_project_id", None)
            if project_id is not None:
                record["note_id"] = summary_ids[project_id]

    ok = sum(1 for record in results if "error" not in record)
    return BatchChange(results=results, ok=ok, failed=len(results) - ok)


async def _write_summary_notes(
    session: AsyncSession,
    by_project: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    note: str | None,
    actor: str,
) -> dict[str, str]:
    """Write one audit note per project for a whole batch; returns ids by project."""

    note_ids: dict[str, str] = {}
    for project_id, records in by_project.items():
        lines = "; ".join(
            f"{record['item_id']}: {record['from_status']}->{record['to_status']}"
            for record in records
        )
        row = Note(
            project_id=project_id,
            work_item_id=None,
            kind=NoteKind.comment,
            content=f"{note or 'bulk status change'}: {len(records)} item(s) — {lines}",
            author=actor,
            meta={"batch": True, "count": len(records)},
        )
        session.add(row)
        await session.flush()
        note_ids[project_id] = row.id
    return note_ids
