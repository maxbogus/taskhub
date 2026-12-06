"""Payload budgets: an agent pays for every byte the server sends back.

The MCP SDK answers a ``dict``-returning tool with **two** copies of the same
data (``content`` as pretty-printed per-item JSON blocks and
``structuredContent`` as the raw dict), keeps ``None`` keys and the whole
``meta`` blob, and defaults to 100 rows. A real 100-item project therefore
cost 190 KB per ``list_tasks`` call — roughly four times what the same list is
worth.

These tests are the stop valve. They assert the **shape and size** of a reply,
not its content, so they fail when the payload drifts back to the fat form:

* one compact JSON block, no indentation, no ``\\uXXXX`` escapes, no ``null``;
* a projection of the useful fields, ``meta`` only on request;
* paged reads (``limit``/``offset``/``truncated``) with a small default;
* small acks from the write tools;
* snippets instead of note bodies;
* a bounded ``tools/list`` (charged to every session's system prompt).

Budgets are ~2x the measured value on purpose: they catch a regression, they
do not pin a byte count.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from taskhub.db import dispose_engine, init_db, session_scope
from taskhub.mcp import server, tools
from taskhub.models import NoteKind, WorkItemType, WorkStatus
from taskhub.repo.notes import add_note
from taskhub.repo.projects import create_project, get_project_by_slug
from taskhub.repo.work_items import create_item
from tests.mcp_helpers import tool_bytes, tool_data, tool_text

#: Budgets in bytes. Twice the measured value, see the module docs.
BUDGET_LIST_BYTES = 6 * 1024
BUDGET_SUMMARY_BYTES = 2 * 1024
BUDGET_ACK_BYTES = 400
BUDGET_NOTES_BYTES = 8 * 1024
BUDGET_PROJECTS_BYTES = 5 * 1024
BUDGET_TASK_BYTES = 1 * 1024
BUDGET_FIND_BYTES = 512
BUDGET_TOOLS_BYTES = 17 * 1024

#: Default projection of a listed item: what a queue actually needs.
LISTED_FIELDS = {
    "id",
    "title",
    "status",
    "priority",
}

#: Default projection of a single task: the metadata, not the prose.
TASK_FIELDS = {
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
    "has",
    "links",
}

#: A longer description is a paragraph the caller pays for on every call.
MAX_DESCRIPTION_CHARS = 140

#: What a single-task read always carries, even when the row is mostly empty.
TASK_REQUIRED = {"id", "type", "title", "status", "priority", "has", "links"}

NOTE_BODY = "Postgres миграция: " + ("подробности решения. " * 230)  # ~5 KB

#: A Cyrillic title: the reply must stay UTF-8, not ``\uXXXX`` escapes.
CYRILLIC_TITLE = "T-{number}: задача с кириллицей — тире и «ёлочки»"  # noqa: RUF001


async def _seed(project_count: int, item_count: int, note_count: int) -> None:
    """Fill a throwaway database with the sample projects, items and notes."""

    async with session_scope() as session:
        for index in range(project_count):
            slug = "big" if index == 0 else f"filler-{index}"
            project = await create_project(
                session,
                slug=slug,
                name=f"Project {index}",
                root_path=f"/home/example/Repositories/domain/{slug}-checkout-with-a-long-path",
            )
            if index > 0:
                continue
            for number in range(item_count):
                await create_item(
                    session,
                    project_id=project.id,
                    title=CYRILLIC_TITLE.format(number=number),
                    priority=number % 5,
                    estimate_hours=float(number % 8) if number % 2 else None,
                    required_skill="python" if number % 3 else None,
                    external_ref=f"docs/backlog/run-001/T-{number}.md",
                    meta={
                        "external_id": f"TH-{number:03d}",
                        "tags": ["backend", "queue"],
                        "source": "backlog_importer",
                        "rice": {"R": 100, "I": 3, "C": 0.8},
                    },
                    order_index=float(number),
                )
            for number in range(note_count):
                await add_note(
                    session,
                    project_id=project.id,
                    content=f"{NOTE_BODY} #{number}",
                    kind=NoteKind.decision,
                )
        await session.commit()


@pytest_asyncio.fixture
async def big_project(tmp_path: Path, monkeypatch) -> AsyncIterator[str]:
    """A project with 100 open items and 30 long notes."""

    db_file = tmp_path / "payload.db"
    monkeypatch.setenv("TASKHUB_DB_URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.delenv("TASKHUB_MCP_STRUCTURED", raising=False)
    await dispose_engine()
    await init_db()
    await _seed(project_count=1, item_count=100, note_count=30)
    yield "big"
    await dispose_engine()


@pytest_asyncio.fixture
async def many_projects(tmp_path: Path, monkeypatch) -> AsyncIterator[None]:
    """A hundred registered projects with long root paths."""

    db_file = tmp_path / "payload-projects.db"
    monkeypatch.setenv("TASKHUB_DB_URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.delenv("TASKHUB_MCP_STRUCTURED", raising=False)
    await dispose_engine()
    await init_db()
    await _seed(project_count=100, item_count=0, note_count=0)
    yield None
    await dispose_engine()


async def _call(tool: str, arguments: dict[str, Any]) -> Any:
    """Call a tool exactly like a client would."""

    return await server.mcp.call_tool(tool, arguments)


def _size(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str).encode())


async def test_list_tasks_payload_budget(big_project: str) -> None:
    """A default page of a 100-item project must stay small."""

    result = await _call("list_tasks", {"project_slug": big_project})
    payload = tool_data(result)

    assert tool_bytes(result) <= BUDGET_LIST_BYTES
    assert payload["count"] == 20
    assert payload["truncated"] is True
    assert payload["next_offset"] == 20


async def test_list_tasks_is_one_compact_json_block(big_project: str) -> None:
    """No pretty-printing, no per-item blocks, no escaped Unicode."""

    result = await _call("list_tasks", {"project_slug": big_project})
    text = tool_text(result)

    assert len(result.content) == 1
    assert "\n" not in text, "the reply must be a single compact line"
    assert "\\u" not in text, "Cyrillic must travel as UTF-8, not as \\uXXXX escapes"
    assert json.loads(text)["count"] == 20


async def test_list_tasks_has_no_empty_fields(big_project: str) -> None:
    """``null`` and empty containers are noise the model does not need."""

    payload = tool_data(await _call("list_tasks", {"project_slug": big_project}))

    for item in payload["items"]:
        for key, value in item.items():
            assert value is not None, f"{key} is null"
            assert value not in ({}, []), f"{key} is empty"


async def test_list_tasks_projection_is_minimal(big_project: str) -> None:
    """A queue needs the id, the title, the status and the priority — nothing else."""

    payload = tool_data(await _call("list_tasks", {"project_slug": big_project}))

    assert payload["items"], "the fixture must produce items"
    for item in payload["items"]:
        assert set(item) == LISTED_FIELDS, f"unexpected fields: {set(item) ^ LISTED_FIELDS}"


async def test_list_tasks_fields_allowlist(big_project: str) -> None:
    """``fields`` narrows the projection; an unknown name is an error."""

    payload = tool_data(
        await _call("list_tasks", {"project_slug": big_project, "fields": ["title"]})
    )

    assert set(payload["items"][0]) == {"id", "title"}
    with pytest.raises(ValueError, match="unknown field"):
        await tools.list_tasks(big_project, fields=["title", "nope"])


async def test_list_tasks_pages_do_not_overlap(big_project: str) -> None:
    """``offset``/``limit`` walk the queue without repeating an item."""

    first = tool_data(await _call("list_tasks", {"project_slug": big_project, "limit": 10}))
    second = tool_data(
        await _call("list_tasks", {"project_slug": big_project, "limit": 10, "offset": 10})
    )
    last = tool_data(
        await _call("list_tasks", {"project_slug": big_project, "limit": 10, "offset": 90})
    )

    first_ids = {item["id"] for item in first["items"]}
    second_ids = {item["id"] for item in second["items"]}
    assert first_ids and second_ids
    assert first_ids.isdisjoint(second_ids)
    assert last["truncated"] is False
    assert last["next_offset"] is None


async def test_list_tasks_full_restores_the_old_contract(big_project: str) -> None:
    """``full=true`` keeps the pre-projection shape for existing clients."""

    payload = tool_data(
        await _call("list_tasks", {"project_slug": big_project, "limit": 1, "full": True})
    )
    item = payload["items"][0]

    assert {"project_id", "created_at", "meta", "due_at", "description"} <= set(item)
    assert item["meta"]["external_id"] == "TH-000"
    assert item["due_at"] is None, "full keeps the null keys"


async def test_meta_is_opt_in(big_project: str) -> None:
    """``include_meta`` adds the blob back for callers that need it."""

    payload = tool_data(
        await _call("list_tasks", {"project_slug": big_project, "limit": 1, "include_meta": True})
    )

    assert payload["items"][0]["meta"]["rice"] == {"R": 100, "I": 3, "C": 0.8}


async def test_project_summary_is_a_summary(big_project: str) -> None:
    """One call, two kilobytes: counters, top-5 and the next item."""

    result = await _call("project_summary", {"project_slug": big_project})
    payload = tool_data(result)

    assert tool_bytes(result) <= BUDGET_SUMMARY_BYTES
    assert payload["counts"]["backlog"] == 100
    assert len(payload["top"]) == 5
    assert payload["next"]["id"]


async def test_write_tools_answer_with_a_small_ack(big_project: str) -> None:
    """The write tools must not echo the whole item back."""

    created = await _call(
        "create_task", {"project_slug": big_project, "title": "Новая задача", "priority": 1}
    )
    created_data = tool_data(created)
    assert set(created_data) == {"id", "status", "created"}
    assert tool_bytes(created) <= BUDGET_ACK_BYTES

    updated = await _call("update_task", {"item_id": created_data["id"], "title": "Переименована"})
    updated_data = tool_data(updated)
    assert set(updated_data) == {"id", "status", "changed"}
    assert "title" in updated_data["changed"]
    assert tool_bytes(updated) <= BUDGET_ACK_BYTES


async def test_search_notes_returns_snippets(big_project: str) -> None:
    """Thirty 5 KB notes must not arrive as thirty bodies."""

    result = await _call("search_notes", {"project_slug": big_project, "query": "Postgres"})
    payload = tool_data(result)

    assert tool_bytes(result) <= BUDGET_NOTES_BYTES
    assert payload["count"] == 10
    assert payload["truncated"] is True
    for note in payload["notes"]:
        assert set(note) <= {
            "note_id",
            "kind",
            "work_item_id",
            "snippet",
            "created_at",
            "truncated",
        }
        assert len(note["snippet"]) <= 160


async def test_get_context_truncates_note_bodies(big_project: str) -> None:
    """The context call is for orientation; the body lives in a resource."""

    items = tool_data(await _call("list_tasks", {"project_slug": big_project, "limit": 1}))
    item_id = items["items"][0]["id"]
    async with session_scope() as session:
        project = await get_project_by_slug(session, big_project)
        assert project is not None
        note = await add_note(
            session, project_id=project.id, work_item_id=item_id, content=NOTE_BODY
        )
        note_id = note.id
        await session.commit()

    payload = tool_data(await _call("get_context", {"item_id": item_id}))
    note = payload["last_notes"][0]

    assert len(note["snippet"]) <= 280
    assert note["note_id"] == note_id
    assert "links" not in note, "one identical URI per note is noise"
    assert payload["links"]["doc"] == f"task://{item_id}"


async def test_list_projects_omits_paths_by_default(many_projects: None) -> None:
    """A hundred projects: slugs and counters, no names, no absolute paths."""

    result = await _call("list_projects", {})
    payload = tool_data(result)

    assert tool_bytes(result) <= BUDGET_PROJECTS_BYTES
    projects = payload["projects"]
    assert len(projects) == 100
    for project in projects:
        assert set(project) <= {"slug", "by_status"}, "the default entry carries no name"
    assert payload["count"] == 100


async def test_list_projects_full_restores_names_and_paths(many_projects: None) -> None:
    """``full=true`` is the registry view: names and roots come back."""

    payload = tool_data(await _call("list_projects", {"full": True}))
    project = payload["projects"][0]

    assert {"slug", "name", "root_path"} <= set(project)
    assert project["root_path"].startswith("/home/example/")


def _has_title_key(schema: Any) -> bool:
    """Whether a JSON schema carries pydantic's per-property ``title`` keys."""

    if isinstance(schema, dict):
        return "title" in schema or any(_has_title_key(value) for value in schema.values())
    if isinstance(schema, list):
        return any(_has_title_key(entry) for entry in schema)
    return False


async def test_tools_list_payload_budget(big_project: str) -> None:
    """``tools/list`` is charged to every session: it must stay bounded."""

    definitions = await server.mcp.list_tools()
    payload = [definition.model_dump(exclude_none=True) for definition in definitions]

    assert _size(payload) <= BUDGET_TOOLS_BYTES
    for entry in payload:
        assert not _has_title_key(entry["inputSchema"]), entry["name"]
        assert entry.get("outputSchema") is None, entry["name"]


async def test_structured_content_is_opt_in(big_project: str, monkeypatch) -> None:
    """``structuredContent`` is off by default and on by request."""

    result = await _call("list_tasks", {"project_slug": big_project})
    assert result.structuredContent is None

    monkeypatch.setenv("TASKHUB_MCP_STRUCTURED", "1")
    structured = await _call("list_tasks", {"project_slug": big_project})
    assert structured.structuredContent is not None
    assert structured.structuredContent == json.loads(tool_text(structured))


async def test_archived_and_requirements_stay_hidden(big_project: str) -> None:
    """The projection must not change which items are visible."""

    async with session_scope() as session:
        project = await get_project_by_slug(session, big_project)
        assert project is not None
        await create_item(
            session,
            project_id=project.id,
            title="FR-1: требование",
            type=WorkItemType.requirement,
        )
        archived = await create_item(
            session, project_id=project.id, title="Архивная задача", status=WorkStatus.done
        )
        archived.archived_at = datetime.now(UTC)
        await session.commit()

    payload = tool_data(await _call("list_tasks", {"project_slug": big_project, "limit": 100}))
    titles = {item["title"] for item in payload["items"]}

    assert "FR-1: требование" not in titles
    assert "Архивная задача" not in titles


async def test_tool_descriptions_are_one_line_and_markup_free() -> None:
    """A description is a label, not a docstring full of RST markup.

    The whole ``tools/list`` reply is charged to every session, and a double
    backtick tells the model nothing that a plain word does not.
    """

    definitions = await server.mcp.list_tools()

    for definition in definitions:
        description = definition.description or ""
        assert description, f"{definition.name}: empty description"
        assert "\n" not in description, f"{definition.name}: multi-line description"
        assert "`" not in description, f"{definition.name}: markup in the description"
        assert len(description) <= MAX_DESCRIPTION_CHARS, f"{definition.name}: too long"


def _null_branches(schema: Any) -> list[str]:
    """Return the paths of ``{"type": "null"}`` union members in a schema."""

    found: list[str] = []
    if isinstance(schema, dict):
        for branch in schema.get("anyOf") or []:
            if isinstance(branch, dict) and branch.get("type") == "null":
                found.append("anyOf")
        for value in schema.values():
            found.extend(_null_branches(value))
    elif isinstance(schema, list):
        for entry in schema:
            found.extend(_null_branches(entry))
    return found


async def test_input_schemas_carry_no_null_branches() -> None:
    """``anyOf: [string, null]`` is noise: omitting an argument already means null."""

    definitions = await server.mcp.list_tools()

    for definition in definitions:
        assert not _null_branches(definition.inputSchema), definition.name


async def test_get_task_returns_metadata_not_the_prose(big_project: str) -> None:
    """One task: the fields a decision needs, a flag for the text, no body."""

    created = tool_data(
        await _call(
            "create_task",
            {
                "project_slug": big_project,
                "title": "Задача с описанием",  # noqa: RUF001
                "priority": 1,
                "description": "Длинное описание решения. " * 200,
            },
        )
    )

    result = await _call("get_task", {"item_id": created["id"]})
    payload = tool_data(result)

    assert TASK_REQUIRED <= set(payload) <= TASK_FIELDS
    assert payload["has"] == {"description": True, "acceptance_criteria": False}
    assert payload["links"]["doc"] == f"task://{created['id']}"
    assert "description" not in payload, "the body is one fields= away"
    assert tool_bytes(result) <= BUDGET_TASK_BYTES


async def test_get_task_widens_on_request(big_project: str) -> None:
    """The prose and the blob arrive only when they are named."""

    created = tool_data(
        await _call(
            "create_task",
            {
                "project_slug": big_project,
                "title": "С метаданными",  # noqa: RUF001
                "priority": 2,
                "description": "Короткое описание решения.",
            },
        )
    )
    await _call("update_task", {"item_id": created["id"], "meta": {"rice": {"R": 9}}})

    payload = tool_data(
        await _call("get_task", {"item_id": created["id"], "fields": ["description", "meta"]})
    )

    assert payload["description"] == "Короткое описание решения."
    assert payload["meta"]["rice"]["R"] == 9
    # The tool raises; FastMCP would wrap it into a ToolError on the wire.
    with pytest.raises(ValueError, match="unknown field"):
        await tools.get_task(created["id"], fields=["nope"])


async def test_find_project_resolves_by_slug_name_and_path(many_projects: None) -> None:
    """A project is found by what a human calls it — not by listing the registry."""

    by_slug = await _call("find_project", {"query": "filler-42"})
    assert tool_data(by_slug)["matches"][0]["slug"] == "filler-42"
    assert tool_bytes(by_slug) <= BUDGET_FIND_BYTES

    by_name = tool_data(await _call("find_project", {"query": "project 42"}))
    assert by_name["matches"][0]["slug"] == "filler-42"

    by_path = tool_data(
        await _call(
            "find_project",
            {
                "query": (
                    "/home/example/Repositories/domain/"
                    "filler-13-checkout-with-a-long-path/docs/backlog"
                )
            },
        )
    )
    assert by_path["matches"][0]["slug"] == "filler-13"


async def test_find_project_unknown_query_is_an_empty_answer(many_projects: None) -> None:
    """No match is a normal answer, not an exception."""

    payload = tool_data(await _call("find_project", {"query": "нет-такого-проекта"}))

    assert payload == {"matches": [], "count": 0}
