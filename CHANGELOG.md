# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- **Flat monthly AI subscriptions.** A `subscription` table stores one active
  plan per provider as micro-USD/month (soft-archive on cancel);
  `economics_summary` folds it into the total as a global flat cost on top of the
  per-token estimate. Exposed over REST (`/api/subscriptions`) and the dashboard
  cost panel.
- **Computed plan-vs-actual timeline (Gantt).** `services/timeline.py` draws
  finished work from its real timestamps and lays out open work back-to-back from
  `now` by one virtual worker in dependency order (planned rows flagged
  `planned: true`). Served at `GET /api/projects/{slug}/timeline` and MCP
  `project_timeline`, rendered full-width in the dashboard.
- **Cross-process singleton ingest.** `services/ingest_lock.py` takes a POSIX file
  lock next to the database, so the web and the MCP server never scan the Cline
  history at the same time; the loser reports `skipped`.
- **Dashboard refresh.** A routed single-page UI with Tasks / Timeline / Cost /
  Claims-Docs tabs, a startup price sync and a background start-up ingest.
- **Bulk task operations.** The task tools answer a list as well as a row:
  `get_task(ids=[...])` → `{items, missing, count}`, `update_task(items=[...])`,
  `link_tasks(edges=[{from, to, type?}])`, `add_note(notes=[...])` and
  `change_status(items=[{item_id, status, note?, patch?}], dry_run?)`. A batch is
  best-effort per item (its own savepoint, so a failed gate rolls back that row
  only), writes **one** summary audit note per project (`note_per_item=true`
  restores the per-item note) and caps at 100 rows. Measured on the eight
  TaskHub sessions of 6 December: 147 turns, 388 calls, 29.7 M input tokens —
  and 66 of those turns did one or two writes each (55 % of the tokens), while
  every reply together was ~300 KB. The cost was round trips, not bytes; a
  mechanical replay of the same calls with batches of ten cuts 388 calls to 130.
- **`change_status` names the next steps.** The ack carries `next` — the targets
  the role may reach from the new status — which removes the `get_workflow`
  call an agent otherwise needs after every move.
- **Human ids resolve everywhere.** `get_task`, `get_context`, `update_task`,
  `add_note` and `change_status` accept a books-side id (`PM-A2`) or an
  `external_ref` tail besides a UUID, in the deterministic M29 order (exact id →
  `meta.external_id` → path tail; live before archived, active before closed,
  newest last). Three `PM-A2 not found` turns in one session were the price of a
  UUID-only lookup.
- `taskhub.repo.work_items.apply_patch` — one field-allowlist patcher shared by
  the single and the bulk update paths, so a typo raises instead of silently
  doing nothing.

### Fixed

- `docs/AGENT_API.md` named the `change_status` argument `status`; the tool
  takes `target_status` (the bulk form uses `status` per entry).

## [0.3.0] — 2026-12-06

### Added

- **`find_project` — resolve instead of list.** `find_project(query, limit?)`
  answers `{matches: [{slug, name, score}], count}` for a slug, a human name,
  part of either, or a directory inside the checkout (exact slug/path 3, exact
  name 2, substring 1; no match is an empty list). 78 B per match against
  4.0 KB for the registry map, so an agent no longer downloads every project to
  find one.
- **`get_task` — one item, not one page.** `get_task(item_id, fields?)` answers
  the metadata (`id, type, title, status, priority`, planning keys) plus
  `has{description, acceptance_criteria}` and a `links` block, 414 B; the prose,
  the acceptance criteria and the `meta` blob arrive only when named in
  `fields=[...]`, and the full document stays the `task://{id}` resource.
- **ITSF tool contract (M-0.2):** `eval/cases/itsf_tool_contract.jsonl` holds
  nine cases for the five ITSF tools (`itsf_list_runs`, `itsf_check_run`,
  `itsf_build_run`, `itsf_export_taskhub`, `itsf_gate_verdict`), and
  `docs/AGENT_API.md` documents their names, arguments, response fields and
  the CLI output each tool parses. The contract is checkable today:
  `tests/test_itsf_contract.py` verifies that the documentation, the cases
  and the implementation agree, and the executability cases are recorded as
  expected failures until the tools are implemented (M-0.3) — an unexpected
  success is reported as a defect, not as a green test.
- **Path placeholders in the contract cases:** `{itsf_root}`, `{tmp_root}`,
  `{case_root}` and `{required_case_root}` replace the machine constants a
  case used to carry, so a case works on any machine and does not depend on
  the order of the run (promptfoo evaluates cases in parallel).
- `make eval-mock-itsf` and `make eval-itsf` — the promptfoo run for the ITSF
  case set, with its own tool allowlist.
- `eval/assertions/contract.js` — one assertion file for every case set, so
  the economics and ITSF contracts cannot drift into two copies of the rules.
- **Queue order and manual edges:** `update_task(order_index=...)` moves an item
  inside its priority band (`get_next_item` sorts by priority, then
  `order_index`, then `created_at`; imported items all start at `1000`), and the
  new `link_tasks` MCP tool adds a `blocked_by`/`blocks`/`relates` edge owned by
  the caller (`source=manual`, idempotent on repeat). The importer reconciles
  only its own edges, so a manual edge survives a re-import.
- **Requirements as graph nodes (M17):** `WorkItemType.requirement`, frontmatter
  keys `type`/`parent`/`relates_to`/`meta`/`acceptance_criteria`, parent linking,
  dependency/relation reconciliation on re-import, orphan-parent and
  `blocked_by`-cycle reporting, and a derived requirement coverage metric in
  `evaluate_project`.
- `taskhub import-backlog --project <slug> --path <file|dir>` for deterministic
  imports of one plan without scanning the whole project.
- Alembic migration `c7d9e1f2a3b4`: `work_item.type` grows to varchar(11) for
  the new enum value.
- **Run takeover (supersede):** `services/runs.py` archives a replaced run as a
  whole; `meta.supersedes` from the exported plan triggers it during import,
  `taskhub supersede-run` is the manual path, and declared-replaced files are
  skipped so a stale directory cannot resurrect them.

### Changed

- **Reads are minimal by default, extra fields travel on request.**
  `list_tasks` projects `id, title, status, priority` (5.0 → 3.9 KB per page of
  20, 24.5 → 18.9 KB at `limit=100`), `list_projects` drops `name`/paths and
  answers `{slug, by_status}` (5.4 → 4.0 KB for 61 projects; `full=true` stays
  the registry view), `get_context` carries one `links` block instead of
  repeating the same URI on every note, and `project_summary` rows are
  `id, title, status, priority`. Description, acceptance criteria, `meta`,
  `external_ref`, timestamps and `estimate_hours` come back only when named
  (`get_task(fields=[...])`, `list_tasks(fields=[...], include_meta=true)`).
- **The published tool surface lost its markup.** `tools/list` now carries
  one-line, markup-free descriptions (`reply.publish_description` — no RST
  backticks, no docstring indentation) and input schemas without pydantic
  `title` keys or `anyOf: [X, null]` unions (`reply.squash_nullable`):
  20.4 → 16.1 KB of every session, enforced by `tests/test_mcp_payload.py`.
  The full docstrings stay in the code and in `docs/AGENT_API.md`.
- `GET /api/projects/{slug}/items` widens the projection explicitly
  (`type`, `priority`, `estimate_hours`) so the dashboard keeps its columns
  while the MCP tool stays narrow.
- Requirements are excluded from `next_item`/`get_next_item`, `list_tasks`
  (unless `include_requirements=True`), the backlog resource, project status,
  metrics, EVM, economics, RICE, the forecast and portfolio counters; they are
  not claimable and `change_status` rejects them.
- Frontmatter import keeps `type`, `parent`, `relates_to` and nested `meta`
  instead of dropping them, and `description` is the body after the frontmatter.
- `GET /api/projects/{slug}/items` accepts `include_requirements`, and the
  dashboard shows a type badge plus a `requirements` toggle.
- Archived rows are excluded from `evaluate_project`, metrics, economics and
  the portfolio counters, so a replaced run keeps its history without doubling
  the numbers.

## [0.2.0] — 2026-11-25

First version intended for `pip install`: milestones M12–M16 on top of the
M1–M11 baseline.

### Added

- **Project registry sync (M16):** `sync-projects`, `audit-projects`,
  `move-project`, `archive-project` in the CLI and as MCP tools. Identity is the
  resolved `root_path`, so a known checkout never creates a second slug and a
  folder move keeps every work item attached.
- `discovery.exclude` in `sources.yaml`: snapshots and archive copies never
  become projects.
- Agent economics (M11): declarative model prices, token cost estimation,
  burn-rate series, money-scale EVM, REST endpoints and a dashboard panel.
- MCP evaluation layers (M11–M12): pytest contract, deterministic replay,
  live tool-contract run and agentic scenarios.
- Optional FTS5 index that accelerates note search (M13).
- Hidden `portfolio` pseudo-project for root-level portfolio files (M14).
- Optional API token for the REST API and the dashboard (M15).
- MIT licence file and a GitHub Actions CI workflow.

### Changed

- The PyPI distribution is `taskhub-mcp`; the import package stays `taskhub`
  and the console scripts are `taskhub`, `taskhub-mcp` and `taskhub-web`.
- A project whose root is gone is reported as `detached` instead of being
  silently skipped by the importer.
- `ruff` and `mypy` are pinned in the `dev` extra so the format gate is
  reproducible.

### Fixed

- Import no longer reports success for a project with a missing root without
  saying so.
- Duplicate project registrations are detected, and archiving refuses to hide
  a project that still has work items.

## [0.1.0] — 2026-11-18

M1–M11 baseline: database schema and Alembic migrations, FastMCP server, RICE
prioritisation, EVM and Monte-Carlo forecast, idempotent backlog import,
metrics, role-aware gates, notes/documents/templates, claim leases, REST API and
dashboard, Docker deployment, backups.

[Unreleased]: https://github.com/maxbogus/taskhub/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/maxbogus/taskhub/releases/tag/v0.2.0
