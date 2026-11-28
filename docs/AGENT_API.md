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
list_projects()                                  → pick a project
project_audit(root="~/Repositories")             → is anything stale or duplicated?
get_next_item(project_slug="<slug>")             → highest-priority available item
change_status(item_id, "in_progress", actor="agent")
add_note(project_slug="<slug>", content="...", kind="decision")
```

When the caller works inside a repository, pass the directory instead of a slug:
`get_next_item(cwd="/path/to/repo")` resolves the project by its longest
registered root, so an agent does not need to know slugs at all.

## Tools

| Tool | Arguments | Returns |
|---|---|---|
| `list_projects` | — | `[{slug, name, root_path, ...}]` (archived and the `portfolio` pseudo-project are hidden) |
| `get_next_item` | `project_slug?`, `cwd?`, `required_skill?` | `{item, project}` or `{item: null, reason}` |
| `get_context` | `item_id`, `note_limit?` | item, parent, children, blockers, last notes, resource links |
| `update_task` | `item_id`, `title?`, `description?`, `priority?`, `estimate_hours?`, `due_at?`, `required_skill?`, `acceptance_criteria?`, `meta?`, `order_index?` | updated item; `order_index` moves it inside its priority band |
| `link_tasks` | `from_id`, `to_id`, `type?` (`blocked_by` \| `blocks` \| `relates`) | manual edge (`source=manual`, survives re-import); `created=false` when it already existed |
| `change_status` | `item_id`, `status`, `actor?`, `note?` | updated item; writes an audit note |
| `add_note` | `project_slug`, `content`, `work_item_id?`, `kind?` | note (`attempt`, `blocker`, `insight`, `comment`, `decision`, `handoff`, `ledger`) |
| `search_notes` | `project_slug`, `query`, `kind?` | matching notes (FTS5 index when available) |
| `sync_projects` | `root?`, `max_depth?`, `dry_run?`, `archive_duplicates?`, `moves?` | registry report |
| `project_audit` | `root?`, `max_depth?` | stale roots, duplicates, uncovered directories, orphaned work |
| `move_project` | `slug`, `root`, `dry_run?` | re-pointed project (work items stay) |
| `archive_project` | `slug`, `force?`, `restore?` | soft archive; refuses to hide work items without `force` |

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
| `GET /api/projects/{slug}/items` | `status`, `limit`, `include_requirements` | work items; requirements hidden unless `include_requirements=true` |
| `GET /api/projects/{slug}/status` | — | EVM, forecast and health snapshot |

## Resources

| URI | Content |
|---|---|
| `project://{slug}/backlog` | the project's work grouped for reading |
| `project://{slug}/notes` | recent notes |
| `project://{slug}/specs` | documents |
| `project://{slug}/claims` | active claim leases |
| `task://{id}` | one task as a document |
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
