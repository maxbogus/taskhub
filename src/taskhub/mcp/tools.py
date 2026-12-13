"""MCP tools for TaskHub (M1 subset)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.config import get_settings
from taskhub.db import session_scope
from taskhub.models import (
    Agent,
    AgentRole,
    Claim,
    Dependency,
    DependencyType,
    DocType,
    Document,
    ModelPrice,
    Note,
    NoteKind,
    Project,
    TaskTemplate,
    WorkItem,
    WorkItemType,
    WorkStatus,
)
from taskhub.repo.agents import get_or_create_agent as repo_get_or_create_agent
from taskhub.repo.claims import list_active_claims as repo_list_active_claims
from taskhub.repo.documents import get_document as repo_get_document
from taskhub.repo.documents import list_documents as repo_list_documents
from taskhub.repo.notes import add_note as repo_add_note
from taskhub.repo.notes import search_notes as repo_search_notes
from taskhub.repo.projects import find_project_by_path, get_project_by_slug
from taskhub.repo.projects import list_projects as repo_list_projects
from taskhub.repo.templates import get_template as repo_get_template
from taskhub.repo.templates import list_templates as repo_list_templates
from taskhub.repo.work_items import (
    MAX_BATCH_ITEMS,
    add_dependency,
    apply_patch,
    create_item,
    get_item,
    list_items_by_ids,
    next_item,
    resolve_item,
)
from taskhub.repo.work_items import (
    list_items as repo_list_items,
)
from taskhub.services.backlog_importer import import_backlog as import_backlog_service
from taskhub.services.backup import create_backup
from taskhub.services.claims import (
    ClaimError,
)
from taskhub.services.claims import (
    acquire_claim as acquire_claim_service,
)
from taskhub.services.claims import (
    release_claim as release_claim_service,
)
from taskhub.services.collect import import_all as import_all_service
from taskhub.services.documents import upsert_document as upsert_document_service
from taskhub.services.economics import (
    cost_series as cost_series_service,
)
from taskhub.services.economics import (
    economics_report as economics_report_service,
)
from taskhub.services.economics import (
    economics_summary as economics_summary_service,
)
from taskhub.services.economics import (
    load_price_specs,
)
from taskhub.services.evaluation import evaluate_project as evaluate_project_service
from taskhub.services.export import export_notes as export_notes_service
from taskhub.services.gates import (
    FlowError,
    blocking_items,
)
from taskhub.services.gates import (
    change_status as change_status_service,
)
from taskhub.services.gates import (
    change_status_batch as change_status_batch_service,
)
from taskhub.services.gates import (
    workflow_info as workflow_info_service,
)
from taskhub.services.ingest_lock import run_ingest_once as run_ingest_once_service
from taskhub.services.metric_ingest import (
    log_activity as log_activity_service,
)
from taskhub.services.metric_ingest import (
    metrics_report as metrics_report_service,
)
from taskhub.services.metric_ingest import (
    task_metrics as task_metrics_service,
)
from taskhub.services.note_importer import import_all_notes as import_all_notes_service
from taskhub.services.portfolio import portfolio_summary as portfolio_summary_service
from taskhub.services.price_store import (
    add_audit_note,
)
from taskhub.services.price_store import (
    close_price as close_price_service,
)
from taskhub.services.price_store import (
    set_price as set_price_service,
)
from taskhub.services.price_store import (
    set_project_rates as set_project_rates_service,
)
from taskhub.services.price_store import (
    sync_prices as sync_prices_service,
)
from taskhub.services.projects import archive_project as archive_project_service
from taskhub.services.projects import audit_projects as audit_projects_service
from taskhub.services.projects import move_project as move_project_service
from taskhub.services.projects import register_projects as register_projects_service
from taskhub.services.projects import sync_projects as sync_projects_service
from taskhub.services.scope import resolve_scope
from taskhub.services.templates import (
    DEFAULT_TEMPLATE_SOURCES,
)
from taskhub.services.templates import (
    apply_template as apply_template_service,
)
from taskhub.services.templates import (
    import_templates as import_templates_service,
)
from taskhub.services.timeline import build_timeline as build_timeline_service


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def _work_item_type(value: str) -> WorkItemType:
    try:
        return WorkItemType(value)
    except ValueError as exc:
        raise ValueError(f"unknown work item type: {value}") from exc


def _ref(item: WorkItem | None) -> dict[str, Any] | None:
    if item is None:
        return None
    return {"id": item.id, "title": item.title, "status": item.status.value}


def _queue_row(item: WorkItem) -> dict[str, Any]:
    """The four keys a queue row needs; the effort is one ``fields=`` away."""

    return {
        "id": item.id,
        "title": item.title,
        "status": item.status.value,
        "priority": item.priority,
    }


#: Every field ``serialize_item`` can project.
ITEM_FIELDS: tuple[str, ...] = (
    "id",
    "type",
    "title",
    "status",
    "priority",
    "order_index",
    "estimate_hours",
    "due_at",
    "required_skill",
    "external_ref",
    "external_id",
    "parent_id",
    "created_at",
    "done_at",
    "project_id",
    "meta",
    "description",
    "acceptance_criteria",
)

#: What a queue view needs: identity, the state and the priority band.
#:
#: The ordering keys are implicit — the page is already sorted by ``priority``,
#: then ``order_index``, then ``created_at`` — and the effort lives behind
#: ``fields=`` or :func:`get_task`. Seven fields cost 4.1 KB per page of 20;
#: these four cost 2.9 KB.
LISTED_FIELDS: tuple[str, ...] = ("id", "title", "status", "priority")

#: What a single-task read carries before anyone asks for prose or the blob.
TASK_FIELDS: tuple[str, ...] = (
    "id",
    "type",
    "title",
    "status",
    "priority",
    "estimate_hours",
    "due_at",
    "required_skill",
    "external_id",
    "parent_id",
)

#: How many candidates a name lookup answers with.
FIND_PROJECT_LIMIT = 5


def _item_value(item: WorkItem, name: str) -> Any:
    """Read one projectable field in a JSON-ready form."""

    if name == "external_id":
        return (item.meta or {}).get("external_id")
    if name == "meta":
        return item.meta or None
    value = getattr(item, name)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _check_fields(fields: Sequence[str] | None) -> tuple[str, ...] | None:
    """Validate a projection request; ``id`` is always included."""

    if not fields:
        return None
    unknown = [name for name in fields if name not in ITEM_FIELDS]
    if unknown:
        allowed = ", ".join(ITEM_FIELDS)
        raise ValueError(f"unknown field(s): {', '.join(unknown)} (allowed: {allowed})")
    return ("id", *(name for name in fields if name != "id"))


def serialize_item(
    item: WorkItem,
    *,
    fields: Sequence[str] | None = None,
    include_meta: bool = False,
    full: bool = False,
) -> dict[str, Any]:
    """Serialise an item for an MCP reply.

    Three shapes, by increasing cost:

    * default — the projection a queue needs (``LISTED_FIELDS``), no ``None``
      keys, no ``meta``;
    * ``fields`` / ``include_meta`` — the same projection widened on request;
    * ``full`` — the pre-projection shape (every key, nulls kept, description
      and the whole ``meta``), kept so existing clients keep working.

    Args:
        item: The work item to serialise.
        fields: Allowlisted field names; ``id`` is always included.
        include_meta: Add the ``meta`` blob to the projection.
        full: Return the legacy complete shape.

    Returns:
        A JSON-ready mapping.

    Raises:
        ValueError: If ``fields`` names an unknown field.
    """

    if full:
        return {
            "id": item.id,
            "project_id": item.project_id,
            "type": item.type.value,
            "title": item.title,
            "status": item.status.value,
            "priority": item.priority,
            "order_index": item.order_index,
            "estimate_hours": item.estimate_hours,
            "due_at": item.due_at.isoformat() if item.due_at else None,
            "required_skill": item.required_skill,
            "external_ref": item.external_ref,
            "external_id": (item.meta or {}).get("external_id"),
            "parent_id": item.parent_id,
            "meta": item.meta or {},
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "done_at": item.done_at.isoformat() if item.done_at else None,
            "description": item.description,
            "acceptance_criteria": item.acceptance_criteria,
        }
    names = _check_fields(fields) or LISTED_FIELDS
    data: dict[str, Any] = {}
    for name in names:
        value = _item_value(item, name)
        if value is None or value == {} or value == []:
            continue
        data[name] = value
    if include_meta and "meta" not in data:
        meta = _item_value(item, "meta")
        if meta:
            data["meta"] = meta
    return data


async def create_task(
    project_slug: str,
    title: str,
    type: str = "task",
    description: str | None = None,
    parent_id: str | None = None,
    priority: int = 3,
    estimate_hours: float | None = None,
    required_skill: str | None = None,
    due_at: str | None = None,
    external_ref: str | None = None,
) -> dict[str, Any]:
    """Create a work item in a project."""

    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        item = await create_item(
            session,
            project_id=project.id,
            title=title,
            type=_work_item_type(type),
            description=description,
            parent_id=parent_id,
            priority=priority,
            estimate_hours=estimate_hours,
            due_at=_parse_dt(due_at),
            required_skill=required_skill,
            external_ref=external_ref,
        )
        await session.commit()
        # An ack, not the item: the caller already knows what it asked for.
        return {"id": item.id, "status": item.status.value, "created": True}


async def get_context(item_id: str, note_limit: int = 5) -> dict[str, Any]:
    """Return compact task context: parent, children, blockers, recent notes."""

    async with session_scope() as session:
        item = await resolve_item(session, item_id)
        if item is None:
            raise ValueError(f"work item '{item_id}' not found")
        project = await session.get(Project, item.project_id)
        parent = await get_item(session, item.parent_id) if item.parent_id else None
        children = list(
            (
                await session.execute(
                    select(WorkItem)
                    .where(WorkItem.parent_id == item.id)
                    .order_by(WorkItem.priority.asc())
                )
            )
            .scalars()
            .all()
        )
        blockers = await blocking_items(session, item.id)
        notes = list(
            (
                await session.execute(
                    select(Note)
                    .where(Note.work_item_id == item.id)
                    .order_by(Note.created_at.desc())
                    .limit(note_limit)
                )
            )
            .scalars()
            .all()
        )
        return {
            "item": serialize_item(item),
            "parent": _ref(parent),
            "children": [_ref(child) for child in children],
            "blocking": blockers,
            "last_notes": [
                {
                    "note_id": note.id,
                    "kind": note.kind.value,
                    "snippet": snippet(note.content, CONTEXT_SNIPPET_CHARS),
                    "author": note.author,
                    "created_at": note.created_at.isoformat(),
                    "truncated": len(note.content) > CONTEXT_SNIPPET_CHARS,
                }
                for note in notes
            ],
            # One links block: repeating the same URI on every note is noise.
            "links": {
                "doc": f"task://{item.id}",
                "context": f"task://{item.id}/context",
                **({"backlog": f"project://{project.slug}/backlog"} if project else {}),
            },
        }


def _project_task(item: WorkItem, names: Sequence[str], *, with_meta: bool) -> dict[str, Any]:
    """Project one item for a single-task reply, dropping empty keys."""

    data: dict[str, Any] = {}
    for name in names:
        value = _item_value(item, name)
        if value is not None and value != {}:
            data[name] = value
    if with_meta:
        data["has"] = {
            "description": bool(item.description),
            "acceptance_criteria": bool(item.acceptance_criteria),
        }
        data["links"] = {
            "doc": f"task://{item.id}",
            "context": f"task://{item.id}/context",
        }
    return data


async def get_task(
    item_id: str | None = None,
    fields: list[str] | None = None,
    ids: list[str] | None = None,
) -> dict[str, Any]:
    """One task, or one compact page for a list of ids.

    The default answer is the decision set — id, type, title, status, priority
    and the planning keys — plus ``has`` flags that say whether a description
    or acceptance criteria exist at all. The text itself is a ``fields=``
    request or the ``task://{id}`` resource: a 5 KB body in every read is the
    cost this split exists to avoid.

    ``ids`` answers many tasks in one call (the shape a plan review needs):
    ``{items, missing, count}``, up to ``MAX_BATCH_ITEMS`` references. Every
    reference may be a UUID, a books-side id (``PM-A2``) or a path tail.
    """

    names = _check_fields(fields) or TASK_FIELDS
    if ids is not None:
        if not ids:
            return {"items": [], "missing": [], "count": 0}
        if len(ids) > MAX_BATCH_ITEMS:
            raise ValueError(f"too many ids: {len(ids)} (max {MAX_BATCH_ITEMS} per call)")
        async with session_scope() as session:
            known = {item.id: item for item in await list_items_by_ids(session, ids)}
            resolved: list[WorkItem] = []
            seen: set[str] = set()
            missing: list[str] = []
            for ref in ids:
                item = known.get(ref) or await resolve_item(session, ref)
                if item is None:
                    missing.append(ref)
                    continue
                if item.id in seen:
                    continue
                seen.add(item.id)
                resolved.append(item)
            return {
                "items": [_project_task(item, names, with_meta=False) for item in resolved],
                "missing": list(dict.fromkeys(missing)),
                "count": len(resolved),
            }
    if not item_id:
        raise ValueError("pass item_id or ids")
    async with session_scope() as session:
        item = await resolve_item(session, item_id)
        if item is None:
            raise ValueError(f"work item '{item_id}' not found")
        return _project_task(item, names, with_meta=not fields)


async def get_next_item(
    project_slug: str | None = None,
    cwd: str | None = None,
    required_skill: str | None = None,
) -> dict[str, Any]:
    """Return the highest-priority available task for the resolved scope."""

    async with session_scope() as session:
        scope = await resolve_scope(session, cwd=cwd, project_slug=project_slug)
        if scope.project is None:
            return {"item": None, "reason": "global scope: pass project_slug or cwd"}
        item = await next_item(session, scope.project.id, required_skill=required_skill)
        if item is None:
            return {
                "item": None,
                "reason": "no available items",
                "project": scope.project.slug,
            }
        return {"item": serialize_item(item), "project": scope.project.slug}


async def update_task(
    item_id: str | None = None,
    title: str | None = None,
    description: str | None = None,
    priority: int | None = None,
    estimate_hours: float | None = None,
    due_at: str | None = None,
    required_skill: str | None = None,
    acceptance_criteria: str | None = None,
    meta: dict[str, Any] | None = None,
    order_index: float | None = None,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Update mutable fields of one task or many; status goes through change_status.

    ``order_index`` moves an item inside its priority band: the queue sorts by
    priority first, then ``order_index``, then ``created_at``. Imported items all
    start at ``1000.0``, so without this a plan cannot choose its own order.

    ``items`` is the bulk form — ``[{item_id, priority?, meta?, ...}]`` — and
    answers ``{updated: [{id, changed}], count, failed}``. One bad entry does
    not sink the batch: its savepoint rolls back and the error travels with it.
    """

    if items is not None:
        if not items:
            raise ValueError("items is empty: pass at least one item or use item_id")
        return await _update_many(items)
    if not item_id:
        raise ValueError("pass item_id or items")
    patch: dict[str, Any] = {
        "title": title,
        "description": description,
        "priority": priority,
        "estimate_hours": estimate_hours,
        "due_at": due_at,
        "required_skill": required_skill,
        "acceptance_criteria": acceptance_criteria,
        "meta": meta,
        "order_index": order_index,
    }
    async with session_scope() as session:
        item = await resolve_item(session, item_id)
        if item is None:
            raise ValueError(f"work item '{item_id}' not found")
        changed = apply_patch(item, patch)
        await session.commit()
        # An ack, not the item: echoing it back would cost ~2 KB per edit.
        return {"id": item.id, "status": item.status.value, "changed": changed}


async def _update_many(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply one patch per item, each in its own savepoint; report per row."""

    if len(items) > MAX_BATCH_ITEMS:
        raise ValueError(f"too many items: {len(items)} (max {MAX_BATCH_ITEMS} per call)")
    results: list[dict[str, Any]] = []
    async with session_scope() as session:
        for entry in items:
            if not isinstance(entry, dict):
                raise ValueError("each item must be a mapping of item_id and fields")
            payload = dict(entry)
            ref = payload.pop("item_id", None) or payload.pop("id", None)
            if not isinstance(ref, str) or not ref:
                raise ValueError("each item needs an item_id")
            try:
                async with session.begin_nested():
                    item = await resolve_item(session, ref)
                    if item is None:
                        raise ValueError(f"work item '{ref}' not found")
                    changed = apply_patch(item, payload)
            except ValueError as exc:
                results.append({"item_id": ref, "error": str(exc)})
                continue
            results.append({"id": item.id, "changed": changed})
        await session.commit()
    return {
        "updated": results,
        "count": len(results),
        "failed": sum(1 for record in results if "error" in record),
    }


def _serialize_dependency(dependency: Dependency, *, created: bool) -> dict[str, Any]:
    """Describe an edge; ``to_id`` is the blocked item, ``from_id`` the blocker."""

    return {
        "id": dependency.id,
        "from_id": dependency.from_id,
        "to_id": dependency.to_id,
        "type": dependency.type.value,
        "source": dependency.source,
        "created": created,
    }


async def _link_once(
    session: AsyncSession, from_id: str, to_id: str, dependency_type: DependencyType
) -> tuple[Dependency, bool]:
    """Create one manual edge or return the existing one; never commits."""

    resolved: list[str] = []
    for item_id in (from_id, to_id):
        item = await resolve_item(session, item_id)
        if item is None:
            raise ValueError(f"work item '{item_id}' not found")
        resolved.append(item.id)
    source, target = resolved
    if source == target:
        raise ValueError("an item cannot depend on itself")
    existing = (
        await session.execute(
            select(Dependency).where(
                Dependency.from_id == source,
                Dependency.to_id == target,
                Dependency.type == dependency_type,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False
    dependency = await add_dependency(session, from_id=source, to_id=target, type=dependency_type)
    return dependency, True


def _dependency_type(value: str) -> DependencyType:
    """Parse an edge type name with the allowed list in the error."""

    try:
        return DependencyType(value)
    except ValueError as exc:
        allowed = ", ".join(kind.value for kind in DependencyType)
        raise ValueError(f"unknown dependency type '{value}' (allowed: {allowed})") from exc


async def link_tasks(
    from_id: str | None = None,
    to_id: str | None = None,
    type: str = "blocked_by",
    edges: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create one manual dependency edge or a list of them.

    For ``blocked_by`` the meaning reads "``to_id`` is blocked by ``from_id``";
    ``blocks`` says the same from the other side; ``relates`` only links. The
    edge is marked ``manual``, so a re-import never reconciles it away, and
    repeating it returns the existing row with ``created=false``.

    ``edges`` is the bulk form — ``[{from, to, type?}]`` — and answers
    ``{links: [{from_id, to_id, type, created}], count, created, failed}``. A
    plan with forty edges costs one call, not forty.
    """

    if edges is not None:
        if not edges:
            raise ValueError("edges is empty: pass at least one edge or use from_id/to_id")
        return await _link_many(edges)
    if not from_id or not to_id:
        raise ValueError("pass from_id and to_id, or edges")
    dependency_type = _dependency_type(type)
    async with session_scope() as session:
        dependency, created = await _link_once(session, from_id, to_id, dependency_type)
        await session.commit()
        return _serialize_dependency(dependency, created=created)


async def _link_many(edges: list[dict[str, Any]]) -> dict[str, Any]:
    """Create many edges, each in its own savepoint; report per edge."""

    if len(edges) > MAX_BATCH_ITEMS:
        raise ValueError(f"too many edges: {len(edges)} (max {MAX_BATCH_ITEMS} per call)")
    results: list[dict[str, Any]] = []
    async with session_scope() as session:
        for entry in edges:
            if not isinstance(entry, dict):
                raise ValueError("each edge must be a mapping of from, to and type")
            source = entry.get("from") or entry.get("from_id")
            target = entry.get("to") or entry.get("to_id")
            if not isinstance(source, str) or not isinstance(target, str):
                raise ValueError("each edge needs from and to")
            try:
                dependency_type = _dependency_type(str(entry.get("type") or "blocked_by"))
                async with session.begin_nested():
                    dependency, created = await _link_once(session, source, target, dependency_type)
            except ValueError as exc:
                results.append({"from_id": source, "to_id": target, "error": str(exc)})
                continue
            results.append(
                {
                    "from_id": dependency.from_id,
                    "to_id": dependency.to_id,
                    "type": dependency.type.value,
                    "created": created,
                }
            )
        await session.commit()
    return {
        "links": results,
        "count": len(results),
        "created": sum(1 for record in results if record.get("created")),
        "failed": sum(1 for record in results if "error" in record),
    }


async def change_status(
    item_id: str | None = None,
    target_status: str | None = None,
    role: str = "agent",
    actor: str = "mcp-client",
    note: str | None = None,
    items: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Move one task or a batch through the gates; the reply names the next steps.

    A single move answers ``{item_id, from_status, to_status, note_id, next}``:
    ``next`` lists the targets the role may reach from the new status, which
    removes the ``get_workflow`` call an agent needs after every move.

    ``items`` is the bulk form — ``[{item_id, status, note?, patch?}]`` — and
    answers ``{results: [{item_id, from_status, to_status, note_id, error?}],
    ok, failed}``. Each item runs in its own savepoint, so one gate failure does
    not discard the batch; ``patch`` sets the fields a gate needs
    (``estimate_hours``, ``meta.rice``, ``acceptance_criteria``) in the same
    call, and ``dry_run`` reports what the gates would say without writing.
    """

    if items is not None:
        if not items:
            raise ValueError("items is empty: pass at least one item or use item_id")
        async with session_scope() as session:
            try:
                batch = await change_status_batch_service(
                    session,
                    items,
                    role=role,
                    actor=actor,
                    note=note,
                    dry_run=dry_run,
                )
            except (FlowError, ValueError):
                await session.rollback()
                raise
            if dry_run:
                await session.rollback()
            else:
                await session.commit()
        return batch.to_dict()
    if not item_id or not target_status:
        raise ValueError("pass item_id and target_status, or a list of items")
    async with session_scope() as session:
        item = await resolve_item(session, item_id)
        if item is None:
            raise ValueError(f"work item '{item_id}' not found")
        try:
            result = await change_status_service(
                session,
                item.id,
                target_status,
                role=role,
                actor=actor,
                note=note,
            )
            await session.commit()
        except FlowError as exc:
            raise ValueError(str(exc)) from exc
        return {
            "item_id": result.item_id,
            "from_status": result.from_status,
            "to_status": result.to_status,
            "note_id": result.note_id,
            "next": list(result.allowed_next),
        }


async def get_workflow(item_id: str, role: str = "agent") -> dict[str, Any]:
    """Return current status, allowed targets and gate errors."""

    async with session_scope() as session:
        try:
            return await workflow_info_service(session, item_id, role)
        except FlowError as exc:
            raise ValueError(str(exc)) from exc


async def list_projects(full: bool = False) -> dict[str, Any]:
    """Registry map: slugs and counters. Prefer find_project for one project.

    The default entry is ``{slug, by_status}`` — a hundred checkouts otherwise
    cost ~15 KB of names and absolute paths nobody reads. ``full=true`` is the
    registry view: ``name``, ``root_path`` and the requirement counter. To find
    *one* project use :func:`find_project`: a lookup costs a line, the map
    costs a page.
    """

    async with session_scope() as session:
        projects = await repo_list_projects(session)
        result: list[dict[str, Any]] = []
        for project in projects:
            rows = (
                await session.execute(
                    select(WorkItem.status, func.count())
                    .where(
                        WorkItem.project_id == project.id,
                        WorkItem.type != WorkItemType.requirement,
                    )
                    .group_by(WorkItem.status)
                )
            ).all()
            requirements = (
                await session.execute(
                    select(func.count())
                    .select_from(WorkItem)
                    .where(
                        WorkItem.project_id == project.id,
                        WorkItem.type == WorkItemType.requirement,
                    )
                )
            ).scalar_one()
            by_status = {status.value: count for status, count in rows}
            entry: dict[str, Any] = {"slug": project.slug}
            counters = (
                by_status if full else {name: count for name, count in by_status.items() if count}
            )
            if counters:
                entry["by_status"] = counters
            if requirements or full:
                entry["requirements"] = int(requirements)
            if full:
                entry["name"] = project.name
                entry["root_path"] = project.root_path
            result.append(entry)
        return {"projects": result, "count": len(result)}


async def find_project(query: str, limit: int = FIND_PROJECT_LIMIT) -> dict[str, Any]:
    """Resolve a project by name, slug or path — preferred over listing.

    A shortlist, not the registry: a match carries the slug, the human name and
    a ``score`` (3 — exact slug or a directory inside the checkout, 2 — exact
    name, 1 — substring of slug, name or root). No match is an empty answer,
    not an error.

    Args:
        query: A slug, a project name, part of either, or a directory inside
            the checkout.
        limit: Maximum number of candidates to return.

    Returns:
        ``{matches: [{slug, name, score}], count}``.

    Raises:
        ValueError: The query is empty or ``limit`` is below one.
    """

    needle = query.strip()
    if not needle:
        raise ValueError("query must not be empty")
    if limit < 1:
        raise ValueError("limit must be >= 1")
    lowered = needle.lower()
    async with session_scope() as session:
        projects = await repo_list_projects(session)
        by_path = (
            await find_project_by_path(session, needle) if Path(needle).is_absolute() else None
        )
        scored: list[tuple[int, str, Project]] = []
        for project in projects:
            slug = project.slug.lower()
            name = (project.name or "").lower()
            root = (project.root_path or "").lower()
            if (by_path is not None and project.id == by_path.id) or slug == lowered:
                score = 3
            elif name == lowered:
                score = 2
            elif lowered in slug or lowered in name or lowered in root:
                score = 1
            else:
                continue
            scored.append((score, project.slug, project))
        scored.sort(key=lambda entry: (-entry[0], entry[1]))
        matches = [
            {"slug": project.slug, "name": project.name, "score": score}
            for score, _slug, project in scored[:limit]
        ]
        return {"matches": matches, "count": len(matches)}


async def project_status(project_slug: str) -> dict[str, Any]:
    """Compact project snapshot: counters, EVM and a short forecast."""

    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        evaluation = await evaluate_project_service(
            session, project, n_iterations=1000, random_seed=42
        )
        forecast = evaluation["forecast"]
        return {
            "project": project.slug,
            "generated_at": evaluation["generated_at"],
            "total_items": evaluation["items"]["total"],
            "by_status": evaluation["items"]["by_status"],
            "progress": evaluation["progress"],
            "progress_money": evaluation["progress_money"],
            "forecast": {
                "status": forecast.get("status"),
                "p50": forecast.get("p50"),
                "p90": forecast.get("p90"),
                "pct_completed": forecast.get("pct_completed"),
            },
            "health": evaluation["health"],
        }


async def project_timeline(project_slug: str) -> dict[str, Any]:
    """Plan-vs-actual Gantt rows and dependency edges for one project.

    Finished work carries its real dates; open work is a computed plan laid out
    from today by estimate and dependency, so ``planned`` marks the difference.
    """

    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        return await build_timeline_service(session, project)


async def evaluate_project(project_slug: str, n_iterations: int = 2000) -> dict[str, Any]:
    """Full project evaluation: RICE, EVM, Monte Carlo and health."""

    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        return await evaluate_project_service(session, project, n_iterations=n_iterations)


async def forecast_project(project_slug: str) -> dict[str, Any]:
    """Forecast-only view for agents that do not need the full evaluation."""

    evaluation = await evaluate_project(project_slug, n_iterations=2000)
    return {
        "project": evaluation["project"],
        "forecast": evaluation["forecast"],
        "progress": evaluation["progress"],
    }


async def import_backlog(
    project_slug: str,
    path: str | None = None,
    dry_run: bool = False,
    skip_backup: bool = False,
) -> dict[str, Any]:
    """Import existing file backlogs into a project (backup first)."""

    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        source = Path(path).expanduser() if path else None
        report = await import_backlog_service(
            session,
            project,
            source_path=source,
            dry_run=dry_run,
            skip_backup=skip_backup,
        )
        payload = report.to_dict()
        payload["project"] = project.slug
        payload["dry_run"] = dry_run
        return payload


async def backup_db(backup_dir: str | None = None, keep: int | None = None) -> dict[str, Any]:
    """Create an online SQLite backup and return its path (with retention)."""

    target = await create_backup(
        backup_dir=Path(backup_dir).expanduser() if backup_dir else None,
        keep=keep,
    )
    return {"status": "ok", "path": str(target)}


async def ingest_metrics(
    project_slug: str | None = None,
    tasks_root: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ingest Cline task history into sessions and metrics (singleton)."""

    return await run_ingest_once_service(
        project_slug=project_slug,
        tasks_root=tasks_root,
        limit=limit,
        dry_run=dry_run,
    )


async def log_activity(
    project_slug: str,
    work_item_id: str | None = None,
    agent_name: str = "human",
    source: str = "manual",
    external_id: str | None = None,
    model: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    duration_ms: int = 0,
    active_ms: int = 0,
    cost_usd: float | None = None,
    success: bool = True,
) -> dict[str, Any]:
    """Record a manual session/metric (active collection)."""

    async with session_scope() as session:
        return await log_activity_service(
            session,
            project_slug=project_slug,
            work_item_id=work_item_id,
            agent_name=agent_name,
            source=source,
            external_id=external_id,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            duration_ms=duration_ms,
            active_ms=active_ms,
            cost_usd=cost_usd,
            success=success,
        )


async def task_metrics(item_id: str) -> dict[str, Any]:
    """Return aggregated time/token/cost metrics for a task."""

    async with session_scope() as session:
        return await task_metrics_service(session, item_id)


async def metrics_report(
    project_slug: str | None = None,
    group_by: str = "model",
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Aggregate metrics by model, agent, task or project."""

    async with session_scope() as session:
        return await metrics_report_service(
            session,
            project_slug=project_slug,
            group_by=group_by,
            since=since,
        )


#: Characters of a note body a list reply carries; the body lives in a resource.
SNIPPET_CHARS = 160
CONTEXT_SNIPPET_CHARS = 280


def snippet(text: str, max_chars: int = SNIPPET_CHARS) -> str:
    """Collapse a note body to one short line, marking the cut with an ellipsis.

    Args:
        text: The raw body.
        max_chars: Maximum length of the returned line.

    Returns:
        A single-line excerpt no longer than ``max_chars``.
    """

    flat = " ".join(text.split())
    if len(flat) <= max_chars:
        return flat
    return flat[: max_chars - 1].rstrip() + "…"


def _serialize_note(note: Note) -> dict[str, Any]:
    """Serialise a note hit as a snippet, not as its body.

    A search over a real ledger returns megabytes of decisions; the caller only
    needs to recognise the hit and then read the full text from
    ``project://<slug>/notes``.
    """

    flat = " ".join(note.content.split())
    data: dict[str, Any] = {
        "note_id": note.id,
        "kind": note.kind.value,
        "snippet": snippet(note.content),
        "created_at": note.created_at.isoformat(),
    }
    if note.work_item_id:
        data["work_item_id"] = note.work_item_id
    if len(flat) > SNIPPET_CHARS:
        data["truncated"] = True
    return data


async def add_note(
    project_slug: str,
    content: str | None = None,
    work_item_id: str | None = None,
    kind: str = "comment",
    author: str = "mcp-client",
    notes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Append one note or a batch; bodies travel as snippets, not as text.

    ``notes`` is the bulk form — ``[{content, kind?, work_item_id?}]`` — and
    answers ``{notes: [{note_id, kind}], count, failed}``. A handoff with five
    decisions costs one call, not five; a bad entry reports its own error and
    leaves the rest written.
    """

    if notes is not None:
        if not notes:
            raise ValueError("notes is empty: pass at least one note or use content")
        return await _add_notes(project_slug, notes, author=author)
    if content is None:
        raise ValueError("pass content or notes")
    try:
        note_kind = NoteKind(kind)
    except ValueError as exc:
        raise ValueError(f"unknown note kind: {kind}") from exc
    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        item_id = work_item_id
        if work_item_id is not None:
            item = await resolve_item(session, work_item_id)
            if item is None:
                raise ValueError(f"work item '{work_item_id}' not found")
            item_id = item.id
        note = await repo_add_note(
            session,
            project_id=project.id,
            content=content,
            work_item_id=item_id,
            kind=note_kind,
            author=author,
        )
        await session.commit()
        return _serialize_note(note)


async def _add_notes(
    project_slug: str, notes: list[dict[str, Any]], *, author: str
) -> dict[str, Any]:
    """Append many notes, each in its own savepoint; report per note."""

    if len(notes) > MAX_BATCH_ITEMS:
        raise ValueError(f"too many notes: {len(notes)} (max {MAX_BATCH_ITEMS} per call)")
    results: list[dict[str, Any]] = []
    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        for entry in notes:
            if not isinstance(entry, dict):
                raise ValueError("each note must be a mapping of content, kind and work_item_id")
            text = entry.get("content")
            if not isinstance(text, str) or not text.strip():
                results.append({"error": "each note needs content"})
                continue
            try:
                note_kind = NoteKind(str(entry.get("kind") or "comment"))
            except ValueError as exc:
                results.append({"error": str(exc)})
                continue
            try:
                async with session.begin_nested():
                    target = entry.get("work_item_id")
                    if target is not None:
                        item = await resolve_item(session, str(target))
                        if item is None:
                            raise ValueError(f"work item '{target}' not found")
                        target = item.id
                    note = await repo_add_note(
                        session,
                        project_id=project.id,
                        content=text,
                        work_item_id=target,
                        kind=note_kind,
                        author=author,
                    )
            except ValueError as exc:
                results.append({"error": str(exc)})
                continue
            results.append({"note_id": note.id, "kind": note.kind.value})
        await session.commit()
    return {
        "notes": results,
        "count": len(results),
        "failed": sum(1 for record in results if "error" in record),
    }


async def search_notes(
    project_slug: str,
    query: str,
    kind: str | None = None,
    work_item_id: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search note content by substring; snippets, not bodies.

    The reply carries short snippets, not note bodies: a query over a real
    ledger otherwise returns tens of kilobytes of prose. The full text of a
    project's notebook is the ``project://<slug>/notes`` resource.
    """

    note_kind: NoteKind | None = None
    if kind:
        try:
            note_kind = NoteKind(kind)
        except ValueError as exc:
            raise ValueError(f"unknown note kind: {kind}") from exc
    if limit < 1:
        raise ValueError("limit must be >= 1")
    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        notes = await repo_search_notes(
            session,
            project.id,
            query,
            work_item_id=work_item_id,
            kind=note_kind,
            limit=limit + 1,
        )
        truncated = len(notes) > limit
        return {
            "project": project.slug,
            "notes": [_serialize_note(note) for note in notes[:limit]],
            "count": min(len(notes), limit),
            "truncated": truncated,
            "links": {"notebook": f"project://{project.slug}/notes"},
        }


def _doc_type(value: str) -> DocType:
    try:
        return DocType(value)
    except ValueError as exc:
        raise ValueError(f"unknown document type: {value}") from exc


def _serialize_document(document: Document, *, include_content: bool) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": document.id,
        "project_id": document.project_id,
        "type": document.type.value,
        "slug": document.slug,
        "title": document.title,
        "version": document.version,
        "status": document.status,
        "created_at": document.created_at.isoformat(),
    }
    if include_content:
        data["content"] = document.content
    return data


async def upsert_document(
    project_slug: str,
    type: str,
    slug: str,
    title: str,
    content: str,
) -> dict[str, Any]:
    """Create or version-bump a project document (spec/adr/runbook/readme/design)."""

    doc_type = _doc_type(type)
    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        result = await upsert_document_service(
            session,
            project_id=project.id,
            doc_type=doc_type,
            slug=slug,
            title=title,
            content=content,
        )
        await session.commit()
        payload = _serialize_document(result.document, include_content=False)
        payload["project"] = project.slug
        payload["created"] = result.created
        return payload


async def get_document(project_slug: str, type: str, slug: str) -> dict[str, Any]:
    """Return a single document with its full content."""

    doc_type = _doc_type(type)
    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        document = await repo_get_document(session, project.id, doc_type, slug)
        if document is None:
            raise ValueError(f"document '{type}/{slug}' not found")
        return _serialize_document(document, include_content=True)


async def list_documents(project_slug: str, type: str | None = None) -> list[dict[str, Any]]:
    """List active documents for a project."""

    doc_type = _doc_type(type) if type else None
    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        documents = await repo_list_documents(session, project.id, doc_type=doc_type)
        return [_serialize_document(document, include_content=False) for document in documents]


def _serialize_template(template: TaskTemplate) -> dict[str, Any]:
    return {
        "id": template.id,
        "name": template.name,
        "type": template.type,
        "project_id": template.project_id,
    }


async def list_templates(project_slug: str | None = None) -> list[dict[str, Any]]:
    """List global and project-scoped templates."""

    async with session_scope() as session:
        project_id: str | None = None
        if project_slug:
            project = await get_project_by_slug(session, project_slug)
            if project is None:
                raise ValueError(f"project '{project_slug}' not found")
            project_id = project.id
        templates = await repo_list_templates(session, project_id=project_id)
        return [_serialize_template(template) for template in templates]


async def apply_template(
    project_slug: str,
    template_name: str,
    title: str | None = None,
    variables: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create a work item from a stored markdown template."""

    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        template = await repo_get_template(session, template_name, project_id=project.id)
        if template is None:
            raise ValueError(f"template '{template_name}' not found")
        item = await apply_template_service(
            session,
            project=project,
            template=template,
            title=title,
            variables=variables,
        )
        await session.commit()
        return {"id": item.id, "status": item.status.value, "created": True, "title": item.title}


async def import_templates(
    paths: list[str] | None = None,
    project_slug: str | None = None,
) -> dict[str, Any]:
    """Import markdown templates from disk into the template store."""

    async with session_scope() as session:
        project_id: str | None = None
        if project_slug:
            project = await get_project_by_slug(session, project_slug)
            if project is None:
                raise ValueError(f"project '{project_slug}' not found")
            project_id = project.id
        roots = (
            [Path(path).expanduser() for path in paths] if paths else list(DEFAULT_TEMPLATE_SOURCES)
        )
        report = await import_templates_service(session, source_roots=roots, project_id=project_id)
        await session.commit()
        return report.to_dict()


def _serialize_agent(agent: Agent) -> dict[str, Any]:
    return {
        "id": agent.id,
        "name": agent.name,
        "kind": agent.kind,
        "role": agent.role.value,
        "meta": agent.meta or {},
    }


def _serialize_claim(
    claim: Claim,
    item: WorkItem | None = None,
    agent: Agent | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": claim.id,
        "work_item_id": claim.work_item_id,
        "agent_id": claim.agent_id,
        "acquired_at": claim.acquired_at.isoformat(),
        "expires_at": claim.expires_at.isoformat(),
        "released_at": claim.released_at.isoformat() if claim.released_at else None,
    }
    if item is not None:
        data["item"] = {
            "id": item.id,
            "title": item.title,
            "status": item.status.value,
            "project_id": item.project_id,
        }
    if agent is not None:
        data["agent"] = _serialize_agent(agent)
    return data


async def register_agent(
    name: str,
    kind: str = "mcp-client",
    role: str = "agent",
) -> dict[str, Any]:
    """Register (or return) an agent that can hold claim leases."""

    try:
        role_enum = AgentRole(role)
    except ValueError as exc:
        raise ValueError(f"unknown role: {role}") from exc
    async with session_scope() as session:
        agent = await repo_get_or_create_agent(session, name=name, kind=kind, role=role_enum)
        await session.commit()
        return _serialize_agent(agent)


async def claim_task(
    item_id: str, agent_name: str, ttl_minutes: int | None = None
) -> dict[str, Any]:
    """Acquire a TTL lease on a work item (renews if already held)."""

    async with session_scope() as session:
        try:
            result = await acquire_claim_service(
                session,
                item_id=item_id,
                agent_name=agent_name,
                ttl_minutes=ttl_minutes,
            )
            await session.commit()
        except ClaimError as exc:
            raise ValueError(str(exc)) from exc
        return {
            **_serialize_claim(result.claim, result.item, result.agent),
            "renewed": result.renewed,
        }


async def renew_claim(
    item_id: str, agent_name: str, ttl_minutes: int | None = None
) -> dict[str, Any]:
    """Renew an existing claim lease held by the agent."""

    return await claim_task(item_id, agent_name, ttl_minutes)


async def release_task(item_id: str, agent_name: str) -> dict[str, Any]:
    """Release the agent's active leases on a work item."""

    async with session_scope() as session:
        released = await release_claim_service(session, item_id=item_id, agent_name=agent_name)
        await session.commit()
        return {"item_id": item_id, "agent": agent_name, "released": released}


async def list_claims(project_slug: str | None = None) -> list[dict[str, Any]]:
    """List active (unexpired, unreleased) claim leases."""

    async with session_scope() as session:
        project_id: str | None = None
        if project_slug:
            project = await get_project_by_slug(session, project_slug)
            if project is None:
                raise ValueError(f"project '{project_slug}' not found")
            project_id = project.id
        claims = await repo_list_active_claims(session, project_id=project_id)
        result: list[dict[str, Any]] = []
        for claim in claims:
            item = await get_item(session, claim.work_item_id)
            agent = await session.get(Agent, claim.agent_id)
            result.append(_serialize_claim(claim, item, agent))
        return result


async def list_tasks(
    project_slug: str,
    status: str | None = None,
    limit: int = 20,
    offset: int = 0,
    fields: list[str] | None = None,
    include_meta: bool = False,
    include_requirements: bool = False,
    full: bool = False,
) -> dict[str, Any]:
    """One page: id, title, status, priority. fields= adds more.

    A reply is a page, not the backlog: ``limit`` defaults to 20 and
    ``next_offset`` says where the next page starts. Items carry the fields a
    queue needs; ``fields``, ``include_meta`` and ``full`` widen the shape.
    Requirements are hidden unless ``include_requirements`` is set.
    """

    status_enum: WorkStatus | None = None
    if status:
        try:
            status_enum = WorkStatus(status)
        except ValueError as exc:
            raise ValueError(f"unknown status: {status}") from exc
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    _check_fields(fields)
    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        # One extra row tells us whether another page exists.
        items = await repo_list_items(
            session,
            project.id,
            status=status_enum,
            limit=limit + 1,
            offset=offset,
            include_requirements=include_requirements,
        )
        truncated = len(items) > limit
        page = items[:limit]
        return {
            "project": project.slug,
            "items": [
                serialize_item(item, fields=fields, include_meta=include_meta, full=full)
                for item in page
            ],
            "count": len(page),
            "offset": offset,
            "next_offset": offset + len(page) if truncated else None,
            "truncated": truncated,
        }


async def project_summary(project_slug: str, top: int = 5) -> dict[str, Any]:
    """One kilobyte of project state: counters, queue leaders, the next item.

    This is the "where are we" call. ``project_status`` stays the EVM view and
    ``list_tasks`` the paged listing; both cost an order of magnitude more.
    """

    if top < 0:
        raise ValueError("top must be >= 0")
    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        rows = (
            await session.execute(
                select(WorkItem.status, func.count())
                .where(
                    WorkItem.project_id == project.id,
                    WorkItem.archived_at.is_(None),
                    WorkItem.type != WorkItemType.requirement,
                )
                .group_by(WorkItem.status)
            )
        ).all()
        counts = {status.value: count for status, count in rows}
        leaders = await repo_list_items(session, project.id, limit=top) if top else []
        upcoming = await next_item(session, project.id)
        return {
            "project": project.slug,
            "counts": counts,
            "total": sum(counts.values()),
            "next": _queue_row(upcoming) if upcoming else None,
            "top": [_queue_row(item) for item in leaders],
            "links": {"backlog": f"project://{project.slug}/backlog"},
        }


async def register_projects(
    root: str | None = None,
    max_depth: int = 2,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Discover project directories with task sources and register them."""

    async with session_scope() as session:
        base = Path(root).expanduser() if root else get_settings().repositories_root
        try:
            report = await register_projects_service(
                session, base, max_depth=max_depth, dry_run=dry_run
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        payload = report.to_dict()
        payload["root"] = str(base)
        payload["dry_run"] = dry_run
        return payload


async def sync_projects(
    root: str | None = None,
    max_depth: int = 3,
    dry_run: bool = False,
    archive_missing: bool = False,
    archive_duplicates: bool = False,
    moves: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Align the project registry with the folders on disk.

    Identity is the resolved root path, so a known path never creates a second
    slug. ``moves`` re-points a slug at a new checkout and keeps its work items;
    archiving is soft and refuses to hide data.
    """

    async with session_scope() as session:
        base = Path(root).expanduser() if root else get_settings().repositories_root
        try:
            report = await sync_projects_service(
                session,
                base,
                max_depth=max_depth,
                dry_run=dry_run,
                moves=moves,
                archive_missing=archive_missing,
                archive_duplicates=archive_duplicates,
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        payload = report.to_dict()
        payload["root"] = str(base)
        payload["dry_run"] = dry_run
        return payload


async def project_audit(
    root: str | None = None,
    max_depth: int = 3,
) -> dict[str, Any]:
    """Report stale roots, duplicate registrations and uncovered directories."""

    async with session_scope() as session:
        base = Path(root).expanduser() if root else get_settings().repositories_root
        try:
            report = await audit_projects_service(session, base, max_depth=max_depth)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return report.to_dict()


async def move_project(
    slug: str,
    root: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Re-point a project at a new checkout; the slug and the work items stay."""

    async with session_scope() as session:
        return await move_project_service(session, slug, root, dry_run=dry_run)


async def archive_project(
    slug: str,
    force: bool = False,
    restore: bool = False,
) -> dict[str, Any]:
    """Soft-archive (or restore) a project; data-bearing projects need force."""

    async with session_scope() as session:
        return await archive_project_service(session, slug, force=force, restore=restore)


async def import_all_backlogs(
    dry_run: bool = False,
    skip_backup: bool = False,
    project_slugs: list[str] | None = None,
    include_notes: bool = False,
) -> dict[str, Any]:
    """Import backlogs for every registered project (or a subset)."""

    async with session_scope() as session:
        projects = await repo_list_projects(session)
        if project_slugs:
            wanted = set(project_slugs)
            known = {project.slug for project in projects}
            missing = wanted - known
            if missing:
                raise ValueError(f"projects not found: {', '.join(sorted(missing))}")
            projects = [project for project in projects if project.slug in wanted]
        report = await import_all_service(
            session,
            projects,
            dry_run=dry_run,
            skip_backup=skip_backup,
            include_notes=include_notes,
        )
        payload = report.to_dict()
        payload["dry_run"] = dry_run
        payload["project_count"] = len(projects)
        return payload


async def import_notes(
    project_slugs: list[str] | None = None,
    dry_run: bool = False,
    skip_backup: bool = False,
    include_memory: bool = True,
) -> dict[str, Any]:
    """Import ledgers/notes for registered projects and the global memory."""

    async with session_scope() as session:
        projects = await repo_list_projects(session)
        if project_slugs:
            wanted = set(project_slugs)
            known = {project.slug for project in projects}
            missing = wanted - known
            if missing:
                raise ValueError(f"projects not found: {', '.join(sorted(missing))}")
            projects = [project for project in projects if project.slug in wanted]
        payload = await import_all_notes_service(
            session,
            projects,
            include_memory=include_memory,
            dry_run=dry_run,
            skip_backup=skip_backup,
        )
        payload["project_count"] = len(projects)
        return payload


async def export_notes(
    project_slug: str | None = None,
    kind: str | None = None,
    ledger_type: str | None = None,
    since: str | None = None,
    output_format: str = "markdown",
    limit: int = 500,
) -> dict[str, Any]:
    """Export a notes digest (markdown or JSON) for writing posts."""

    async with session_scope() as session:
        text = await export_notes_service(
            session,
            project_slug=project_slug,
            kind=kind,
            ledger_type=ledger_type,
            since=since,
            output_format=output_format,
            limit=limit,
        )
        return {
            "format": output_format,
            "filters": {
                "project": project_slug,
                "kind": kind,
                "ledger_type": ledger_type,
                "since": since,
            },
            "content": text,
        }


# ---------------------------------------------------------------------------
# Agent economics (M11)
# ---------------------------------------------------------------------------


async def economics_report(
    project_slug: str | None = None,
    group_by: str = "model",
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Money view of the agent usage, grouped by model/agent/task/project."""

    async with session_scope() as session:
        return await economics_report_service(
            session,
            project_slug=project_slug,
            group_by=group_by,
            since=_parse_dt(since),
        )


async def economics_summary(project_slug: str) -> dict[str, Any]:
    """Totals, human baseline, savings, ROI and the money-scale EVM."""

    async with session_scope() as session:
        return await economics_summary_service(session, project_slug=project_slug)


async def cost_series(
    project_slug: str | None = None,
    bucket: str = "day",
    since: str | None = None,
) -> dict[str, Any]:
    """Burn-rate series of the agent spend (day/week/month buckets)."""

    async with session_scope() as session:
        return await cost_series_service(
            session,
            project_slug=project_slug,
            bucket=bucket,
            since=_parse_dt(since),
        )


async def list_prices(model: str | None = None) -> list[dict[str, Any]]:
    """Known model prices (database first, then the bundled price list)."""

    async with session_scope() as session:
        db_patterns = {
            row.pattern for row in (await session.execute(select(ModelPrice))).scalars().all()
        }
        specs = await load_price_specs(session)
    if model:
        needle = model.strip().lower()
        specs = [spec for spec in specs if needle in spec.pattern.lower()]
    return [
        {**spec.to_dict(), "source": "db" if spec.pattern in db_patterns else "yaml"}
        for spec in specs
    ]


async def sync_prices(dry_run: bool = True) -> dict[str, Any]:
    """Apply the declarative price list to the database (dry run by default)."""

    from taskhub.prices import load_prices

    async with session_scope() as session:
        specs = load_prices().to_specs()
        report = await sync_prices_service(session, specs, dry_run=dry_run)
        if not dry_run:
            await session.commit()
    payload = report.to_dict()
    payload["dry_run"] = dry_run
    return payload


async def set_model_price(
    pattern: str,
    input_usd_per_mtok: float = 0.0,
    output_usd_per_mtok: float = 0.0,
    cache_read_usd_per_mtok: float = 0.0,
    cache_write_usd_per_mtok: float = 0.0,
    provider: str | None = None,
    currency: str = "USD",
    valid_from: str | None = None,
    valid_to: str | None = None,
) -> dict[str, Any]:
    """Create or update the price of a model pattern (never deletes)."""

    start = _parse_dt(valid_from)
    end = _parse_dt(valid_to)
    async with session_scope() as session:
        result = await set_price_service(
            session,
            pattern=pattern,
            input_usd_per_mtok=input_usd_per_mtok,
            output_usd_per_mtok=output_usd_per_mtok,
            cache_read_usd_per_mtok=cache_read_usd_per_mtok,
            cache_write_usd_per_mtok=cache_write_usd_per_mtok,
            provider=provider,
            currency=currency,
            valid_from=start,
            valid_to=end,
        )
        await session.commit()
        return {
            "pattern": result.price.pattern,
            "created": result.created,
            "source": "db",
            **result.price.to_spec().to_dict(),
        }


async def close_model_price(pattern: str, valid_from: str) -> dict[str, Any]:
    """Close a price by setting its end date; the row is kept."""

    start = _parse_dt(valid_from)
    if start is None:
        raise ValueError("valid_from is required to close a price")
    async with session_scope() as session:
        row = await close_price_service(session, pattern=pattern, valid_from=start)
        await session.commit()
        return {
            "pattern": row.pattern,
            "closed": True,
            "source": "db",
            **row.to_spec().to_dict(),
        }


async def set_project_economics(
    project_slug: str,
    human_rate_usd_per_hour: float | None = None,
    error_cost_usd: float | None = None,
    supervision_cost_usd: float | None = None,
    subscriptions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Set project money rates and flat subscriptions."""

    async with session_scope() as session:
        project = await get_project_by_slug(session, project_slug)
        if project is None:
            raise ValueError(f"project '{project_slug}' not found")
        rates = await set_project_rates_service(
            session,
            project,
            human_rate_usd_per_hour=human_rate_usd_per_hour,
            error_cost_usd=error_cost_usd,
            supervision_cost_usd=supervision_cost_usd,
            subscriptions=subscriptions,
        )
        await add_audit_note(
            session,
            project_id=project.id,
            content=f"economics rates updated: {rates}",
            meta={"tool": "set_project_economics", "rates": rates},
        )
        await session.commit()
        return {
            "project": project.slug,
            "human_rate_usd_per_hour": rates.get("human_rate_usd_per_hour"),
            "error_cost_usd": rates.get("error_cost_usd"),
            "supervision_cost_usd": rates.get("supervision_cost_usd"),
            "subscriptions": rates.get("subscriptions", []),
        }


async def portfolio_summary() -> dict[str, Any]:
    """Summarise the whole portfolio: projects, items and statuses."""

    async with session_scope() as session:
        return await portfolio_summary_service(session)
