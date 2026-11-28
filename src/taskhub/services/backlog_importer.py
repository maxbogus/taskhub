"""Import existing file backlogs into TaskHub (M3).

Supported sources:

* ``<project>/ai/tasks/{active,backlog,done,archive}/*.md`` — markdown with
  bold fields (``**Priority:**``, ``**Status:**``) and RICE bullets.
* ``<project>/{docs/backlog,backlog,tasks}/*.md`` — YAML frontmatter with
  ``id``, ``title``, ``priority``, ``effort``, ``rice``, ``depends_on``,
  ``tags``, ``status``, ``phase``.
* ``<project>/tasks/BACKLOG.md`` — heading-based shared-infrastructure format.

Import is idempotent: items are upserted by ``(project_id, external_ref)``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub import sources
from taskhub.models import (
    DEPENDENCY_SOURCE_IMPORT,
    Dependency,
    DependencyType,
    Project,
    WorkItem,
    WorkItemType,
    WorkStatus,
)
from taskhub.repo.work_items import create_item
from taskhub.services.backup import create_backup
from taskhub.services.runs import supersede_run

STATUS_BY_DIR = {
    "active": WorkStatus.in_progress,
    "in_progress": WorkStatus.in_progress,
    "backlog": WorkStatus.backlog,
    "ready": WorkStatus.ready,
    "review": WorkStatus.review,
    "blocked": WorkStatus.blocked,
    "done": WorkStatus.done,
    "archive": WorkStatus.archived,
    "archived": WorkStatus.archived,
}

PRIORITY_BY_LABEL = {
    "P0": 0,
    "CRITICAL": 0,
    "CRIT": 0,
    "КРИТИЧЕСКИЙ": 0,
    "КРИТ": 0,
    "P1": 1,
    "HIGH": 1,
    "ВЫСОКИЙ": 1,
    "ВЫСШИЙ": 1,
    "P2": 2,
    "MEDIUM": 2,
    "MED": 2,
    "СРЕДНИЙ": 2,
    "P3": 3,
    "LOW": 3,
    "НИЗКИЙ": 3,
    "P4": 4,
    "📊": 4,
    "🥇": 1,
    "🥈": 2,
    "🥉": 3,
}


@dataclass
class ParsedTask:
    """Normalised task extracted from a source file."""

    external_id: str
    title: str
    source_path: Path
    status: WorkStatus = WorkStatus.backlog
    priority: int = 3
    description: str | None = None
    estimate_hours: float | None = None
    rice: dict[str, float] | None = None
    depends_on: list[str] = field(default_factory=list)
    #: Cross-run prerequisites: full ids (``itsf:<run>:<id>``) of nodes that
    #: already live in another run of the same project. They are resolved
    #: against ``meta.external_id`` instead of the current import batch.
    prerequisites: list[str] = field(default_factory=list)
    #: External id of the parent node (WBS container or BR for a requirement).
    parent_external_id: str | None = None
    #: External ids this item relates to (e.g. a task → its FR/NFR nodes).
    relates_to: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    acceptance_criteria: str | None = None
    type: WorkItemType = WorkItemType.task
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class ImportReport:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    #: Nodes archived because the import declared their run replaced.
    superseded: int = 0
    #: Files skipped because their run is declared replaced by this import.
    skipped_superseded: int = 0
    errors: list[str] = field(default_factory=list)
    #: Non-fatal findings: a prerequisite that could not be resolved, a file
    #: skipped for a reason worth surfacing. Errors stop nothing; warnings are
    #: what a human must read before trusting the graph.
    warnings: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "created": self.created,
            "updated": self.updated,
            "skipped": self.skipped,
            "superseded": self.superseded,
            "skipped_superseded": self.skipped_superseded,
            "errors": self.errors,
            "warnings": self.warnings,
            "items": self.items,
        }


def parse_frontmatter_blocks(text: str) -> list[dict[str, Any]]:
    """Parse every YAML frontmatter block in a markdown file."""

    pattern = r"^---\s*\n(.*?)\n---"
    results: list[dict[str, Any]] = []
    for match in re.finditer(pattern, text, re.DOTALL | re.MULTILINE):
        try:
            data = yaml.safe_load(match.group(1))
        except yaml.YAMLError:
            continue
        if isinstance(data, dict):
            results.append(data)
    return results


def _priority_from(value: str | int | None, default: int = 3) -> int:
    if value is None:
        return default
    text = str(value).strip().upper()
    if text in PRIORITY_BY_LABEL:
        return PRIORITY_BY_LABEL[text]
    if text.isdigit():
        return max(0, min(4, int(text)))
    match = re.search(r"P([0-4])", text, re.IGNORECASE)
    if match and match.group(1).isdigit():
        return int(match.group(1))
    for label, score in PRIORITY_BY_LABEL.items():
        if label in text:
            return score
    return default


def _status_from(value: str | None, default: WorkStatus = WorkStatus.backlog) -> WorkStatus:
    text = (value or "").strip().lower()
    if not text:
        return default
    if (
        "progress" in text
        or "🔄" in text
        or "в процессе" in text
        or "в работе" in text
        or text in ("active", "in-progress", "in_progress")
    ):
        return WorkStatus.in_progress
    if (
        "done" in text
        or "completed" in text
        or text == "complete"
        or "заверш" in text
        or "выполн" in text
        or "готово" in text
        or "✅" in text
    ):
        return WorkStatus.done
    if "archive" in text or "архив" in text:
        return WorkStatus.archived
    if "block" in text or "блок" in text:
        return WorkStatus.blocked
    if "review" in text or "ревью" in text:
        return WorkStatus.review
    if "ready" in text or "готов" in text:
        return WorkStatus.ready
    if "cancel" in text or "отмен" in text:
        return WorkStatus.cancelled
    return WorkStatus.backlog


def _normalize_hours(value: Any, unit: str | None = None) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    unit_text = (unit or "").lower()
    if any(token in unit_text for token in ("story", "points", "стори")) or unit_text.strip() in (
        "sp",
        "сп",
    ):
        return round(numeric * 8.0, 4)
    if any(token in unit_text for token in ("day", "дн", "день")):
        return round(numeric * 8.0, 4)
    return round(numeric, 4)


def _section(text: str, heading: str) -> str | None:
    """Return the longest section whose heading contains ``heading``."""

    pattern = (
        rf"^#{{2,4}}\s+[^\n]*{re.escape(heading)}[^\n]*\n(.*?)"
        rf"(?=^#{{2,4}}\s+|\Z)"
    )
    best: str | None = None
    for match in re.finditer(pattern, text, re.MULTILINE | re.DOTALL | re.IGNORECASE):
        content = match.group(1).strip()
        if content and (best is None or len(content) > len(best)):
            best = content
    return best


FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "status": ("Status", "Статус"),
    "priority": ("Priority", "Приоритет"),
    "depends on": ("Depends on", "Depends", "Зависит от", "Зависимости"),
}


def _bold_field(text: str, name: str) -> str | None:
    """Read a bold markdown field, tolerating RU labels and colon placement."""

    aliases = FIELD_ALIASES.get(name.lower(), (name,))
    for alias in aliases:
        for pattern in (
            rf"\*\*{re.escape(alias)}\s*[:\uff1a]\s*\*\*\s*(.+)",
            rf"\*\*{re.escape(alias)}\*\*\s*[:\uff1a]\s*(.+)",
        ):
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).strip()
    return None


def _rice_from_mapping(data: dict[str, Any]) -> dict[str, float] | None:
    rice = data.get("rice")
    if not isinstance(rice, dict):
        return None
    result: dict[str, float] = {}
    for key in ("R", "I", "C", "score"):
        value = rice.get(key, rice.get(key.lower()))
        if value is not None:
            result[key] = float(value)
    return result or None


def _rice_from_bullets(section: str | None) -> dict[str, float] | None:
    if not section:
        return None
    result: dict[str, float] = {}
    patterns = (
        ("R", "Reach"),
        ("I", "Impact"),
        ("C", "Confidence"),
    )
    for key, label in patterns:
        match = re.search(
            rf"{label}\s*\**\s*[:=]\s*\**\s*([0-9]+(?:\.[0-9]+)?\s*%?)",
            section,
            re.IGNORECASE,
        )
        if not match:
            continue
        raw = match.group(1).replace(" ", "")
        value = float(raw.replace("%", ""))
        if key == "C" and raw.endswith("%"):
            value /= 100
        result[key] = value
    for score_pattern in (
        r"Score\s*\**\s*[:=][^\n]*?=\s*\**\s*([0-9]+(?:\.[0-9]+)?)",
        r"Score\s*\**\s*[:=][^\n]*?\*\*\s*([0-9]+(?:\.[0-9]+)?)\s*\*\*",
        r"Score\s*\**\s*[:=]\s*\**\s*([0-9]+(?:\.[0-9]+)?)",
    ):
        match = re.search(score_pattern, section, re.IGNORECASE)
        if match:
            result["score"] = float(match.group(1))
            break
    return result or None


def _effort_from_section(section: str | None) -> float | None:
    if not section:
        return None
    match = re.search(
        r"Effort\s*\**\s*[:=]\s*\**\s*([0-9]+(?:\.[0-9]+)?)\s*"
        r"([A-Za-z\u0410-\u044f ]*)",
        section,
        re.IGNORECASE,
    )
    return _normalize_hours(match.group(1), match.group(2)) if match else None


def _parse_tags(section: str | None) -> list[str]:
    if not section:
        return []
    line = section.strip().splitlines()[0]
    return [tag.strip() for tag in line.split(",") if tag.strip()]


def _split_depends(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[,;]", value) if part.strip()]
    if isinstance(value, list):
        return [str(part).strip() for part in value if str(part).strip()]
    return []


def _type_from(value: Any) -> WorkItemType:
    """Map a frontmatter ``type`` to a work item type (unknown → task)."""

    if isinstance(value, str):
        try:
            return WorkItemType(value.strip().lower())
        except ValueError:
            return WorkItemType.task
    return WorkItemType.task


def _optional_external_id(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _acceptance_criteria_from(front: dict[str, Any], text: str) -> str | None:
    """Read acceptance criteria from the frontmatter key or a markdown section."""

    raw = front.get("acceptance_criteria") or front.get("verification")
    if isinstance(raw, list):
        entries: list[str] = []
        for entry in raw:
            if isinstance(entry, dict):
                # YAML turns ``- AC-1: текст`` into ``{"AC-1": "текст"}``.
                entries.extend(f"{key}: {value}" for key, value in entry.items())
                continue
            text = str(entry).strip()
            if text:
                entries.append(text)
        if entries:
            return "\n".join(f"- [ ] {entry}" for entry in entries)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return _section(text, "Acceptance Criteria")


def _body_after_frontmatter(text: str) -> str:
    """Return the markdown body of a single-entry file (without frontmatter).

    One file per task is the ITSF export contract, so dropping only the first
    frontmatter block is enough; a multi-entry file keeps the remaining blocks
    in the body on purpose — they are a source format, not a task description.
    """

    if not text.startswith("---"):
        return text.strip()
    parts = text.split("---", 2)
    if len(parts) < 3:
        return text.strip()
    return parts[2].strip()


#: SQL columns are sized: ``WorkItem.title`` is varchar(512).
MAX_TITLE_LENGTH = 512


def _title(value: str) -> str:
    return value[:MAX_TITLE_LENGTH]


def _status_from_path(path: Path) -> WorkStatus:
    for part in reversed(path.parts):
        status = STATUS_BY_DIR.get(part.lower())
        if status is not None:
            return status
    return WorkStatus.backlog


SKIP_FILENAMES = {
    "INDEX.MD",
    "CURRENT.MD",
    "README.MD",
    "IMPLEMENTATION-PLAN.MD",
    "TASK-TEMPLATE.MD",
    "LEAN-TEMPLATE.MD",
    "DEPLOYMENT-CHECKLIST.MD",
}


def _field_value(block: str, name: str) -> str | None:
    match = re.search(rf"-\s*\*\*{re.escape(name)}\*\*:\s*(.+)", block)
    return match.group(1).strip() if match else None


def parse_ai_task_file(path: Path) -> ParsedTask | None:
    """Parse a markdown task with bold fields and RICE bullets."""

    text = path.read_text(encoding="utf-8", errors="replace")
    heading = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    if heading is None:
        return None
    title_line = heading.group(1).strip()
    external_id = path.stem
    title = title_line
    match = re.search(
        r"(?<![A-Za-z0-9])([A-Z][A-Z0-9_.-]*?)\s*[:\uff1a]\s*(.+)",
        title_line,
    )
    if match:
        external_id = match.group(1)
        title = match.group(2).strip()

    rice_section = _section(text, "RICE")
    return ParsedTask(
        external_id=external_id,
        title=title,
        source_path=path,
        status=_status_from(_bold_field(text, "Status"), _status_from_path(path)),
        priority=_priority_from(_bold_field(text, "Priority")),
        description=(
            _section(text, "Problem") or _section(text, "Проблема") or text.strip()[:20000]
        ),
        estimate_hours=_effort_from_section(rice_section),
        rice=_rice_from_bullets(rice_section),
        depends_on=_split_depends(_bold_field(text, "Depends on")),
        tags=_parse_tags(_section(text, "Tags")),
        acceptance_criteria=(
            _section(text, "Acceptance Criteria")
            or _section(text, "Критерии завершения")
            or _section(text, "Критерии приёмки")
            or _section(text, "Критерии приемки")
        ),
        meta={"format": "ai_tasks"},
    )


def parse_frontmatter_file(path: Path) -> list[ParsedTask]:
    """Parse frontmatter-based backlog files (possibly multi-entry).

    Extra keys are preserved instead of dropped:

    * ``type`` — ``task``/``subtask``/``epic``/``feature``/``requirement``;
    * ``parent`` — external id of the parent node (WBS container or BR);
    * ``relates_to`` — external ids of related nodes (a task → its FR/NFR);
    * ``meta`` — arbitrary JSON merged into ``WorkItem.meta`` (story points,
      requirement refs, run id, …);
    * ``acceptance_criteria`` — a string or a list of checklist entries.
    """

    text = path.read_text(encoding="utf-8", errors="replace")
    body = _body_after_frontmatter(text)
    tasks: list[ParsedTask] = []
    for block in parse_frontmatter_blocks(text):
        if "id" not in block:
            continue
        external_id = str(block["id"])
        raw_meta = block.get("meta")
        meta: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        meta["format"] = "frontmatter"
        meta["phase"] = block.get("phase")
        raw_tags = block.get("tags") or []
        tags = (
            [str(tag) for tag in raw_tags]
            if isinstance(raw_tags, list)
            else _split_depends(raw_tags)
        )
        tasks.append(
            ParsedTask(
                external_id=external_id,
                title=_title(str(block.get("title") or external_id)),
                source_path=path,
                status=_status_from(block.get("status"), _status_from_path(path)),
                priority=_priority_from(block.get("priority")),
                description=body[:20000] or None,
                estimate_hours=_normalize_hours(block.get("effort"), block.get("unit")),
                rice=_rice_from_mapping(block),
                depends_on=_split_depends(block.get("depends_on")),
                prerequisites=_split_depends(meta.get("prerequisites")),
                parent_external_id=_optional_external_id(block.get("parent")),
                relates_to=_split_depends(block.get("relates_to")),
                tags=tags,
                acceptance_criteria=_acceptance_criteria_from(block, text),
                type=_type_from(block.get("type")),
                meta=meta,
            )
        )
    return tasks


def parse_shared_infra_backlog(path: Path) -> list[ParsedTask]:
    """Parse the heading-based ``tasks/BACKLOG.md`` format."""

    text = path.read_text(encoding="utf-8", errors="replace")
    tasks: list[ParsedTask] = []
    sections = re.split(r"^###\s+\*\*P(\d):[^\n]*\*\*\s*$", text, flags=re.MULTILINE)
    task_pattern = re.compile(
        r"^####\s+\*\*([A-Z]+-\d+):\s*(.+?)\*\*\s*$(.*?)(?=^####\s+|^###\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    for index in range(1, len(sections), 2):
        priority = int(sections[index])
        for match in task_pattern.finditer(sections[index + 1]):
            external_id = match.group(1)
            title = match.group(2).strip()
            block = match.group(3)
            effort_match = re.search(
                r"\*\*Effort\*\*:\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z ]*)",
                block,
                re.IGNORECASE,
            )
            tasks.append(
                ParsedTask(
                    external_id=external_id,
                    title=title,
                    source_path=path,
                    status=_status_from(_field_value(block, "Статус"), WorkStatus.backlog),
                    priority=priority,
                    description=_field_value(block, "Описание"),
                    estimate_hours=(
                        _normalize_hours(effort_match.group(1), effort_match.group(2))
                        if effort_match
                        else None
                    ),
                    depends_on=_split_depends(_field_value(block, "Зависит от")),
                    acceptance_criteria=_field_value(block, "Критерии завершения"),
                    meta={"format": "shared_infra"},
                )
            )
    return tasks


_TASK_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_TASK_ID_START = re.compile(r"^([A-Z][A-Z0-9_.-]*-\d+)\s*[:\uff1a-]\s*(.+)")
_CHECKBOX = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$")
_BULLET = re.compile(r"^\s*[-*]\s+(?!\[[ xX]\])(.+?)\s*$")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.+?)\s*$")


def _heading_is_task_like(heading: str) -> bool:
    return sources.heading_is_task_like(heading)


def _split_sections(text: str) -> list[tuple[str, str]]:
    """Split markdown into ``(heading, body)`` pairs by ATX headings."""

    sections: list[tuple[str, str]] = []
    matches = list(_TASK_HEADING.finditer(text))
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append((match.group(2).strip(), text[start:end]))
    return sections


def _slug_id(text: str, index: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]
    return slug or f"item-{index}"


def parse_task_sections(path: Path) -> list[ParsedTask]:
    """Extract tasks from task-like sections of README / analysis files.

    Only headings that look like Roadmap / TODO / Backlog / Plan are
    considered; inside them checkbox items, bullets and numbered items become
    tasks. Files without such sections yield an empty list (no noise).
    """

    text = path.read_text(encoding="utf-8", errors="replace")
    tasks: list[ParsedTask] = []
    for heading, body in _split_sections(text):
        if not _heading_is_task_like(heading):
            continue
        for line in body.splitlines():
            status = WorkStatus.backlog
            content: str | None = None
            checkbox = _CHECKBOX.match(line)
            if checkbox:
                status = WorkStatus.done if checkbox.group(1).lower() == "x" else WorkStatus.backlog
                content = checkbox.group(2)
            else:
                bullet = _BULLET.match(line) or _NUMBERED.match(line)
                if bullet:
                    content = bullet.group(1)
            if not content:
                continue
            title = re.sub(r"\s+", " ", content).strip()
            if len(title) < 3:
                continue
            external_id = _slug_id(title, len(tasks) + 1)
            id_match = _TASK_ID_START.match(title)
            if id_match:
                external_id = id_match.group(1)
                title = id_match.group(2).strip()
            tasks.append(
                ParsedTask(
                    external_id=external_id,
                    title=title[:300],
                    source_path=path,
                    status=status,
                    priority=3,
                    description=title[:2000],
                    meta={"format": "task_sections", "section": heading},
                )
            )
            if len(tasks) >= 100:
                return tasks
    return tasks


def _table_is_id(value: str) -> bool:
    return value == "id" or value.startswith("id")


def _table_cell(cells: list[str], columns: dict[str, int], name: str) -> str | None:
    pos = columns.get(name)
    if pos is None or pos >= len(cells):
        return None
    value = cells[pos].strip()
    return value or None


def parse_backlog_table(path: Path) -> list[ParsedTask]:
    """Parse a markdown-table backlog (``| ID | Задача | P | SP | Dep |``)."""

    text = path.read_text(encoding="utf-8", errors="replace")
    tasks: list[ParsedTask] = []
    columns: dict[str, int] | None = None
    for line in text.splitlines():
        if not line.strip().startswith("|"):
            columns = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if columns is None:
            lowered = [cell.lower() for cell in cells]
            has_id = any(_table_is_id(cell) for cell in lowered)
            has_title = any(
                "задач" in cell or "task" in cell or "title" in cell for cell in lowered
            )
            if has_id and has_title:
                columns = {}
                for pos, name in enumerate(lowered):
                    if _table_is_id(name):
                        columns.setdefault("id", pos)
                    elif "задач" in name or "task" in name or "title" in name:
                        columns.setdefault("title", pos)
                    elif name in ("p", "приоритет", "priority"):
                        columns.setdefault("priority", pos)
                    elif name in ("sp", "effort", "оценка", "сторипоинты"):
                        columns.setdefault("effort", pos)
                    elif "dep" in name or "зависит" in name:
                        columns.setdefault("depends_on", pos)
            continue
        if all(set(cell) <= {"-", ":", " "} for cell in cells):
            continue
        if "id" not in columns or "title" not in columns:
            continue

        external_id = _table_cell(cells, columns, "id")
        title = _table_cell(cells, columns, "title")
        if not external_id or not title:
            continue
        effort = _table_cell(cells, columns, "effort")
        tasks.append(
            ParsedTask(
                external_id=external_id.strip("`[] "),
                title=title[:300],
                source_path=path,
                priority=_priority_from(_table_cell(cells, columns, "priority")),
                estimate_hours=(_normalize_hours(effort, "story points") if effort else None),
                depends_on=_split_depends(_table_cell(cells, columns, "depends_on")),
                description=title[:2000],
                meta={"format": "backlog_table"},
            )
        )
    return tasks


def parse_path(path: Path) -> list[ParsedTask]:
    """Parse a file or directory into normalised tasks.

    A directory is scanned recursively: `import-all` already walks
    ``docs/backlog/**`` (one subdirectory per ITSF run), and an explicit path
    that silently reads only the top level is a trap.
    """

    if path.is_dir():
        results: list[ParsedTask] = []
        for child in sorted(path.rglob("*.md")):
            results.extend(parse_path(child))
        return results
    if path.name == "BACKLOG.md" and path.parent.name == "tasks":
        return parse_shared_infra_backlog(path)
    if path.name.lower() == "readme.md":
        return parse_task_sections(path)
    if path.name.lower() == "backlog.md":
        return parse_backlog_table(path)
    if path.name.upper() in SKIP_FILENAMES:
        return []
    if "ai" in path.parts and "analysis" in path.parts:
        return parse_task_sections(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    if any("id" in block for block in parse_frontmatter_blocks(text)):
        return parse_frontmatter_file(path)
    task = parse_ai_task_file(path)
    return [task] if task is not None else []


def discover_task_sources(root: Path) -> list[sources.DiscoveredSource]:
    """Expand configured task sources under a project root."""

    return sources.discover_sources(root, "task")


def discover_sources(root: Path) -> list[Path]:
    """Backward-compatible list of task source paths under a project root."""

    return [item.path for item in discover_task_sources(root)]


def _explicit_task_spec() -> sources.SourceSpec:
    return sources.SourceSpec(name="explicit", kind="task", parser="auto")


def _parse_discovered(item: sources.DiscoveredSource, root: Path) -> list[ParsedTask]:
    return cast(list[ParsedTask], sources.parse_source(item.path, root, item.spec))


def _relative_ref(path: Path, root: Path, external_id: str) -> str:
    try:
        relative = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        relative = path.as_posix()
    return f"{relative}:{external_id}"


def _declared_supersedes(parsed: list[ParsedTask]) -> dict[str, str]:
    """Map a superseded run id to the run that declares the replacement.

    The declaration travels inside the artifact (``meta.supersedes`` written by
    the ITSF exporter), so the intent is visible in git and works through
    ``import-all`` without a flag. Guessing from ``meta.run_id`` alone is
    deliberately not done: importing an old run for an audit must not archive
    the current one.
    """

    declared: dict[str, str] = {}
    for task in parsed:
        raw = task.meta.get("supersedes")
        runs = [str(item).strip() for item in raw] if isinstance(raw, list) else []
        own = str(task.meta.get("run_id") or "").strip()
        for run_id in runs:
            if run_id and run_id != own:
                declared.setdefault(run_id, own)
    return declared


def _apply_fields(item: WorkItem, task: ParsedTask, root: Path, now: datetime) -> bool:
    """Update an existing item; return True when anything changed."""

    changed = False
    previous_status = item.status
    values: dict[str, Any] = {
        "title": _title(task.title),
        "description": task.description,
        "status": task.status,
        "priority": task.priority,
        "estimate_hours": task.estimate_hours,
        "acceptance_criteria": task.acceptance_criteria,
        "type": task.type,
    }
    for field_name, value in values.items():
        if getattr(item, field_name) != value:
            setattr(item, field_name, value)
            changed = True

    # The file is the source of truth: a requirement brought back into work is
    # visible again. Clearing only the status would leave a broken archive — M29
    # defines the archive as status *and* archived_at together.
    if task.status is not WorkStatus.archived and item.archived_at is not None:
        item.archived_at = None
        changed = True

    # A status is a workflow event, not just a field: keep the timestamps
    # ``gates.change_status`` would have written. Without this, imported
    # done/review items keep NULL done_at/started_at, and every cycle and
    # lead-time metric silently skips them (found on jobpilot T-13/T-14).
    if task.status is WorkStatus.done:
        if item.done_at is None:
            item.done_at = now
            changed = True
    elif task.status is WorkStatus.archived:
        # An archived finished task keeps its completion time.
        if item.archived_at is None:
            item.archived_at = now
            changed = True
    elif item.done_at is not None:
        item.done_at = None
        changed = True
    if task.status in (WorkStatus.in_progress, WorkStatus.review) and item.started_at is None:
        item.started_at = now
        changed = True

    meta = dict(item.meta or {})
    if task.status is not previous_status:
        # Import time, not the real completion time: say so instead of hiding it.
        meta["status_applied_at"] = now.isoformat()
    meta.update(
        {
            "external_id": task.external_id,
            "source": _relative_ref(task.source_path, root, task.external_id).split(":")[0],
            "tags": task.tags,
            "rice": task.rice,
        }
    )
    meta.setdefault("imported_at", now.isoformat())
    meta.update(task.meta)
    if item.meta != meta:
        item.meta = meta
        changed = True
    return changed


def _link_parents(
    parsed: list[ParsedTask],
    items: dict[str, WorkItem],
    report: ImportReport,
) -> None:
    """Attach items to their parent node; report orphans instead of guessing."""

    for task in parsed:
        item = items.get(task.external_id)
        parent_id = task.parent_external_id
        if item is None or parent_id is None:
            continue
        if parent_id == task.external_id:
            report.errors.append(f"{task.external_id}: parent points to itself")
            continue
        parent = items.get(parent_id)
        if parent is None:
            report.errors.append(f"{task.external_id}: parent '{parent_id}' not found")
            continue
        item.parent_id = parent.id


def _is_preferred(candidate: WorkItem, current: WorkItem) -> bool:
    """Pick the copy the index keeps when two nodes share ``meta.external_id``.

    Rule (M29): newest ``created_at`` wins, an exact tie breaks on the smallest
    ``external_ref`` — so the same input always resolves to the same row.
    """

    left = candidate.created_at or datetime.min
    right = current.created_at or datetime.min
    if left != right:
        return left > right
    return (candidate.external_ref or "") < (current.external_ref or "")


def _external_index(
    existing: list[WorkItem],
    imported: dict[str, WorkItem],
) -> dict[str, WorkItem]:
    """Index nodes of other runs by ``meta.external_id``.

    Used to resolve cross-run ``prerequisites``: an incremental plan depends on
    work that already lives in a previous run, so those edges cannot be looked
    up in the current import batch. Archived nodes are skipped (an archive is
    invisible by policy) and nodes of this batch are excluded — a re-import must
    link to the copy it just wrote, not to a stale one.
    """

    known = {item.id for item in imported.values()}
    index: dict[str, WorkItem] = {}
    for item in existing:
        if item.id in known or item.archived_at is not None:
            continue
        if item.status is WorkStatus.archived:
            continue
        meta = item.meta if isinstance(item.meta, dict) else {}
        external_id = str(meta.get("external_id") or "").strip()
        if not external_id:
            continue
        current = index.get(external_id)
        if current is None or _is_preferred(item, current):
            index[external_id] = item
    return index


def _desired_edges(
    parsed: list[ParsedTask],
    items: dict[str, WorkItem],
    external: dict[str, WorkItem],
) -> tuple[set[tuple[str, str]], set[tuple[str, str]], list[str]]:
    """Return ``(blocked_by, relates, unresolved_prerequisites)``.

    ``depends_on`` resolves inside the imported batch only: the plan must stay
    self-contained (``check-run`` enforces it). ``prerequisites`` point at nodes
    of other runs and resolve through ``external``; a prerequisite that resolves
    nowhere is reported instead of being dropped, because a silently missing
    edge makes an incremental plan look self-contained when it is not.
    """

    blocked: set[tuple[str, str]] = set()
    relates: set[tuple[str, str]] = set()
    unresolved: list[str] = []
    for task in parsed:
        item = items.get(task.external_id)
        if item is None:
            continue
        for dependency_id in task.depends_on:
            blocker = items.get(dependency_id)
            if blocker is None or blocker.id == item.id:
                continue
            blocked.add((blocker.id, item.id))
        for prerequisite_id in task.prerequisites:
            prerequisite = items.get(prerequisite_id) or external.get(prerequisite_id)
            if prerequisite is None:
                unresolved.append(
                    f"{task.external_id}: предпосылка '{prerequisite_id}' не найдена "
                    "в проекте (архивная или удалённая?)"
                )
                continue
            if prerequisite.id == item.id:
                continue
            blocked.add((prerequisite.id, item.id))
        for related_id in task.relates_to:
            target = items.get(related_id)
            if target is None or target.id == item.id:
                continue
            relates.add((item.id, target.id))
    return blocked, relates, unresolved


async def _sync_links(
    session: AsyncSession,
    parsed: list[ParsedTask],
    items: dict[str, WorkItem],
    external: dict[str, WorkItem],
    report: ImportReport,
) -> None:
    """Reconcile imported edges: add missing ones, drop the ones the plan dropped.

    Only edges this importer owns are reconciled. A link added by a human
    (``source == manual``) and a row without provenance (created before the
    column existed) are left alone: the file does not own them, and deleting an
    unprovable row is worse than keeping one stale edge. Deletion is
    additionally scoped to pairs where **both** endpoints came from this import.

    Cross-run prerequisites resolve through ``external``; the ones that resolve
    nowhere are reported as warnings rather than dropped.
    """

    imported_ids = {item.id for item in items.values()}
    if not imported_ids:
        return
    blocked, relates, unresolved = _desired_edges(parsed, items, external)
    report.warnings.extend(unresolved)
    existing = list(
        (await session.execute(select(Dependency).where(Dependency.to_id.in_(imported_ids))))
        .scalars()
        .all()
    )
    existing_blocked = {
        (edge.from_id, edge.to_id) for edge in existing if edge.type is DependencyType.blocked_by
    }
    existing_relates = {
        (edge.from_id, edge.to_id) for edge in existing if edge.type is DependencyType.relates
    }

    for edge in existing:
        if edge.source != DEPENDENCY_SOURCE_IMPORT:
            continue
        pair = (edge.from_id, edge.to_id)
        if edge.from_id not in imported_ids:
            continue
        stale_blocked = edge.type is DependencyType.blocked_by and pair not in blocked
        stale_relates = edge.type is DependencyType.relates and pair not in relates
        if stale_blocked or stale_relates:
            await session.delete(edge)

    for from_id, to_id in sorted(blocked - existing_blocked):
        session.add(
            Dependency(
                from_id=from_id,
                to_id=to_id,
                type=DependencyType.blocked_by,
                source=DEPENDENCY_SOURCE_IMPORT,
            )
        )
    for from_id, to_id in sorted(relates - existing_relates):
        session.add(
            Dependency(
                from_id=from_id,
                to_id=to_id,
                type=DependencyType.relates,
                source=DEPENDENCY_SOURCE_IMPORT,
            )
        )


def _report_cycles(
    parsed: list[ParsedTask],
    items: dict[str, WorkItem],
    report: ImportReport,
) -> None:
    """Report ``blocked_by`` cycles: a cyclic plan can never start."""

    names = {item.id: external_id for external_id, item in items.items()}
    edges: dict[str, set[str]] = {}
    for task in parsed:
        item = items.get(task.external_id)
        if item is None:
            continue
        for dependency_id in task.depends_on:
            blocker = items.get(dependency_id)
            if blocker is None or blocker.id == item.id:
                continue
            edges.setdefault(blocker.id, set()).add(item.id)

    state: dict[str, int] = {}
    stack: list[str] = []
    reported: set[frozenset[str]] = set()

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for target in sorted(edges.get(node, ())):
            if state.get(target, 0) == 0:
                visit(target)
            elif state.get(target) == 1 and target in stack:
                cycle = [*stack[stack.index(target) :], target]
                key = frozenset(cycle)
                if key not in reported:
                    reported.add(key)
                    path = " -> ".join(names.get(step, step) for step in cycle)
                    report.errors.append(f"cycle: {path}")
        stack.pop()
        state[node] = 2

    for node in sorted(edges):
        if state.get(node, 0) == 0:
            visit(node)


async def import_backlog(
    session: AsyncSession,
    project: Project,
    *,
    source_path: Path | None = None,
    dry_run: bool = False,
    skip_backup: bool = False,
    backup_dir: Path | None = None,
) -> ImportReport:
    """Import all discovered backlog files into a project.

    A backup is created before any write unless ``dry_run`` or
    ``skip_backup`` is set. The upsert key is ``(project_id, external_ref)``,
    so running the importer twice reports updates/skips, not duplicates.
    """

    report = ImportReport()
    root = Path(project.root_path).expanduser()
    if source_path is not None:
        discovered = [sources.DiscoveredSource(path=Path(source_path), spec=_explicit_task_spec())]
    else:
        discovered = discover_task_sources(root)

    parsed: list[ParsedTask] = []
    seen: set[tuple[str, str]] = set()
    for source_item in discovered:
        try:
            for task in _parse_discovered(source_item, root):
                key = (task.source_path.as_posix(), task.external_id)
                if key in seen:
                    continue
                seen.add(key)
                parsed.append(task)
        except Exception as exc:
            report.errors.append(f"{source_item.path}: {exc}")

    # A superseded run is skipped before the upsert: its files may still sit in
    # the scanned directory, and re-applying them would resurrect archived nodes
    # with a status from the file.
    declared = _declared_supersedes(parsed)
    if declared:
        kept = [task for task in parsed if str(task.meta.get("run_id") or "") not in declared]
        report.skipped_superseded = len(parsed) - len(kept)
        parsed = kept

    if not dry_run and not skip_backup:
        await create_backup(backup_dir=backup_dir)

    existing = list(
        (await session.execute(select(WorkItem).where(WorkItem.project_id == project.id)))
        .scalars()
        .all()
    )
    by_ref = {item.external_ref: item for item in existing if item.external_ref}
    now = datetime.now(UTC).replace(tzinfo=None)
    item_by_external_id: dict[str, WorkItem] = {}

    for task in parsed:
        if not task.title:
            report.skipped += 1
            continue
        ref = _relative_ref(task.source_path, root, task.external_id)
        item = by_ref.get(ref)
        if item is None:
            if dry_run:
                report.created += 1
                report.items.append(
                    {
                        "external_ref": ref,
                        "external_id": task.external_id,
                        "title": task.title,
                        "status": task.status.value,
                        "action": "created",
                    }
                )
                continue
            item = await create_item(
                session,
                project_id=project.id,
                title=task.title,
                type=task.type,
                description=task.description,
                priority=task.priority,
                estimate_hours=task.estimate_hours,
                acceptance_criteria=task.acceptance_criteria,
                external_ref=ref,
            )
            _apply_fields(item, task, root, now)
            by_ref[ref] = item
            report.created += 1
            action = "created"
        else:
            if _apply_fields(item, task, root, now):
                report.updated += 1
                action = "updated"
            else:
                report.skipped += 1
                action = "skipped"
        item_by_external_id[task.external_id] = item
        report.items.append(
            {
                "external_ref": ref,
                "external_id": task.external_id,
                "title": task.title,
                "status": task.status.value,
                "action": action,
            }
        )

    if not dry_run:
        await session.flush()
        _link_parents(parsed, item_by_external_id, report)
        await _sync_links(
            session,
            parsed,
            item_by_external_id,
            _external_index(existing, item_by_external_id),
            report,
        )
        _report_cycles(parsed, item_by_external_id, report)
        await session.commit()
        await _archive_superseded(session, project.id, declared, report)

    return report


async def _archive_superseded(
    session: AsyncSession,
    project_id: str,
    declared: dict[str, str],
    report: ImportReport,
) -> None:
    """Archive every node of the runs this import declared replaced."""

    if not declared:
        return
    for run_id, by_run in sorted(declared.items()):
        archived = await supersede_run(session, project_id, run_id, by_run=by_run)
        report.superseded += len(archived)
    if report.superseded:
        await session.commit()


# --------------------------------------------------------------- parsers
# Bind parser names (referenced from sources.yaml) to concrete functions.


def _parser_ai_task(path: Path, root: Path, spec: sources.SourceSpec) -> list[ParsedTask]:
    task = parse_ai_task_file(path)
    return [task] if task is not None else []


def _parser_frontmatter(path: Path, root: Path, spec: sources.SourceSpec) -> list[ParsedTask]:
    return parse_frontmatter_file(path)


def _parser_shared_infra(path: Path, root: Path, spec: sources.SourceSpec) -> list[ParsedTask]:
    return parse_shared_infra_backlog(path)


def _parser_task_sections(path: Path, root: Path, spec: sources.SourceSpec) -> list[ParsedTask]:
    return parse_task_sections(path)


def _parser_backlog_table(path: Path, root: Path, spec: sources.SourceSpec) -> list[ParsedTask]:
    return parse_backlog_table(path)


def _parser_auto(path: Path, root: Path, spec: sources.SourceSpec) -> list[ParsedTask]:
    return parse_path(path)


sources.register_parser("ai_task", _parser_ai_task)
sources.register_parser("frontmatter", _parser_frontmatter)
sources.register_parser("shared_infra", _parser_shared_infra)
sources.register_parser("task_sections", _parser_task_sections)
sources.register_parser("backlog_table", _parser_backlog_table)
sources.register_parser("auto", _parser_auto)
