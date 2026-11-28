"""Tests for the M3 backlog importer."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import Dependency, WorkItem, WorkStatus
from taskhub.repo.projects import create_project
from taskhub.repo.work_items import add_dependency
from taskhub.services.backlog_importer import (
    discover_sources,
    import_backlog,
    parse_ai_task_file,
    parse_backlog_table,
    parse_path,
    parse_task_sections,
)

AI_TASK = """# TASK-MEDIUM-002: Add Docker non-root user

**Priority:** MEDIUM
**Status:** TODO

## RICE
- Reach: 2
- Impact: 2
- Confidence: 90%
- Effort: 1 story point
- **Score: 3.6**

## Tags
docker, security

## Problem
Docker images should run as non-root.

## Acceptance Criteria
- [ ] Add non-root user
"""

DONE_TASK = """# TASK-DONE-001: Finished thing

## Problem
Already done.
"""

FRONTMATTER_TASK = """---
id: F4.33
phase: F4
title: API security regression suite
priority: P1
effort: 16
unit: hours
rice:
  R: 100
  I: 3
  C: 0.9
  score: 16.88
depends_on: [TASK-MEDIUM-002]
tags: [security, backend]
status: in-progress
---

## Acceptance Criteria
- [ ] Suite passes
"""

SHARED_INFRA = """# Backlog

### **P0: Base**

#### **SI-1: First contract**
- **Описание**: First task
- **Статус**: ✅ Завершено
- **Effort**: 2 story points
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _seed_project(tmp_path: Path) -> None:
    _write(tmp_path / "ai" / "tasks" / "backlog" / "TASK-MEDIUM-002.md", AI_TASK)
    _write(tmp_path / "ai" / "tasks" / "done" / "TASK-DONE-001.md", DONE_TASK)
    _write(tmp_path / "docs" / "backlog" / "f4-33.md", FRONTMATTER_TASK)
    _write(tmp_path / "tasks" / "BACKLOG.md", SHARED_INFRA)


async def test_import_all_formats(session: AsyncSession, tmp_path: Path) -> None:
    _seed_project(tmp_path)
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    report = await import_backlog(session, project, skip_backup=True)

    assert report.created == 4
    assert report.errors == []
    items = list(
        (await session.execute(select(WorkItem).where(WorkItem.project_id == project.id)))
        .scalars()
        .all()
    )
    by_external = {item.meta["external_id"]: item for item in items}
    assert by_external["TASK-MEDIUM-002"].priority == 2
    assert by_external["TASK-MEDIUM-002"].estimate_hours == 8.0
    assert by_external["TASK-MEDIUM-002"].meta["rice"]["C"] == 0.9
    assert by_external["TASK-MEDIUM-002"].status is WorkStatus.backlog
    assert by_external["TASK-DONE-001"].status is WorkStatus.done
    assert by_external["F4.33"].status is WorkStatus.in_progress
    assert by_external["F4.33"].priority == 1
    assert by_external["F4.33"].estimate_hours == 16.0
    assert by_external["SI-1"].status is WorkStatus.done
    assert by_external["SI-1"].priority == 0
    assert by_external["SI-1"].estimate_hours == 16.0

    dependencies = list((await session.execute(select(Dependency))).scalars().all())
    assert len(dependencies) == 1
    assert dependencies[0].from_id == by_external["TASK-MEDIUM-002"].id
    assert dependencies[0].to_id == by_external["F4.33"].id


async def test_import_is_idempotent(session: AsyncSession, tmp_path: Path) -> None:
    _write(tmp_path / "ai" / "tasks" / "backlog" / "TASK-MEDIUM-002.md", AI_TASK)
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    first = await import_backlog(session, project, skip_backup=True)
    second = await import_backlog(session, project, skip_backup=True)

    assert first.created == 1
    assert second.created == 0
    assert second.updated + second.skipped == 1
    items = list(
        (await session.execute(select(WorkItem).where(WorkItem.project_id == project.id)))
        .scalars()
        .all()
    )
    assert len(items) == 1


async def test_dry_run_does_not_write(session: AsyncSession, tmp_path: Path) -> None:
    _write(tmp_path / "ai" / "tasks" / "backlog" / "TASK-MEDIUM-002.md", AI_TASK)
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    report = await import_backlog(session, project, dry_run=True, skip_backup=True)

    assert report.created == 1
    items = list((await session.execute(select(WorkItem))).scalars().all())
    assert items == []


EMOJI_TASK = """# 🎯 RAG-ARCH-1: Интеграция RAG

**Статус:** \u0412 процессе
**Приоритет:** Высокий (RICE 0.92)

## 📊 RICE оценка

- **Reach**: 3 (агент)
- **Impact**: 5
- **Confidence**: 0.8 (80%)
- **Effort**: 13 story points
- **RICE Score**: (3 \u00d7 5 \u00d7 0.8) / 13 = **0.92**

## Критерии завершения

- [ ] RAG работает
"""


def test_parse_ai_task_file_handles_ru_and_emoji(tmp_path: Path) -> None:
    path = tmp_path / "rag.md"
    path.write_text(EMOJI_TASK, encoding="utf-8")

    task = parse_ai_task_file(path)

    assert task is not None
    assert task.external_id == "RAG-ARCH-1"
    assert task.title == "Интеграция RAG"
    assert task.status is WorkStatus.in_progress
    assert task.priority == 1
    assert task.estimate_hours == 104.0
    assert task.rice == {"R": 3.0, "I": 5.0, "C": 0.8, "score": 0.92}
    assert task.acceptance_criteria is not None
    assert "RAG работает" in task.acceptance_criteria


README_TASKS = """# Demo project

Some intro.

## Roadmap
- [ ] T-100: Wire the API
- [x] Set up CI
- Plain bullet task

## Usage
- unrelated example
"""

TABLE_BACKLOG = """# Бэклог

| ID | Задача | P | SP | Dep |
|----|--------|---|----|-----|
| F1.1 | Настроить репозиторий | P0 | 3 | — |
| F1.2 | Создать каталог | P1 | 8 | F1.1 |
"""


def test_parse_readme_task_sections(tmp_path: Path) -> None:
    path = tmp_path / "README.md"
    path.write_text(README_TASKS, encoding="utf-8")

    tasks = parse_task_sections(path)

    by_title = {task.title: task for task in tasks}
    assert by_title["Wire the API"].external_id == "T-100"
    assert by_title["Set up CI"].status is WorkStatus.done
    assert "Plain bullet task" in by_title
    assert all("unrelated example" not in task.title for task in tasks)


def test_parse_backlog_table(tmp_path: Path) -> None:
    path = tmp_path / "BACKLOG.md"
    path.write_text(TABLE_BACKLOG, encoding="utf-8")

    tasks = {task.external_id: task for task in parse_backlog_table(path)}

    assert set(tasks) == {"F1.1", "F1.2"}
    assert tasks["F1.1"].priority == 0
    assert tasks["F1.1"].estimate_hours == 24.0
    assert tasks["F1.2"].depends_on == ["F1.1"]


def test_parse_path_routes_readme_and_backlog(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(README_TASKS, encoding="utf-8")
    backlog = tmp_path / "BACKLOG.md"
    backlog.write_text(TABLE_BACKLOG, encoding="utf-8")

    assert len(parse_path(readme)) >= 3
    assert len(parse_path(backlog)) == 2


def test_discover_sources_includes_readme_analysis_and_backlog(tmp_path: Path) -> None:
    _write(tmp_path / "README.md", README_TASKS)
    _write(tmp_path / "BACKLOG.md", TABLE_BACKLOG)
    _write(tmp_path / "ai" / "analysis" / "roadmap.md", "## Roadmap\n- [ ] R-1: Ship")
    _write(tmp_path / "docs" / "TASKS.md", "## Tasks\n- [ ] Do it")

    names = {path.name for path in discover_sources(tmp_path)}

    assert {"README.md", "BACKLOG.md", "roadmap.md", "TASKS.md"} <= names


def test_status_completed_maps_to_done() -> None:
    """COMPLETED (books ticket status) maps to WorkStatus.done (regression)."""
    from taskhub.services.backlog_importer import _status_from

    assert _status_from("COMPLETED") is WorkStatus.done
    assert _status_from("completed") is WorkStatus.done
    assert _status_from("COMPLETE") is WorkStatus.done
    assert _status_from("DONE") is WorkStatus.done


def test_itsf_ai_tasks_export_is_parseable(tmp_path: Path) -> None:
    """`export-taskhub --format ai-tasks` must be readable by the ai/tasks parser.

    The two repositories share only a file contract, so the consumer pins it:
    a change in the exporter that stops round-tripping fails here, not in a
    downstream project.
    """
    path = tmp_path / "T-1.md"
    path.write_text(
        "# T-1: API заметок\n\n"
        "- **Status**: backlog\n"
        "- **Priority**: P1\n"
        "- **Depends on**: T-0\n\n"
        "## Problem\n\n"
        "Закрывает: FR-1. WBS: WBS-1.1.\n\n"
        "## Критерии приёмки\n\n"
        "- [ ] unit tests\n"
        "- [ ] code review\n\n"
        "## RICE\n\n"
        "- Effort: 16 h\n",
        encoding="utf-8",
    )

    task = parse_ai_task_file(path)

    assert task is not None
    assert task.external_id == "T-1"
    assert task.title == "API заметок"
    assert task.status is WorkStatus.backlog
    assert task.priority == 1
    assert task.depends_on == ["T-0"]
    assert task.estimate_hours == 16.0
    assert "unit tests" in (task.acceptance_criteria or "")
    assert "Закрывает: FR-1" in (task.description or "")


RUN_001_TASK = """---
id: "itsf:auto-001:T-6"
title: "T-6: Валидаторы и autonomy gate"
type: task
status: done
meta:
  run_id: "auto-001"
---
"""

RUN_002_TASK = """---
id: "itsf:auto-002:T-16"
title: "T-16: Ответы в сетке"
type: task
status: backlog
meta:
  run_id: "auto-002"
  prerequisites: ["itsf:auto-001:T-6"]
---
"""

RUN_002_TASK_ORPHAN = """---
id: "itsf:auto-002:T-17"
title: "T-17: LLM-экстрактор"
type: task
status: backlog
meta:
  run_id: "auto-002"
  prerequisites: ["itsf:auto-001:T-99"]
---
"""


def _seed_incremental(tmp_path: Path, second: str = RUN_002_TASK) -> None:
    _write(tmp_path / "docs" / "backlog" / "itsf-auto-001" / "T-6.md", RUN_001_TASK)
    _write(tmp_path / "docs" / "backlog" / "itsf-auto-002" / "T-16.md", second)


async def test_import_links_cross_run_prerequisite(session: AsyncSession, tmp_path: Path) -> None:
    """Предпосылка из другого прогона становится ребром вместо тишины.

    Инкрементальный план опирается на уже принятый прогон: задача T-16 из
    run-002 должна получить `blocked_by` на T-6 из run-001, иначе граф врёт —
    работа выглядит самодостаточной, хотя ждёт чужой результат.
    """

    _seed_incremental(tmp_path)
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    report = await import_backlog(session, project, skip_backup=True)

    items = list(
        (await session.execute(select(WorkItem).where(WorkItem.project_id == project.id)))
        .scalars()
        .all()
    )
    by_external = {item.meta["external_id"]: item for item in items}
    edges = list((await session.execute(select(Dependency))).scalars().all())

    assert report.warnings == []
    assert len(edges) == 1
    assert edges[0].from_id == by_external["itsf:auto-001:T-6"].id
    assert edges[0].to_id == by_external["itsf:auto-002:T-16"].id
    assert edges[0].source == "itsf-import"


async def test_import_warns_on_unresolved_prerequisite(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Нерезолвленная предпосылка — предупреждение вместо молчаливого пропуска."""

    _seed_incremental(tmp_path, RUN_002_TASK_ORPHAN)
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    report = await import_backlog(session, project, skip_backup=True)

    edges = list((await session.execute(select(Dependency))).scalars().all())
    assert edges == []
    assert any("itsf:auto-001:T-99" in warning for warning in report.warnings)


async def test_import_reports_archived_prerequisite(session: AsyncSession, tmp_path: Path) -> None:
    """Архивная предпосылка невидима, поэтому обязателен warning: связывать наугад нельзя.

    Файл run-001 убираем из каталога: иначе импорт «оживит» узел по M29 (файл —
    источник правды, задача вернулась в работу), и проверять будет нечего.
    """

    _seed_incremental(tmp_path)
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()
    await import_backlog(session, project, skip_backup=True)

    items = list(
        (await session.execute(select(WorkItem).where(WorkItem.project_id == project.id)))
        .scalars()
        .all()
    )
    blocker = next(item for item in items if item.meta["external_id"] == "itsf:auto-001:T-6")
    blocker.status = WorkStatus.archived
    blocker.archived_at = datetime.now(UTC).replace(tzinfo=None)
    (tmp_path / "docs" / "backlog" / "itsf-auto-001" / "T-6.md").unlink()
    await session.commit()

    report = await import_backlog(session, project, skip_backup=True)

    assert any("itsf:auto-001:T-6" in warning for warning in report.warnings)
    edges = list((await session.execute(select(Dependency))).scalars().all())
    assert all(edge.to_id != blocker.id for edge in edges)


async def test_import_does_not_duplicate_prerequisite_edge(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Повторный импорт не плодит рёбра: иначе граф растёт при каждом прогоне."""

    _seed_incremental(tmp_path)
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    await import_backlog(session, project, skip_backup=True)
    await import_backlog(session, project, skip_backup=True)

    edges = list((await session.execute(select(Dependency))).scalars().all())
    assert len(edges) == 1


STATUS_TIMESTAMP_TASK = """---
id: TS-1
title: Timestamped task
priority: P0
effort: 4
unit: hours
status: {status}
---

## Problem

Timestamp probe.
"""


def _status_file(tmp_path: Path, status: str) -> Path:
    path = tmp_path / "docs" / "backlog" / "ts-1.md"
    _write(path, STATUS_TIMESTAMP_TASK.format(status=status))
    return path


async def _ts_item(session: AsyncSession) -> WorkItem:
    items = list((await session.execute(select(WorkItem))).scalars().all())
    return next(item for item in items if item.meta.get("external_id") == "TS-1")


async def test_import_stamps_workflow_timestamps(session: AsyncSession, tmp_path: Path) -> None:
    """A status applied from the file must look like a gates transition.

    Without this, imported ``done``/``review`` items keep ``done_at`` and
    ``started_at`` NULL and every cycle/lead-time metric silently skips them.
    """

    _status_file(tmp_path, "done")
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    await import_backlog(session, project, skip_backup=True)

    item = await _ts_item(session)
    assert item.status is WorkStatus.done
    assert item.done_at is not None


async def test_import_stamps_started_at_for_review(session: AsyncSession, tmp_path: Path) -> None:
    _status_file(tmp_path, "review")
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    await import_backlog(session, project, skip_backup=True)

    item = await _ts_item(session)
    assert item.status is WorkStatus.review
    assert item.started_at is not None


async def test_import_stamps_archived_at(session: AsyncSession, tmp_path: Path) -> None:
    """M29: `archived` without `archived_at` is a broken archive."""

    _status_file(tmp_path, "archived")
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    await import_backlog(session, project, skip_backup=True)

    item = await _ts_item(session)
    assert item.status is WorkStatus.archived
    assert item.archived_at is not None


async def test_reimport_clears_done_at_when_file_reopens(
    session: AsyncSession, tmp_path: Path
) -> None:
    path = _status_file(tmp_path, "done")
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    await import_backlog(session, project, skip_backup=True)
    item = await _ts_item(session)
    assert item.done_at is not None

    _write(path, STATUS_TIMESTAMP_TASK.format(status="backlog"))
    await import_backlog(session, project, skip_backup=True)

    item = await _ts_item(session)
    assert item.status is WorkStatus.backlog
    assert item.done_at is None


async def test_reimport_keeps_done_at(session: AsyncSession, tmp_path: Path) -> None:
    """A repeated import must not move the completion time forward."""

    _status_file(tmp_path, "done")
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()

    await import_backlog(session, project, skip_backup=True)
    item = await _ts_item(session)
    done_at = item.done_at
    await session.commit()

    await import_backlog(session, project, skip_backup=True)

    item = await _ts_item(session)
    assert item.done_at == done_at


async def test_reimport_keeps_manual_edge(session: AsyncSession, tmp_path: Path) -> None:
    """A manual edge survives a re-import: the importer owns only its own edges.

    Needed to repair a graph by hand — a superseded prerequisite no longer holds
    its dependent, and the next plan import must not delete the replacement edge.
    """

    _seed_incremental(tmp_path, RUN_002_TASK_ORPHAN)
    project = await create_project(session, slug="demo", name="Demo", root_path=str(tmp_path))
    await session.commit()
    await import_backlog(session, project, skip_backup=True)

    items = list(
        (await session.execute(select(WorkItem).where(WorkItem.project_id == project.id)))
        .scalars()
        .all()
    )
    by_external = {item.meta["external_id"]: item for item in items}
    blocker = by_external["itsf:auto-001:T-6"]
    blocked = by_external["itsf:auto-002:T-17"]
    edge = await add_dependency(session, from_id=blocker.id, to_id=blocked.id)
    await session.commit()

    await import_backlog(session, project, skip_backup=True)

    edges = list((await session.execute(select(Dependency))).scalars().all())
    assert [stored.id for stored in edges] == [edge.id]
    assert edges[0].source == "manual"
