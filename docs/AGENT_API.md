# Agent API — the smallest contract that works

TaskHub is driven over MCP. This page lists the calls an agent needs to start
work, finish it and keep the registry healthy; everything else is optional.

## Connect

```bash
uv run taskhub-mcp          # stdio transport (what MCP clients launch)
TASKHUB_TRANSPORT=http uv run taskhub-mcp   # streamable HTTP on 127.0.0.1:7801
uv run taskhub mcp-config   # write .mcp.json for this checkout
```

## Five calls to start

```text
find_project(query="<name>")                     → resolve a project (or get_next_item(cwd="."))
project_audit(root="~/Repositories")             → is anything stale or duplicated?
get_next_item(project_slug="<slug>")             → highest-priority available item
change_status(item_id, "in_progress", actor="agent")
add_note(project_slug="<slug>", content="...", kind="decision")
```

When the caller works inside a repository, pass the directory instead of a slug:
`get_next_item(cwd="/path/to/repo")` resolves the project by its longest
registered root, so an agent does not need to know slugs at all.
`list_projects()` is the registry map for "what exists", not a lookup: it
answers with `{slug, by_status}` and carries no names and no paths.

## Tools

| Tool | Arguments | Returns |
|---|---|---|
| `find_project` | `query`, `limit?` | `{matches: [{slug, name, score}], count}` — resolve a project by slug, human name or a directory inside the checkout; no match is an empty list, not an error |
| `list_projects` | `full?` | `{projects: [{slug, by_status}], count}` (archived and the `portfolio` pseudo-project hidden) — a discovery map; `full=true` adds `name`, `root_path` and `requirements` |
| `project_summary` | `project_slug`, `top?` | ~1.3 KB: per-status counters, the queue leaders (`id, title, status, priority`), the next item |
| `list_tasks` | `project_slug`, `status?`, `limit?`, `offset?`, `fields?`, `include_meta?`, `include_requirements?`, `full?` | one page: `{project, items, count, offset, next_offset, truncated}`; an item is `id, title, status, priority` unless `fields` widens it |
| `get_task` | `item_id?`, `fields?`, `ids?` | metadata (`id, type, title, status, priority`, the planning keys) + `has{description, acceptance_criteria}` + `links`; the prose arrives only with `fields=[description, acceptance_criteria, meta, ...]`. `ids=[...]` answers `{items, missing, count}` for up to 100 references |
| `get_next_item` | `project_slug?`, `cwd?`, `required_skill?` | `{item, project}` or `{item: null, reason}` |
| `get_context` | `item_id`, `note_limit?` | item, parent, children, blockers, note snippets, one `links` block |
| `update_task` | `item_id?`, `title?`, `description?`, `priority?`, `estimate_hours?`, `due_at?`, `required_skill?`, `acceptance_criteria?`, `meta?`, `order_index?`, `items?` | ack `{id, status, changed: [...]}`; `order_index` moves it inside its priority band. `items=[{item_id, ...}]` updates many and answers `{updated, count, failed}` |
| `link_tasks` | `from_id?`, `to_id?`, `type?` (`blocked_by` \| `blocks` \| `relates`), `edges?` | manual edge (`source=manual`, survives re-import); `created=false` when it already existed. `edges=[{from, to, type?}]` answers `{links, count, created, failed}` |
| `change_status` | `item_id?`, `target_status?`, `actor?`, `note?`, `items?`, `dry_run?` | `{item_id, from_status, to_status, note_id, next}`; writes an audit note and names the targets the role may reach next. `items=[{item_id, status, note?, patch?}]` answers `{results, ok, failed}`; `patch` sets the gate fields, `dry_run` reports without writing |
| `add_note` | `project_slug`, `content?`, `work_item_id?`, `kind?`, `notes?` | note ack (`note_id`, `kind`, `snippet`, `created_at`); `notes=[{content, kind?, work_item_id?}]` answers `{notes, count, failed}` |
| `search_notes` | `project_slug`, `query`, `kind?`, `limit?` | `{project, notes: [{note_id, kind, snippet}], count, truncated}` (FTS5 index when available) |
| `sync_projects` | `root?`, `max_depth?`, `dry_run?`, `archive_duplicates?`, `moves?` | registry report |
| `project_audit` | `root?`, `max_depth?` | stale roots, duplicates, uncovered directories, orphaned work |
| `move_project` | `slug`, `root`, `dry_run?` | re-pointed project (work items stay) |
| `archive_project` | `slug`, `force?`, `restore?` | soft archive; refuses to hide work items without `force` |

## One call instead of N

An agent pays for a **turn**, not for a byte: every round trip re-sends the
whole conversation (150–250 k input tokens), while an ack is ~200 B. The bulk
argument on the five task tools exists for that reason — in the eight TaskHub
sessions measured on 6 December, 66 of 147 turns did one or two writes each and
consumed 55 % of the 29.7 M input tokens attributed to TaskHub, while the
replies themselves were ~300 KB in total.

| Pattern | Before | Now |
|---|---|---|
| plan of 69 dependency edges | 69 `link_tasks` | 1 `link_tasks(edges=[...])` |
| close 20 tasks with a note | 20 `change_status` + 20 `add_note` | 1 `change_status(items=[...], note=...)` |
| review 20 tasks | 20 `get_task` | 1 `get_task(ids=[...])` |
| "what can I do now with this task?" | `change_status` + `get_workflow` | 1 `change_status` — the ack carries `next` |
| `ready` needs an estimate and RICE | `update_task` + `change_status` | 1 `change_status(items=[{..., patch}])` |

Task **creation** is still one `create_task` per row: a plan of thirty tasks is
an import, and `import_backlog` (or a future bulk create) is the tool for it.

Rules that keep the batch honest:

- **Best effort per item.** Each item runs in its own savepoint: a gate that
  fails on one row rolls back that row (patch included) and leaves the other
  rows applied. `atomic=true` is the all-or-nothing variant.
- **One audit note per batch**, attached to the project, with every result row
  pointing at it (`note_id`). `note_per_item=true` restores the per-item note.
  A no-op (`status` already set) is reported but not written into the note.
- **`dry_run=true`** runs the same transitions and gates without writing, so a
  plan can be validated before it is applied.
- **A reference may be a UUID, a books-side id (`PM-A2`) or a path tail.** The
  resolution order is the M29 contract: exact id, then `meta.external_id`, then
  the `external_ref` tail; duplicates prefer the live, non-closed, newest row.
  A lookup that only accepted a UUID cost one turn per human-readable typo.
- **At most 100 rows per call.** A larger batch is an import, and
  `import_backlog` is the tool for that.

## ITSF tools

The framework `idea-to-spec-framework` (ITSF) produces specifications; TaskHub
tracks the work. These tools let an agent drive ITSF from a chat session
without leaving the tracker.

**Where the contract lives.** Here, next to the implementation — one source of
truth (D029). ITSF itself does not know it is called over MCP: its tools are a
thin wrapper over its existing CLI, so the CLI stays the contract.

**The direction of the dependency is one-way.** TaskHub does not import ITSF
as a library. The tools work with a run directory as files and call the
existing commands through `subprocess`. Consequence: TaskHub gains no
dependency on ITSF, and the tool contract equals the CLI contract.

**One tool — one command.** A tool that did something the CLI cannot do would
give the documentation and the checks two different truths.

| Tool | Arguments | Returns |
|---|---|---|
| `itsf_list_runs` | `out_root?` | `ok`, `out_root`, `run_count`, `runs[]` |
| `itsf_check_run` | `run_id`, `out_root?` | `ok`, `run_id`, `problem_count`, `problems[]` |
| `itsf_build_run` | `run_id`, `out_root?`, `tier?` | `ok`, `run_id`, `path`, `created_count`, `skipped_count`, `created[]` |
| `itsf_export_taskhub` | `run_id`, `dest?`, `out_root?`, `format?` | `ok`, `run_id`, `dest`, `requirements`, `tasks`, `containers`, `problem_count`, `problems[]`, `warnings[]` |
| `itsf_gate_verdict` | `file`, `gate?` | `ok`, `gate`, `status`, `problem_count`, `missing[]`, `return_to`, `problems[]` |

The `Returns` column is the field list of the tool's response object: the
tests parse it and check the contract cases against it, so the table and
`eval/cases/itsf_tool_contract.jsonl` cannot drift apart.

| Tool | ITSF command |
|---|---|
| `itsf_list_runs` | `make list-runs` |
| `itsf_check_run` | `make check-run RUN=<id>` |
| `itsf_build_run` | `make scaffold RUN=<id>` |
| `itsf_export_taskhub` | `make taskhub-export RUN=<id> DEST=<dir>` |
| `itsf_gate_verdict` | `make check-gate FILE=<file>` |

Rules of the contract:

- the run directory is a parameter, never a constant — `out_root` defaults to
  the ITSF checkout's `output/`;
- **an error is a response, not an exception.** Every tool answers
  `ok: false` with the reasons in `problems[]`; nothing escapes to the client
  as a traceback, because an agent reads the result, it does not catch one;
- a counter always travels with its list: `run_count` beside `runs[]`,
  `problem_count` beside `problems[]`, `created_count` beside `created[]`;
- `itsf_check_run` returns `ok: false` with the problems listed when the run
  is inconsistent; a missing run directory is the same shape, not a silent
  success;
- `itsf_export_taskhub` writes the `docs/backlog/itsf-<run>/` contract that
  `import-backlog` reads back — the round trip is the point of the tool.

### How the CLI output is read

Since ITSF `DX-0.1`, the three gates the tools wrap emit a machine envelope
next to the human text: run them with `--json` and read fields, not wording.
The envelope is the same for every gate:

```json
{"schema_version": "1", "ok": true, "problems": [], "details": {}}
```

`ok` means "no problems"; `problems[]` carries the reasons; `details` carries
the command-specific payload. A tool maps the envelope into its documented
response — `details.out_root` → `out_root`, `details.run_count` → `run_count`,
`details.runs` → `runs[]`, and so on. `schema_version` is part of the
contract: a bump is a breaking change and the tool follows it.

| Command | Output | How it is read |
|---|---|---|
| `make list-runs` | JSON envelope, payload in `details.runs[]` | `--json`, read `details` |
| `make check-run` | JSON envelope, payload in `details.run_dir` | `--json`, read `ok` and `problems[]` |
| `make check-gate` | JSON envelope, payload in `details.file` / `details.gate` | `--json`, read `ok` and `problems[]` |
| `make scaffold` | `Scaffold: <dir> (tier=base, packs=none, created=N, skipped=M)` | text — the two counters (no `--json` yet) |
| `make taskhub-export` | a JSON object | parsed as JSON |

`make scaffold` and `make taskhub-export` are outside `DX-0.1`: the first still
prints for humans, the second already prints JSON, and their tools read that
output as before. Only the gates gained `--json`; the human text without the
flag is unchanged, so a fallback to text parsing sees the same wording.


### Paths

`out_root` is relative to the ITSF checkout, and the checkout is found through
`TASKHUB_ITSF_ROOT` — never hardcoded, so a published package carries no
personal path. The eval cases use two placeholders instead of machine
constants: `{itsf_root}` for the checkout and `{tmp_root}` for a scratch
directory that each run creates for itself.

### Where the contract is checked

The contract is not a document that drifts: the test suite checks it.

| Check | What it proves |
|---|---|
| `uv run pytest tests/test_itsf_contract.py` | every documented tool has a case, every case checks documented fields, no machine constants in the arguments, one tool — one ITSF command |
| `make eval-mock-itsf` | the case set is executable and self-consistent (deterministic replay, no server) |
| `make eval-itsf` | the real MCP server answers the contract (needs the tools: M-0.3) |

Until the tools exist, the executable cases are expected failures recorded
as `xfail(strict=True)`: a case that starts passing before its tool is
implemented is a defect, not a promotion.

## Payload budget

Every byte a tool returns is billed to the caller, so the server sends the data
**once**, compactly, pages the long lists and **projects the fields**. Measured
on this machine's database (61 projects, 233 visible items in the largest
project):

| Call | Before | Now |
|---|---|---|
| `tools/list` (51 tools, charged to every session) | 20.4 KB | **16.4 KB** |
| `list_projects` (61 projects) | 5.4 KB | **4.0 KB** |
| finding one project by name | 5.4 KB — the whole map | **78 B** (`find_project`) |
| `list_tasks`, page of 20 | 5.0 KB | **3.9 KB** |
| `list_tasks(limit=100)` | 24.5 KB | **18.9 KB** |
| `get_task` (one item) | a whole page (3.9 KB) | **414 B** |
| `project_summary` | 2.1 KB + EVM | **1.3 KB** |
| `search_notes` (one query) | 59 KB | **4.2 KB** |
| `change_status` (single, with `next`) | ack + `get_workflow` | **140 B** |
| `change_status(items=20)` | 20 acks + 20 turns | **2.9 KB** |
| `get_task(ids=20)` | 20 pages, 20 turns | **4.8 KB** |
| `link_tasks(edges=19)` | 19 acks, 19 turns | **2.6 KB** |

The rules behind the numbers:

- `content` carries one compact JSON line: no `indent=2`, no per-item blocks, no
  `\uXXXX` escapes (Cyrillic stays UTF-8), no `null`/empty keys.
- `structuredContent` is **off** by default; `TASKHUB_MCP_STRUCTURED=1` adds it
  for programmatic clients (then the data is sent twice again — opt in knowingly).
- **A read answers the question, not the object.** `list_tasks` carries
  `id, title, status, priority`; `get_task` carries the metadata plus
  `has{description, acceptance_criteria}`; `get_context` carries orientation.
  Description, acceptance criteria, `meta`, `external_ref`, timestamps and
  `estimate_hours` come back only when they are named:
  `get_task(fields=[...])`, `list_tasks(fields=[...], include_meta=true)`.
  `full=true` exists for old clients, not as the default habit.
- `list_projects` is a discovery map (`{slug, by_status}`); one project is found
  with `find_project(query)`, which accepts a slug, a human name, part of either
  or a directory inside the checkout.
- Write tools answer with an ack (`{id, status, changed}`), never the whole item.
- Notes travel as ~160-character snippets (280 in `get_context`); bodies are read
  from `project://{slug}/notes`.
- A published tool description is **one line, no markup**
  (`reply.publish_description`), and the input schema carries no pydantic
  `title` keys and no `anyOf: [X, null]` unions (`reply.strip_titles`,
  `reply.squash_nullable`) — those two cost ~6 KB of every session's
  `tools/list` and told the model nothing.
- `tests/test_mcp_payload.py` holds the budgets: a regression fails the suite.

## Order and manual edges

`get_next_item` sorts by `priority`, then `order_index`, then `created_at`.
Imported items all start at `order_index=1000`, so a plan that needs a specific
order inside one priority band sets it with `update_task(order_index=...)`.

`link_tasks` is the manual graph edit: the backlog importer reconciles only the
edges it created itself (`source=itsf-import`), so an edge added by an agent
survives a re-import. Repeating the same edge is idempotent (`created=false`).

## REST mirror

The dashboard is served by a read-only REST mirror of the tools. It accepts the
same filters, so a script can ask the same questions as an agent:

| Endpoint | Query | Content |
|---|---|---|
| `GET /api/projects` | — | per-status counters (requirements excluded) |
| `GET /api/projects/{slug}/items` | `status`, `limit`, `offset`, `include_requirements` | one page of work items (plain list, default page 20); requirements hidden unless `include_requirements=true` |
| `GET /api/projects/{slug}/status` | — | EVM, forecast and health snapshot |

## Resources

| URI | Content |
|---|---|
| `project://{slug}/backlog` | the project's work grouped for reading |
| `project://{slug}/notes` | recent notes |
| `project://{slug}/specs` | documents |
| `project://{slug}/claims` | active claim leases |
| `task://{id}` | one task as a document — the prose that `get_task` deliberately leaves out |
| `task://{id}/context` | task with relations and recent notes |

## Requirements are reference nodes

`WorkItemType.requirement` (imported from an ITSF plan as `type: requirement`)
is a graph node, not work:

- it never appears in `get_next_item`, `list_tasks` (unless
  `include_requirements=true`), the backlog resource, project status, EVM,
  RICE, the forecast or portfolio counters;
- it cannot be claimed and `change_status` rejects it — edit the upstream
  artifact instead;
- a run can be replaced: `meta.supersedes` in the imported plan (or
  `taskhub supersede-run`) archives the old run as a whole, so switching runs
  does not double the backlog;
- `evaluate_project(...).requirements.coverage` reports how many requirements
  are linked (`relates`) to open vs done work.

## Rules an agent must keep

1. **One or two tasks at a time.** Finish or hand off before taking more.
2. **Never set a status by hand.** `change_status` writes the audit note; a
   manual status edit leaves a "broken archive" (no `archived_at`).
3. **`done` ≠ `archived`.** Finished work stays visible until archived.
4. **The slug is immutable, the root path moves.** After a rename use
   `move_project`, never re-register under a new slug — that would split the
   work items between two projects.
5. **Silence is a bug.** If a project looks empty, run `project_audit`: a missing
   root is reported as `detached`, not as "no work".
6. **Ask before leaving a trace.** Notes and decisions are cheap; rewriting
   work items is not.
7. **Read the minimum, ask for the rest.** A read answers the question, not the
   object: the prose and the `meta` blob are one `fields=[...]` away, and one
   project is resolved with `find_project(query)` instead of downloading the
   registry map.
