"""ITSF plan import: requirements as graph nodes (L2).

A requirement (BR/FR/NFR/UC) is imported as ``WorkItemType.requirement``: it is
a graph node, but not executable work. These tests pin the contract:

* the frontmatter parser keeps ``type``/``parent``/``meta``/``relates_to``;
* the importer links requirements to their parent and tasks to requirements;
* re-import reconciles links instead of piling them up;
* requirements never reach the work queues, metrics or claims.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import (
    DEPENDENCY_SOURCE_IMPORT,
    DEPENDENCY_SOURCE_MANUAL,
    Dependency,
    DependencyType,
    Note,
    NoteKind,
    WorkItem,
    WorkItemType,
    WorkStatus,
)
from taskhub.repo.projects import create_project
from taskhub.repo.work_items import add_dependency, create_item, list_items, next_item
from taskhub.services.backlog_importer import import_backlog, parse_path
from taskhub.services.claims import ClaimError, acquire_claim
from taskhub.services.collect import import_all
from taskhub.services.evaluation import evaluate_project
from taskhub.services.gates import FlowError, change_status
from taskhub.services.portfolio import portfolio_summary
from taskhub.services.runs import supersede_run

BR = """---
id: itsf:run1:BR-1
title: "BR-1: Заработать на мемах"
type: requirement
status: backlog
meta:
  requirement_kind: BR
  requirement_status: draft
  requirement_text: "Заработать на мемах"
  run_id: run1
tags: [itsf, run1]
---

## Проблема
Бизнес-цель прогона.
"""

FR = """---
id: itsf:run1:FR-1
title: "FR-1: Редактирование текста"
type: requirement
parent: itsf:run1:BR-1
status: backlog
acceptance_criteria:
  - AC-1: текст сохраняется
meta:
  requirement_kind: FR
  requirement_status: draft
  requirement_text: "Редактирование текста каждой фазы"
  requirement_refs: [FR-1]
  acceptance_criteria_refs: [AC-1]
  run_id: run1
tags: [itsf, run1]
---

## Проблема
Требование из functional-requirements.md.
"""

TASK = """---
id: itsf:run1:T-1
title: "T-1: API редактирования"
type: task
parent: itsf:run1:T-0
status: todo
priority: P1
effort: 16
unit: hours
depends_on: [itsf:run1:T-0]
relates_to: [itsf:run1:FR-1]
meta:
  requirement_refs: [FR-1, BR-1]
  wbs_ref: WBS-1.1
  story_points: 5
  buffer_percent: 20
  is_critical_path: true
  owner: tech lead
  run_id: run1
tags: [itsf, run1]
---

## Проблема
Задача плана PM.
"""

TASK_ZERO = """---
id: itsf:run1:T-0
title: "T-0: Схема данных"
type: subtask
status: backlog
effort: 4
unit: hours
meta:
  run_id: run1
---
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _plan_dir(tmp_path: Path) -> Path:
    return tmp_path / "docs" / "backlog" / "itsf-run1"


def _seed(tmp_path: Path) -> None:
    directory = _plan_dir(tmp_path)
    _write(directory / "BR-1.md", BR)
    _write(directory / "FR-1.md", FR)
    _write(directory / "T-0.md", TASK_ZERO)
    _write(directory / "T-1.md", TASK)


def _seed_run(tmp_path: Path, run_id: str, supersedes: tuple[str, ...] = ()) -> Path:
    """Write the same four nodes under another run id, optionally declaring a takeover."""

    directory = tmp_path / "docs" / "backlog" / f"itsf-{run_id}"
    declaration = ""
    if supersedes:
        declaration = "  supersedes: [" + ", ".join(supersedes) + "]\n"
    for name, text in (("BR-1.md", BR), ("FR-1.md", FR), ("T-0.md", TASK_ZERO), ("T-1.md", TASK)):
        body = text.replace("run1", run_id)
        if declaration:
            body = body.replace(f"  run_id: {run_id}\n", f"  run_id: {run_id}\n{declaration}")
        _write(directory / name, body)
    return directory


async def _items(session: AsyncSession, project_id: str) -> dict[str, WorkItem]:
    rows = list(
        (await session.execute(select(WorkItem).where(WorkItem.project_id == project_id)))
        .scalars()
        .all()
    )
    return {item.meta["external_id"]: item for item in rows}


async def _project(session: AsyncSession, tmp_path: Path):
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()
    return project


def test_parse_frontmatter_keeps_requirement_fields(tmp_path: Path) -> None:
    """The parser must not drop type/parent/meta/relates_to or the AC key."""
    _seed(tmp_path)

    parsed = {task.external_id: task for task in parse_path(_plan_dir(tmp_path))}

    task = parsed["itsf:run1:T-1"]
    assert task.type is WorkItemType.task
    assert task.parent_external_id == "itsf:run1:T-0"
    assert task.relates_to == ["itsf:run1:FR-1"]
    assert task.meta["story_points"] == 5
    assert task.meta["requirement_refs"] == ["FR-1", "BR-1"]
    assert task.depends_on == ["itsf:run1:T-0"]

    requirement = parsed["itsf:run1:FR-1"]
    assert requirement.type is WorkItemType.requirement
    assert requirement.parent_external_id == "itsf:run1:BR-1"
    assert requirement.acceptance_criteria == "- [ ] AC-1: текст сохраняется"

    assert parsed["itsf:run1:T-0"].type is WorkItemType.subtask


def test_parse_path_recurses_into_run_directories(tmp_path: Path) -> None:
    """`import-backlog --path docs/backlog` sees every run subdirectory."""
    _seed(tmp_path)
    _seed_run(tmp_path, "run2")

    parsed = parse_path(tmp_path / "docs" / "backlog")

    assert len(parsed) == 8
    assert {task.meta["run_id"] for task in parsed} == {"run1", "run2"}


def test_description_is_the_body_after_frontmatter(tmp_path: Path) -> None:
    """One file per task: the description must be the body, not the whole file."""
    _seed(tmp_path)

    parsed = {task.external_id: task for task in parse_path(_plan_dir(tmp_path))}

    description = parsed["itsf:run1:T-1"].description or ""
    assert "Задача плана PM" in description
    assert "id: itsf:run1:T-1" not in description


async def test_import_links_parent_and_relates(session: AsyncSession, tmp_path: Path) -> None:
    """FR hangs under BR, the task relates to FR, and meta survives the import."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)

    report = await import_backlog(session, project, skip_backup=True)
    await session.commit()

    assert report.errors == []
    items = await _items(session, project.id)
    br, fr, task = items["itsf:run1:BR-1"], items["itsf:run1:FR-1"], items["itsf:run1:T-1"]

    assert fr.type is WorkItemType.requirement
    assert fr.parent_id == br.id
    assert fr.acceptance_criteria == "- [ ] AC-1: текст сохраняется"
    assert fr.meta["requirement_kind"] == "FR"

    assert task.type is WorkItemType.task
    assert task.parent_id == items["itsf:run1:T-0"].id
    assert task.meta["story_points"] == 5
    assert task.meta["requirement_refs"] == ["FR-1", "BR-1"]

    edges = list((await session.execute(select(Dependency))).scalars().all())
    blocked = [
        (edge.from_id, edge.to_id) for edge in edges if edge.type is DependencyType.blocked_by
    ]
    relates = [(edge.from_id, edge.to_id) for edge in edges if edge.type is DependencyType.relates]
    assert (items["itsf:run1:T-0"].id, task.id) in blocked
    assert (task.id, fr.id) in relates


async def test_reimport_is_idempotent_for_links(session: AsyncSession, tmp_path: Path) -> None:
    """A second import updates items but never duplicates parents or edges."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)

    first = await import_backlog(session, project, skip_backup=True)
    second = await import_backlog(session, project, skip_backup=True)
    await session.commit()

    assert first.created == 4
    assert second.created == 0
    edges = list((await session.execute(select(Dependency))).scalars().all())
    assert len(edges) == 2
    items = await _items(session, project.id)
    assert len(items) == 4


async def test_stale_dependency_removed_on_reimport(session: AsyncSession, tmp_path: Path) -> None:
    """Links removed from the plan must disappear from the graph."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)

    _write(_plan_dir(tmp_path) / "T-1.md", TASK.replace("depends_on: [itsf:run1:T-0]\n", ""))
    await import_backlog(session, project, skip_backup=True)
    await session.commit()

    items = await _items(session, project.id)
    edges = list((await session.execute(select(Dependency))).scalars().all())
    blocked = [
        edge
        for edge in edges
        if edge.type is DependencyType.blocked_by and edge.to_id == items["itsf:run1:T-1"].id
    ]
    assert blocked == []


async def test_import_sets_edge_source(session: AsyncSession, tmp_path: Path) -> None:
    """Every imported edge records where it came from.

    Without provenance a re-import cannot tell its own edges from a human's, so
    it has to choose between keeping stale links and deleting hand-made ones.
    """
    _seed(tmp_path)
    project = await _project(session, tmp_path)

    await import_backlog(session, project, skip_backup=True)
    await session.commit()

    edges = list((await session.execute(select(Dependency))).scalars().all())
    assert edges
    assert {edge.source for edge in edges} == {DEPENDENCY_SOURCE_IMPORT}


async def test_manual_edge_survives_reimport(session: AsyncSession, tmp_path: Path) -> None:
    """A link a human added must not be swept away by the next import."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)
    await session.commit()
    items = await _items(session, project.id)

    await add_dependency(
        session,
        from_id=items["itsf:run1:T-0"].id,
        to_id=items["itsf:run1:FR-1"].id,
        type=DependencyType.relates,
    )
    await session.commit()

    await import_backlog(session, project, skip_backup=True)
    await session.commit()

    edges = list((await session.execute(select(Dependency))).scalars().all())
    manual = [edge for edge in edges if edge.source == DEPENDENCY_SOURCE_MANUAL]
    assert [(edge.from_id, edge.to_id) for edge in manual] == [
        (items["itsf:run1:T-0"].id, items["itsf:run1:FR-1"].id)
    ]


async def test_legacy_edge_without_source_survives_reimport(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Edges made before provenance existed cannot be attributed.

    Deleting an unprovable row is worse than keeping one stale edge: the row may
    be a human's only record of the link.
    """
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)
    await session.commit()
    items = await _items(session, project.id)

    session.add(
        Dependency(
            from_id=items["itsf:run1:T-0"].id,
            to_id=items["itsf:run1:BR-1"].id,
            type=DependencyType.relates,
        )
    )
    await session.commit()

    await import_backlog(session, project, skip_backup=True)
    await session.commit()

    edges = list((await session.execute(select(Dependency))).scalars().all())
    legacy = [(edge.from_id, edge.to_id) for edge in edges if edge.source is None]
    assert legacy == [(items["itsf:run1:T-0"].id, items["itsf:run1:BR-1"].id)]


async def test_orphan_parent_is_reported(session: AsyncSession, tmp_path: Path) -> None:
    """A missing parent must be loud, not silently dropped."""
    _write(_plan_dir(tmp_path) / "FR-1.md", FR.replace("itsf:run1:BR-1", "itsf:run1:BR-9"))
    project = await _project(session, tmp_path)

    report = await import_backlog(session, project, skip_backup=True)
    await session.commit()

    assert any("parent" in error and "not found" in error for error in report.errors)
    items = await _items(session, project.id)
    assert items["itsf:run1:FR-1"].parent_id is None


async def test_dependency_cycle_is_reported(session: AsyncSession, tmp_path: Path) -> None:
    """A blocked_by cycle would freeze the plan; it must be reported."""
    directory = _plan_dir(tmp_path)
    _write(
        directory / "A.md",
        TASK.replace("T-1", "T-A")
        .replace("T-0", "T-B")
        .replace("relates_to: [itsf:run1:FR-1]\n", ""),
    )
    _write(
        directory / "B.md",
        TASK.replace("T-1", "T-B")
        .replace("T-0", "T-A")
        .replace("relates_to: [itsf:run1:FR-1]\n", ""),
    )
    project = await _project(session, tmp_path)

    report = await import_backlog(session, project, skip_backup=True)
    await session.commit()

    assert any("cycle" in error for error in report.errors)
    items = await _items(session, project.id)
    assert len(items) == 2


async def test_next_item_skips_requirements_and_epics(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Reference nodes and containers are never offered as the next action."""
    project = await _project(session, tmp_path)
    await create_item(
        session,
        project_id=project.id,
        title="BR-1",
        type=WorkItemType.requirement,
        priority=0,
    )
    await create_item(
        session, project_id=project.id, title="Epic", type=WorkItemType.epic, priority=0
    )
    task = await create_item(session, project_id=project.id, title="Task", priority=3)
    await session.commit()

    picked = await next_item(session, project.id)

    assert picked is not None
    assert picked.id == task.id


async def test_list_items_hides_requirements_by_default(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Work lists hide requirements; the flag opens them on demand."""
    project = await _project(session, tmp_path)
    await create_item(session, project_id=project.id, title="FR-1", type=WorkItemType.requirement)
    await create_item(session, project_id=project.id, title="Task")
    await session.commit()

    visible = await list_items(session, project.id)
    everything = await list_items(session, project.id, include_requirements=True)

    assert [item.title for item in visible] == ["Task"]
    assert {item.title for item in everything} == {"FR-1", "Task"}


async def test_requirement_is_not_claimable(session: AsyncSession, tmp_path: Path) -> None:
    """A requirement is reference data: nobody holds a lease on it."""
    project = await _project(session, tmp_path)
    requirement = await create_item(
        session, project_id=project.id, title="FR-1", type=WorkItemType.requirement
    )
    await session.commit()

    with pytest.raises(ClaimError):
        await acquire_claim(session, item_id=requirement.id, agent_name="agent-1")


async def test_change_status_rejects_requirements(session: AsyncSession, tmp_path: Path) -> None:
    """Status changes are for executable work; requirements are edited upstream."""
    project = await _project(session, tmp_path)
    requirement = await create_item(
        session, project_id=project.id, title="FR-1", type=WorkItemType.requirement
    )
    await session.commit()

    with pytest.raises(FlowError):
        await change_status(session, requirement.id, "ready", actor="human")


async def test_evaluation_excludes_requirements(session: AsyncSession, tmp_path: Path) -> None:
    """Requirements do not change EVM, budget or prioritisation."""
    project = await _project(session, tmp_path)
    await create_item(
        session,
        project_id=project.id,
        title="FR-1",
        type=WorkItemType.requirement,
        estimate_hours=100.0,
    )
    await create_item(session, project_id=project.id, title="Task", estimate_hours=8.0)
    await session.commit()

    evaluation = await evaluate_project(session, project, n_iterations=50, random_seed=42)

    assert evaluation["items"]["total"] == 1
    assert evaluation["progress"]["budget_at_completion_hours"] == 8.0
    assert evaluation["requirements"]["total"] == 1
    assert evaluation["requirements"]["coverage"]["uncovered"] == 1


async def test_evaluation_reports_requirement_coverage(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Coverage is derived from relates edges, not stored twice."""
    project = await _project(session, tmp_path)
    requirement = await create_item(
        session, project_id=project.id, title="FR-1", type=WorkItemType.requirement
    )
    task = await create_item(session, project_id=project.id, title="Task", estimate_hours=8.0)
    session.add(Dependency(from_id=task.id, to_id=requirement.id, type=DependencyType.relates))
    await session.commit()

    evaluation = await evaluate_project(session, project, n_iterations=50, random_seed=42)

    coverage = evaluation["requirements"]["coverage"]
    assert coverage["covered"] == 1
    assert coverage["covered_open"] == 1
    assert coverage["covered_done"] == 0
    assert coverage["uncovered"] == 0

    task.status = WorkStatus.done
    task.done_at = task.created_at
    await session.commit()

    evaluation = await evaluate_project(session, project, n_iterations=50, random_seed=42)
    assert evaluation["requirements"]["coverage"]["covered_done"] == 1


async def test_portfolio_reports_requirements_separately(
    session: AsyncSession, tmp_path: Path
) -> None:
    """The portfolio counter must not mix reference nodes into work items."""
    project = await _project(session, tmp_path)
    await create_item(session, project_id=project.id, title="FR-1", type=WorkItemType.requirement)
    await create_item(session, project_id=project.id, title="Task")
    await session.commit()

    summary = await portfolio_summary(session)

    assert summary["items"] == 1
    assert summary["requirements"] == 1


async def test_supersede_archives_previous_run(session: AsyncSession, tmp_path: Path) -> None:
    """A declared takeover archives the whole old run: requirements and work."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)

    _seed_run(tmp_path, "run2", supersedes=("run1",))
    report = await import_backlog(session, project, skip_backup=True)
    await session.commit()

    assert report.superseded == 4
    items = list((await session.execute(select(WorkItem))).scalars().all())
    old = [item for item in items if item.meta.get("run_id") == "run1"]
    new = [item for item in items if item.meta.get("run_id") == "run2"]
    assert len(old) == 4 and len(new) == 4
    for item in old:
        assert item.status is WorkStatus.archived
        assert item.archived_at is not None
    assert all(item.archived_at is None for item in new)


async def test_reimport_of_superseded_run_does_not_resurrect(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Stale files stay on disk; the importer must not bring them back."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)
    _seed_run(tmp_path, "run2", supersedes=("run1",))
    await import_backlog(session, project, skip_backup=True)
    await session.commit()

    report = await import_backlog(session, project, skip_backup=True)
    await session.commit()

    assert report.skipped_superseded == 4
    assert report.superseded == 0
    items = list((await session.execute(select(WorkItem))).scalars().all())
    old = [item for item in items if item.meta.get("run_id") == "run1"]
    assert all(item.status is WorkStatus.archived for item in old)
    assert all(item.archived_at is not None for item in old)


async def test_without_declaration_old_run_stays_visible(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Silence is not a takeover: a second run alone archives nothing."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)

    _seed_run(tmp_path, "run2")
    report = await import_backlog(session, project, skip_backup=True)
    await session.commit()

    assert report.superseded == 0
    assert report.skipped_superseded == 0
    archived = list(
        (await session.execute(select(WorkItem).where(WorkItem.archived_at.is_not(None))))
        .scalars()
        .all()
    )
    assert archived == []


async def test_supersede_run_dry_run_reports_without_writing(
    session: AsyncSession, tmp_path: Path
) -> None:
    """`supersede-run --dry-run` lists the nodes and changes nothing."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)

    preview = await supersede_run(session, project.id, "run1", by_run="run2", dry_run=True)
    assert len(preview) == 4
    assert all(item.status is not WorkStatus.archived for item in preview)

    archived = await supersede_run(session, project.id, "run1", by_run="run2")
    await session.commit()
    assert len(archived) == 4
    notes = list(
        (
            await session.execute(
                select(Note).where(
                    Note.work_item_id == archived[0].id, Note.kind == NoteKind.decision
                )
            )
        )
        .scalars()
        .all()
    )
    assert notes and notes[0].meta["superseded_by"] == "run2"


async def test_evaluation_counts_only_current_run(session: AsyncSession, tmp_path: Path) -> None:
    """The superseded run keeps its history; the numbers follow the new run."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)
    _seed_run(tmp_path, "run2", supersedes=("run1",))
    await import_backlog(session, project, skip_backup=True)
    await session.commit()

    evaluation = await evaluate_project(session, project, n_iterations=50, random_seed=42)

    assert evaluation["requirements"]["total"] == 2
    assert evaluation["progress"]["budget_at_completion_hours"] == 20.0
    assert evaluation["items"]["total"] == 2


async def test_portfolio_requirements_excludes_archived(
    session: AsyncSession, tmp_path: Path
) -> None:
    """A replaced run is history, not a live portfolio count."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)
    _seed_run(tmp_path, "run2", supersedes=("run1",))
    await import_backlog(session, project, skip_backup=True)
    await session.commit()

    summary = await portfolio_summary(session)

    assert summary["requirements"] == 2
    assert summary["items"] == 2


async def test_file_return_unarchives_item(session: AsyncSession, tmp_path: Path) -> None:
    """The file is the source of truth: an import without a takeover revives a node."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    await import_backlog(session, project, skip_backup=True)
    await supersede_run(session, project.id, "run1", by_run="run2")
    await session.commit()

    report = await import_backlog(
        session, project, source_path=_plan_dir(tmp_path), skip_backup=True
    )
    await session.commit()

    items = await _items(session, project.id)
    assert report.skipped_superseded == 0
    assert items["itsf:run1:FR-1"].archived_at is None
    assert items["itsf:run1:FR-1"].status is WorkStatus.backlog


async def test_import_all_surfaces_the_takeover_counts(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Bulk import reports the takeover, so it is never a silent side effect."""
    _seed(tmp_path)
    project = await _project(session, tmp_path)
    first = await import_all(session, [project], skip_backup=True)

    _seed_run(tmp_path, "run2", supersedes=("run1",))
    second = await import_all(session, [project], skip_backup=True)
    third = await import_all(session, [project], skip_backup=True)

    assert first.totals["superseded"] == 0
    assert second.totals["superseded"] == 4
    assert third.totals["skipped_superseded"] == 4
