# TaskHub

Local MCP-native single source of truth for tasks, projects, notes and metrics.
Replaces scattered file backlogs (`*/ai/tasks/`, `*/docs/backlog/`,
`shared-infrastructure/tasks/`), ledgers (`*/docs/ledger/*.jsonl`) and handoffs
with one database and one workflow. Which files are collected is declared in
`sources.yaml`; the per-folder map is `docs/COLLECTION_MAP.md`.

## What is TaskHub

TaskHub is a **local-first, MCP-native task hub**: one SQLite (or PostgreSQL)
database that every agent and every tool shares instead of a pile of
`BACKLOG.md`, `docs/backlog/` folders and `ledger/*.jsonl` files. Agents talk to
it over MCP, humans over a REST API and a single-page dashboard, and both see the
same rows, the same workflow and the same numbers.

It does four things:

1. **Tracks work** as a graph of tasks, subtasks and requirements with a
   role-aware workflow (`backlog → ready → in_progress → review → done →
   archived`), acceptance criteria and an audit note on every transition.
2. **Collects what already exists** — task folders, roadmaps, root backlogs,
   ledgers, handoffs and Cline memory — with an idempotent importer, so the files
   stay the input and the database becomes the source of truth.
3. **Measures the plan** — RICE prioritisation, EVM (CPI/SPI/EAC), a Monte Carlo
   duration forecast and a computed plan-vs-actual timeline (Gantt).
4. **Prices the agents** — token cost from a declarative price list, flat monthly
   subscriptions, a human baseline, savings/ROI and a build-vs-buy money view
   next to the hourly one.

## Features

- **One database, many processes.** The MCP server (stdio / streamable HTTP),
  the REST API + dashboard and the CLI read and write the same schema; WAL keeps
  the file usable while several clients are connected.
- **MCP-first and token-thin.** A small tool surface with one-line descriptions,
  compact single-copy replies, paged `list_tasks`, acks for writes, and bulk
  forms (`get_task(ids)`, `update_task(items)`, `change_status(items)`) so one
  call replaces a dozen round trips. Human ids like `PM-A2` resolve everywhere.
- **Workflow with gates.** Role-aware transitions write an audit note; moving to
  `ready`/`done` requires an estimate, RICE and verifiable acceptance criteria,
  and `review → done` auto-closes only on a `meta.verification` proof.
- **Graph of work.** Dependencies and `blocked_by` edges, requirements imported
  from `idea-to-spec-framework` plans with coverage reporting, and supersede of a
  re-run.
- **Prioritisation and forecast.** RICE scoring, EVM (CPI/SPI/EAC/ETC/VAC,
  `Decimal`), Monte Carlo p50/p90 duration and per-project health.
- **Agent economics.** Declarative `prices.yaml` → `model_price` table (micro-USD
  integers), flat monthly AI subscriptions, per-project human rates, token cost
  vs reported cost kept apart, unpriced models reported (never zero-priced),
  burn-rate series and a build-vs-buy money EVM; USD canonical, optional ruble
  display twin.
- **Idempotent collection.** Backlogs, `docs/ledger/*.jsonl`, `docs/HANDOFF.md`,
  `docs/notes/`, `docs/sessions/`, `.clinerules/*-ledger*.md` and the global
  `~/.cline/memory/*.jsonl`; every source declared in `sources.yaml` and upserted
  by `(project, external_ref)`.
- **Notes, documents, templates.** Decision/insight/blocker/handoff notes,
  versioned documents, markdown templates with RICE frontmatter, and FTS-backed
  note search that never changes the answers — only the speed.
- **Multi-agent coordination.** TTL claim leases (`claim_task`/`renew_claim`/
  `release_task`) where expired leases never block work.
- **Registry hygiene.** Immutable slugs, `root_path` moves, duplicate/missing
  detection and soft archive only — nothing is hard-deleted.
- **Ops.** Online SQLite backup with retention, a multi-stage non-root Docker
  image for web + MCP, `/healthz`, Prometheus metrics, and a three-layer eval of
  the MCP tool contract (pytest + deterministic promptfoo replay + live calls).

## Status (M1–M11)

M1: database schema, Alembic migrations, FastMCP server, scope resolution by
`cwd`, tools `create_task`, `get_context`, `get_next_item`, `list_projects`.

M2: evaluation core — RICE prioritisation, EVM (CPI/SPI/EAC/ETC/VAC, Decimal),
Monte Carlo duration forecast, automatic project metrics, and MCP tools
`project_status`, `evaluate_project`, `forecast_project`.

M3: idempotent backlog import driven by `sources.yaml` (task folders, analysis
roadmaps, root `BACKLOG.md`/`docs/TASKS.md`, README Roadmap sections); SQLite
online backup before import; MCP tools `import_backlog` and `backup_db`.

M4: Cline task-history ingestion (model, tokens, cost, active time), manual
`log_activity`, per-task and per-project aggregation with `task_metrics` and
`metrics_report`; `Session.project_id` links metric-only sessions to projects.

M5: unified role-aware workflow with gates — `change_status`, `get_workflow`,
`update_task`; audit notes on every transition; project-level flow overrides.

M6: notes, documents and templates — `add_note`, `search_notes`,
`upsert_document`/`get_document`/`list_documents`, `import_templates`,
`apply_template`; MCP resources `project://{slug}/specs` and
`project://{slug}/notes`; markdown template import with YAML frontmatter mapped
to RICE, estimates and acceptance criteria.

M7: TTL claim leases — `register_agent`, `claim_task`/`renew_claim`/`release_task`,
`list_claims`, `list_tasks`; resource `project://{slug}/claims`; expired leases
never block work.

M8: FastAPI REST API (`/api/projects`, `/api/projects/{slug}/status|items|documents|claims`,
`/api/tasks/{id}`, `/api/metrics`, `/api/economics`, `/api/economics/summary`,
`/api/economics/series`) and a single-page dashboard served at `/`;
`taskhub-web` entry point.

M9: Docker deployment (multi-stage, non-root, healthchecks) and backup retention —
`taskhub backup --keep N`, `backup_keep` setting, `backup_db(keep=...)`.

M11: agent economics — model price list (`prices.yaml` + `model_price`
table), token cost estimation, project rates, money-scale EVM, burn-rate
series, MCP tools `economics_report`/`economics_summary`/`cost_series`/
`list_prices`/`sync_prices`/`set_model_price`/`close_model_price`/
`set_project_economics`, REST `/api/economics*`, CLI `taskhub prices` and
`taskhub economics`, and a cost panel in the dashboard.

M10: ledger/notes collection and post export — `services/note_importer.py`
imports `docs/ledger/*.jsonl`, `docs/HANDOFF.md`, `docs/notes/`,
`docs/sessions/`, `.clinerules/*-ledger*.md` and `~/.cline/memory/*.jsonl`
(pseudo-project `memory`); notes are linked to tasks by `tickets` ids and
upserted idempotently. `services/export.py` renders a markdown/JSON digest for
writing posts (`taskhub export`, MCP `export_notes`). Per-folder source map in
`docs/COLLECTION_MAP.md`.

## Requirements

- Python 3.12
- [uv](https://docs.astral.sh/uv/) (or any PEP 517 installer)

## Install

```bash
uv tool install taskhub-mcp      # or: pipx install taskhub-mcp / pip install taskhub-mcp
taskhub init-db
taskhub-mcp                      # MCP server over stdio
```

The PyPI distribution is **`taskhub-mcp`**; the import package is `taskhub` and
the console scripts are `taskhub`, `taskhub-mcp` and `taskhub-web`. From a
checkout, `uv sync --extra dev` plus `uv run taskhub ...` is equivalent.

Try it on a throwaway database before touching your own:

```bash
uv run taskhub ...                 # in a checkout
make demo                          # seeds /tmp/taskhub-demo, prints the dashboard command
```

## Documentation

| File | Content |
|---|---|
| `docs/AGENT_API.md` | the smallest MCP contract an agent needs |
| `docs/COLLECTION_MAP.md` | where tasks and notes are collected from |
| `docs/PROJECT_SYNC.md` | registry policy (slug immutable, root path moves) and the 2026-11 migration |
| `docs/HISTORY.md` | milestone narrative M1–M16 |
| `CHANGELOG.md` | released versions |

## Setup

```bash
uv sync --extra dev
uv run taskhub init-db          # create tables under $TASKHUB_HOME (default ~/.taskhub)
uv run alembic upgrade head     # or apply migrations (recommended)
uv run taskhub mcp-config       # write a machine-local .mcp.json for MCP clients
```

No environment file is required — every setting has a working default (see below).

## Defaults

Zero-config: the app runs with these defaults. Override any setting with the
`TASKHUB_*` environment variable (or copy `.env.example` to `.env`).

| Setting | Env var | Default |
|---|---|---|
| Data dir | `TASKHUB_HOME` | `$HOME/.taskhub` |
| Database | `TASKHUB_DB_URL` | `sqlite+aiosqlite:///$TASKHUB_HOME/taskhub.db` |
| Backup dir | `TASKHUB_BACKUP_DIR` | `$TASKHUB_HOME/backups` |
| Backups to keep | `TASKHUB_BACKUP_KEEP` | `7` (`0` = keep all) |
| MCP transport | `TASKHUB_TRANSPORT` | `stdio` (`http` = streamable HTTP) |
| Host | `TASKHUB_HOST` | `127.0.0.1` |
| MCP port | `TASKHUB_PORT` | `7801` |
| Web port | `TASKHUB_WEB_PORT` | `8000` |
| Projects root | `TASKHUB_REPOSITORIES_ROOT` | `$HOME/Repositories` |
| Memory root | `TASKHUB_MEMORY_ROOT` | `$HOME/.cline/memory` |
| Sources file | `TASKHUB_SOURCES_FILE` | `src/taskhub/sources.yaml` |
| Checkout dir | `TASKHUB_PROJECT_DIR` | auto-detected from `pyproject.toml` |
| Metrics sources | `TASKHUB_METRICS_SOURCES` | `cline` |
| Claim TTL (min) | `TASKHUB_DEFAULT_CLAIM_TTL_MINUTES` | `30` |
| Log level | `TASKHUB_LOG_LEVEL` | `INFO` |
| API token | `TASKHUB_TOKEN` | unset (API is open) |
| Prices file | `TASKHUB_PRICES_FILE` | `src/taskhub/prices.yaml` |
| Human rate (USD/h) | `TASKHUB_HUMAN_RATE_USD_PER_HOUR` | `50` (placeholder) |
| Error cost (USD) | `TASKHUB_ERROR_COST_USD` | `0` (errors not billed) |
| Supervision cost (USD) | `TASKHUB_SUPERVISION_COST_USD` | `0` (not measured) |
| Ruble display rate | `TASKHUB_RUB_PER_USD` | unset (no ruble fields) |

## Startup scripts & scenarios

| Scenario | Command | Endpoint |
|---|---|---|
| First run | `uv run taskhub init-db` | — |
| Discover + import tasks | `uv run taskhub sync-projects --root ~/Repositories --dry-run` then `uv run taskhub import-all --dry-run` then `uv run taskhub import-all` | — |
| Registry health | `uv run taskhub audit-projects --root ~/Repositories` | — |
| Move / archive a project | `uv run taskhub move-project --slug <slug> --root <path>`, `uv run taskhub archive-project --slug <slug>` | — |
| Tasks + ledgers/notes | `uv run taskhub import-all --notes` | — |
| Ledgers/notes only | `uv run taskhub import-notes` | — |
| MCP server (stdio) | `uv run taskhub-mcp` | stdio |
| MCP server (HTTP) | `TASKHUB_TRANSPORT=http uv run taskhub-mcp` | `http://127.0.0.1:7801` |
| MCP client config | `uv run taskhub mcp-config` | writes `.mcp.json` |
| Web API + dashboard | `uv run taskhub-web` | `http://127.0.0.1:8000` |
| Export digest | `uv run taskhub export --project <slug> --format markdown --out out.md` | — |
| Backup | `uv run taskhub backup --keep 7` | `$TASKHUB_HOME/backups` |
| Model prices | `uv run taskhub prices list` | — |
| Sync prices | `uv run taskhub prices sync --no-dry-run` | — |
| Agent economics | `uv run taskhub economics --project <slug>` | — |
| Docker (web + MCP) | `docker compose up -d --build` | `:8000` (web), `:7801` (MCP) |

## Collect tasks from all projects

```bash
# 1. align the registry with the folders on disk (dry run first)
uv run taskhub sync-projects --root ~/Repositories --max-depth 3 --dry-run
uv run taskhub sync-projects --root ~/Repositories --max-depth 3

# 2. preview the import (no writes)
uv run taskhub import-all --dry-run

# 3. import for real (one SQLite backup is taken first)
uv run taskhub import-all

# re-import a subset
uv run taskhub import-all --project ai-gateway --project books
```

> Migration is exposed through the TaskHub MCP server (`sync_projects`,
> `project_audit`, `move_project`, `archive_project`, `import_all_backlogs`,
> `import_notes`); the `taskhub-migrate` skill drives it.

Sources are declared in `src/taskhub/sources.yaml` (directories, explicit files,
glob patterns and a parser per source), not in Python code. The defaults cover
`ai/tasks`, `ai/backlog`, `ai/analysis`, `docs/backlog`, `docs/tasks`, `backlog`,
`tasks`, root `BACKLOG.md`/`docs/TASKS.md`, and READMEs that contain a
Roadmap/TODO/Backlog section. Items are upserted by `(project, external_ref)`, so
re-runs update instead of duplicating. MCP exposes the same flow via
`register_projects` and `import_all_backlogs`.

## Requirements as graph nodes (M17)

A plan exported by `idea-to-spec-framework` lands in `docs/backlog/itsf-<run>/`
as one markdown file per node. The frontmatter carries the graph:

```yaml
id: itsf:auto-001:FR-1
title: "FR-1: Редактирование текста"
type: requirement          # task | subtask | epic | feature | requirement
parent: itsf:auto-001:BR-1 # BR → FR/NFR, WBS → task
depends_on: [itsf:auto-001:T-0]
relates_to: [itsf:auto-001:FR-1]
meta:
  requirement_kind: FR
  requirement_status: draft
  requirement_refs: [FR-1]
  story_points: 5
```

`type: requirement` is a **reference node**, not executable work:

- `get_next_item` returns only `task`/`subtask` — requirements and epics never
  become "the next action";
- requirements are hidden from `list_tasks`, the backlog resource, project
  status, EVM, RICE, the forecast, economics and the portfolio counters;
- they cannot be claimed (`claim_task`) or moved with `change_status`; the
  upstream artifact is the place to edit them;
- `evaluate_project` returns a `requirements` block with `by_kind`,
  `by_status` and `coverage` (`covered`, `covered_open`, `covered_done`,
  `uncovered`) derived from `relates` edges.

Re-importing a plan reconciles the graph: missing `blocked_by`/`relates` edges
are added, edges the plan dropped are removed (only between nodes of the same
import), orphan parents and dependency cycles are reported in the import
report instead of silently dropped.

```bash
uv run taskhub import-backlog --project my-project --path docs/backlog/itsf-auto-001
```

### Switching runs (supersede)

Ids are run-scoped (`itsf:<run-id>:*`), so a second run of the same idea would
add a second full copy of the plan. The takeover is declared by the exporter and
executed by the importer:

```bash
# framework side: the new run states which run it replaces
make taskhub-export RUN=auto-001-b SUPERSEDES=auto-001 \
  DEST=<project>/docs/backlog/itsf-auto-001-b
```

- `meta.supersedes` on every node carries the declaration; the import archives
  the named run **as a whole** — requirements and work — with `status=archived`
  plus `archived_at` and a decision note per node;
- files of a declared-replaced run are skipped before the upsert, so a later
  `import-all` over an old directory cannot resurrect it;
- without a declaration nothing is archived, and the export warns that the
  destination already holds another run;
- `taskhub supersede-run --project <slug> --run <old> [--by <new>] [--dry-run]`
  is the manual path; archived rows are invisible to `next_item`,
  `evaluate_project`, metrics, economics and the portfolio counters.

## Project registry (M16)

`Project.slug` is immutable; `Project.root_path` is the location. Discovery
identifies a project by its resolved root path, so a known checkout never
creates a second slug, and a folder rename is an explicit move:

| Situation | Command | Effect |
|---|---|---|
| New project folder | `sync-projects` | registers it; a dry run lists every decision |
| Folder moved / renamed | `move-project --slug <slug> --root <path>` | `root_path` changes, work items stay on the same `Project.id` |
| Two projects on one root | `sync-projects --archive-duplicates` | keeps the project with the data, soft-archives the empty twin (only when its notes are copies) |
| Folder deleted | `sync-projects --archive-missing` | soft-archives an empty project; a project with data is refused and reported |
| Root is gone, data matters | — | stays active, marked `config.detached`, skipped and reported by the importer |

Nothing is hard-deleted: `archive-project --restore` brings a project back, and
`audit-projects` reports stale roots, duplicate registrations and uncovered
directories. The 2026-11 portfolio reorganisation and the policy behind it are
documented in `docs/PROJECT_SYNC.md`.

## Source configuration

All collection sources live in `src/taskhub/sources.yaml`; override the whole
file with `TASKHUB_SOURCES_FILE`:

```bash
TASKHUB_SOURCES_FILE=~/my-sources.yaml uv run taskhub import-all --notes
```

```yaml
defaults:
  patterns: ["**/*.md"]
  exclude: [templates, node_modules, .git, .venv, __pycache__]
  skip_files: [INDEX.md, README.md]

discovery:                  # folders that must never become projects
  exclude:
    - "conf/archive/*"
    - "workshops/idea-to-spec-ai/framework"

sources:
  - name: ai-tasks
    kind: task              # task | note
    root: project           # project | memory
    paths: [["ai", "tasks"]]
    parser: auto            # ai_task | frontmatter | shared_infra |
                            # task_sections | backlog_table |
                            # jsonl_ledger | markdown_note
  - name: ledger-jsonl
    kind: note
    paths: [["docs", "ledger"]]
    patterns: ["**/*.jsonl"]
    parser: jsonl_ledger
    note_kind: auto
  - name: memory
    kind: note
    root: memory            # TASKHUB_MEMORY_ROOT (default ~/.cline/memory)
    patterns: ["*.jsonl"]
    parser: jsonl_ledger
    scope: global
```

`root: memory` sources live under `TASKHUB_MEMORY_ROOT`; `register_project:
false` lets a source feed import without making a folder a project.
`discovery.exclude` takes globs relative to the repositories root and prunes a
folder together with its subtree — a published snapshot or an archive copy never
becomes a project.

## Collect ledgers and notes

```bash
uv run taskhub import-notes              # project ledgers + ~/.cline/memory
uv run taskhub import-notes --no-memory  # project ledgers only
uv run taskhub import-all --notes        # tasks and notes in one run
```

Sources: `docs/ledger/*.jsonl`, `docs/HANDOFF.md`, `docs/notes/`,
`docs/sessions/`, `reports/sessions/`, `.clinerules/*-ledger*.md` and the
global `~/.cline/memory/*.jsonl` (pseudo-project `memory`). Notes are
schema-agnostic, linked to tasks by `tickets` ids / task-id tokens, and
upserted by `(project_id, external_ref)`. See `docs/COLLECTION_MAP.md` for the
per-folder map.

## Export a digest for posts

```bash
uv run taskhub export --project <slug> --format markdown --out posts/<slug>.md
uv run taskhub export --kind insight --since 2026-10-01 --format json --limit 200
```

The digest groups notes by project and includes the linked task title/status, so
it can be fed directly to the text skills to write blog or social posts.

## Run MCP server

```bash
uv run taskhub-mcp                                  # stdio (default)
TASKHUB_TRANSPORT=http uv run taskhub-mcp           # streamable HTTP on :7801
```

Ports: MCP `127.0.0.1:7801` (`TASKHUB_HOST`/`TASKHUB_PORT`), web
`127.0.0.1:8000` (`TASKHUB_WEB_PORT`).

## Connect from Claude Code / Cline / Cursor

MCP client config is machine-local (it contains the checkout path and database
location), so it is generated from the current settings and git-ignored:

```bash
uv run taskhub mcp-config              # write .mcp.json for this checkout
uv run taskhub mcp-config --stdout     # print it instead
uv run taskhub mcp-config --out other-mcp.json --project-dir ~/src/taskhub
```

The generated file (same shape as the committed `.mcp.json.example`):

```json
{
  "mcpServers": {
    "taskhub": {
      "command": "uv",
      "args": ["run", "--directory", "<checkout>", "taskhub-mcp"],
      "env": {
        "TASKHUB_DB_URL": "sqlite+aiosqlite:///<TASKHUB_HOME>/taskhub.db",
        "TASKHUB_TRANSPORT": "stdio"
      }
    }
  }
}
```

`TASKHUB_DB_URL` above is the resolved default (`$TASKHUB_HOME/taskhub.db`), so
it can be omitted. `.mcp.json.example` uses `${workspaceFolder}` for clients that
support workspace-variable expansion; otherwise run `taskhub mcp-config` once per
machine.

## MCP API

Server name `taskhub` (stdio by default, streamable HTTP on `:7801`). In clients
the tools are prefixed `mcp__taskhub__`.

| Group | Tools |
|---|---|
| Tasks | `create_task`, `update_task`, `link_tasks`, `change_status`, `get_workflow`, `get_context`, `get_next_item`, `list_tasks` |
| Projects | `list_projects`, `project_status`, `evaluate_project`, `forecast_project`, `project_timeline` |
| Import | `register_projects`, `import_backlog`, `import_all_backlogs`, `import_notes` |
| Notes & docs | `add_note`, `search_notes`, `export_notes`, `upsert_document`, `get_document`, `list_documents` |
| Templates | `list_templates`, `apply_template`, `import_templates` |
| Claims | `register_agent`, `claim_task`, `renew_claim`, `release_task`, `list_claims` |
| Metrics | `ingest_metrics`, `log_activity`, `task_metrics`, `metrics_report` |
| Ops | `backup_db` |

Resources: `task://{id}`, `task://{id}/context`, `project://{slug}/backlog`,
`project://{slug}/notes`, `project://{slug}/specs`, `project://{slug}/claims`.

The five task tools answer a **list** as well as a single row — `get_task(ids)`,
`update_task(items)`, `link_tasks(edges)`, `add_note(notes)` and
`change_status(items, patch?, dry_run?)` — because an agent pays per round trip,
not per byte: one bulk ack replaces twenty turns of a 150–250 k-token context.
A batch is best-effort per item (own savepoint), writes one summary audit note
and caps at 100 rows. `change_status` also returns `next` (the targets the role
may reach), and every task reference accepts a books-side id (`PM-A2`) besides
a UUID. See `docs/AGENT_API.md`, "One call instead of N".

### Agent economics tools

| Tool | Purpose |
|---|---|
| `economics_report` | Money view grouped by model/agent/task/project |
| `economics_summary` | Totals, human baseline, savings, ROI, `progress_money` |
| `cost_series` | Burn-rate series (`day`/`week`/`month`) |
| `list_prices` | Known prices (database first, then `prices.yaml`) |
| `sync_prices` | Apply the price list (dry run by default) |
| `set_model_price` | Create or update a price (never deletes) |
| `close_model_price` | Close a price by setting its end date |
| `set_project_economics` | Set the human rate, error price and supervision cost |

## Web API and dashboard

```bash
uv run taskhub-web          # FastAPI + dashboard on http://127.0.0.1:8000
```

| Endpoint | Description |
|---|---|
| `GET /healthz` | Liveness probe |
| `GET /api/projects` | Projects with per-status counters |
| `GET /api/projects/{slug}/status` | EVM, forecast and health |
| `GET /api/projects/{slug}/timeline` | Plan-vs-actual rows + dependency edges for the Gantt view |
| `GET /api/projects/{slug}/items?status=` | Work items (optionally filtered) |
| `GET /api/projects/{slug}/documents?type=` | Documents (optionally filtered) |
| `GET /api/projects/{slug}/claims` | Active claim leases |
| `GET /api/claims` | Active claims across projects |
| `GET /api/tasks/{id}` | Task context |
| `GET /api/metrics?project=&group_by=` | Aggregated metrics |
| `POST /api/metrics/ingest?dry_run=` | Singleton Cline ingest (preview or apply) |
| `GET /api/economics?project=&group_by=` | Money view of the agent usage |
| `GET /api/economics/summary?project=` | Totals, baseline, savings, ROI |
| `GET /api/economics/series?project=&bucket=` | Burn-rate series |
| `GET/POST /api/prices`, `POST /api/prices/close`, `POST /api/prices/sync` | Model price list |
| `GET/POST /api/subscriptions`, `DELETE /api/subscriptions/{provider}` | Flat monthly AI subscriptions |
| `GET /` | Single-page dashboard: tasks, timeline (Gantt), cost and claims/docs |

## Architecture

```
taskhub-mcp   — MCP server (stdio / streamable HTTP :7801)
taskhub-web   — FastAPI REST + dashboard (:8000)
taskhub       — CLI: init-db, list-projects, mcp-config, register-projects,
                import-all, import-notes, import-templates, export, backup,
                prices list|sync, economics
```

Processes over one database. Layout:

```
src/taskhub/
  config.py      pydantic-settings
  db.py          async engine / session
  models.py      SQLAlchemy 2.0 schema
  repo/           thin repositories over AsyncSession
  sources.py     declarative source config (reads sources.yaml)
  services/       scope, prioritizer, gates, claims, documents, templates,
                  evm, forecast, metrics, evaluation, backlog_importer,
                  note_importer (ledgers/notes/memory), export (post digest),
                  backup, metric_ingest, ingest_lock, timeline,
                  cost_estimator, economics, price_store, subscriptions
  prices.py       declarative model price list (prices.yaml)
  mcp/            FastMCP server, tools, resources
  api/            FastAPI REST + dashboard (static/index.html)
  cli.py          small human CLI
```

## Database

SQLite by default at `$TASKHUB_HOME/taskhub.db` (created by `init-db`). Override
with `TASKHUB_DB_URL`, or point it at PostgreSQL (`postgresql+asyncpg://…`).
Migrations are managed by Alembic.

## API authentication (M15)

Set `TASKHUB_TOKEN` to protect the REST API and the dashboard:

```bash
TASKHUB_TOKEN=secret uv run taskhub-web
```

The token is accepted either in the `X-TaskHub-Token` header or as
`Authorization: Bearer <token>`. Without a configured token the API
stays open, so a local setup keeps working unchanged.

Two paths stay open on purpose: `/healthz` (a health check that needs a
token cannot be used by Docker or a load balancer) and the API docs.

The dashboard asks for the token once (the **Token** button) and keeps it
for the session.

## The portfolio pseudo-project (M14)

The files at the root of the repositories tree (`INDEX.md`, `STATUS.md`,
`SUMMARY.md`, `portfolio_data.json`, ...) describe the whole portfolio
rather than one project. They are collected into a single pseudo-project
so they are reachable through the same tools as everything else.

Two rules keep it from confusing the rest of the system:

* it is **hidden** from the project listing — the dashboard shows real
  projects, not a fake entry;
* its slug is **reserved** — a real project cannot take the name.

```bash
uv run taskhub portfolio          # summary of the whole portfolio
```

## Note search (M13)

Notes are searched with **two complementary strategies**:

* the **full-text index** (FTS5 on SQLite) matches whole words and their
  prefixes — it is what keeps a search fast on a large note table;
* the **portable substring search** matches occurrences *inside* a word
  ("gres" in "Postgres"), which the index cannot match.

Both are used, so the results are the same as the plain substring search
used to be: the index adds speed, never different answers. The index is
created on `init-db` and is **optional** — on PostgreSQL (or a SQLite
built without FTS5) the substring search simply carries the query.

```bash
uv run taskhub reindex-notes   # rebuild the index from the notes table
```

## Agent economics (M11)

The economics layer answers two questions: **what did the agents cost?**
and **was that cheaper than doing it by hand?**

### Where the numbers come from

| Part | Source |
|---|---|
| Token cost | Recomputed from the price list (`src/taskhub/prices.yaml` → `model_price` table) |
| Reported cost | `Metric.cost_usd` as written by the tool — kept **separate** from the estimate |
| Error cost | `failures × TASKHUB_ERROR_COST_USD` (default `0`) |
| Supervision cost | Flat `TASKHUB_SUPERVISION_COST_USD` per project (default `0`) |
| Human baseline | `estimate_hours × human rate` — what the same work would cost a person |

Rates come from `TASKHUB_HUMAN_RATE_USD_PER_HOUR` (default `50`, a
**placeholder**) and can be overridden per project:

```json
{"config": {"economics": {"human_rate_usd_per_hour": 75, "error_cost_usd": 40}}}
```

### Rubles

USD stays the canonical currency. Setting `TASKHUB_RUB_PER_USD` adds a
ruble twin of every USD field (`token_cost_rub`, `total_cost_rub`,
`baseline_human_cost_rub`, …) to the summary, the report rows and the
burn series. Without the rate, no ruble fields appear at all.

```bash
TASKHUB_RUB_PER_USD=95 uv run taskhub economics --project demo --format summary
```

### Two rules that keep the numbers honest

1. **An unpriced model costs nothing *and is reported*.** `token_cost_usd`
   is `null`, the model lands in `unpriced_models`, and
   `unpriced_token_share` shows how much of the work is unaccounted for.
   Pricing unknown models at zero would silently understate the cost.
2. **Reported and estimated cost never overwrite each other.** Both are
   in every report, so a discrepancy with vendor billing stays visible.

### Prices

Prices live in `src/taskhub/prices.yaml` (declarative, override with
`TASKHUB_PRICES_FILE`) and are stored as **micro-USD per 1M tokens** —
integers, because the project forbids floats in monetary arithmetic and
SQLite cannot store `Decimal` natively.

```yaml
prices:
  - pattern: "claude-*"      # glob over Metric.model
    provider: anthropic
    input_usd_per_mtok: 3.0
    output_usd_per_mtok: 15.0
    valid_from: "2026-01-01T00:00:00"
```

The most specific pattern wins (exact name over glob); a closed price
(`valid_to`) stops applying but is never deleted.

```bash
uv run taskhub prices list            # database + bundled list
uv run taskhub prices sync             # dry run (default)
uv run taskhub prices sync --no-dry-run
```

### Money EVM

`project_status` and `evaluate_project` carry `progress_money` next to the
hourly `progress`. It is **not** the classic CPI: earned value is the
human baseline while actual cost is the real agent spend, so the index
answers *build-vs-buy*, not "are we inside the budget".

### Eval of the MCP tool contract

The MCP surface is covered by three layers, all deterministic:

| Layer | What runs | Command |
|---|---|---|
| 1 — pytest contract | Every case as a real `call_tool` invocation | `uv run pytest tests/test_eval_contract.py` |
| 2a — deterministic replay | promptfoo `exec:` provider, no model, no server | `make eval-mock` |
| 2b — real MCP calls | promptfoo `mcp` provider launches the TaskHub server | `make eval` |

The cases live in `eval/cases/tool_contract.jsonl` (single source of
truth); `scripts/build_promptfoo_cases.py` converts them for promptfoo.
Layer 2b needs `npm install` once (promptfoo is a dev dependency).

A second case set covers the ITSF tools — the wrappers over the
`idea-to-spec-framework` CLI:

| Layer | Command |
|---|---|
| 1 — pytest contract | `uv run pytest tests/test_itsf_contract.py` |
| 2a — deterministic replay | `make eval-mock-itsf` |
| 2b — real MCP calls | `make eval-itsf` (needs M-0.3: the tools must exist) |

The pytest layer has two levels: the contract's consistency (documentation
↔ cases ↔ implementation, always green) and its executability (real tool
calls, expected to fail until the tools are implemented). Both case sets
share one assertion file, `eval/assertions/contract.js`.

## Deployment (Docker)

```bash
docker compose up -d --build
# dashboard: http://127.0.0.1:8000
# MCP (streamable HTTP): http://127.0.0.1:7801
```

Two services share one SQLite database on the `taskhub-data` volume; backups go
to the `taskhub-backups` volume. The image is multi-stage and runs as a non-root
`app` user. For production, point `TASKHUB_DB_URL` at PostgreSQL (asyncpg is
already a dependency).

## Backup

```bash
uv run taskhub backup --keep 7      # online VACUUM INTO backup + retention
```

`backup_keep` (default 7) controls retention; `0` keeps every backup. The MCP
tool `backup_db(keep=...)` exposes the same behaviour.

## Testing

```bash
make test          # pytest (includes the slow, live-model cases)
make test-fast     # pytest -m "not slow" — what CI runs
make lint          # ruff check
make type-check    # mypy
make check         # lint + type-check + test
make secrets       # gitleaks: scan git history
make secrets-scan  # gitleaks: scan the working tree
```

Cases marked `slow` drive a real Ollama model and are skipped on CI
(`uv run pytest -q -m "not slow"`); they need `ollama` running locally.

Run `make help` (or just `make`) for all targets — install, init-db, test,
test-fast, lint, format, type-check, check, secrets, register-projects,
sync-dry, sync, audit, import, import-notes, export, backup, mcp, web,
docker-up/down.

## Design notes

- Soft archive only: nothing is deleted physically.
- Enum stored as text on SQLite (`native_enum=False`).
- JSON uses `JSONB` on PostgreSQL and `JSON` elsewhere.
- `WorkItem.due_at` is used for EVM planned value and lead time.

## Milestones

All planned milestones M1–M16 are complete. M16 added the project registry
sync (`sync-projects`, `audit-projects`, `move-project`, `archive-project`,
`discovery.exclude`) and the 2026-11 registry migration
(`docs/PROJECT_SYNC.md`). M17 adds requirements as graph nodes
(`WorkItemType.requirement`, graph reconciliation on import, requirement
coverage) and `import-backlog`. Since M17: agent subscriptions as a global flat
cost, a computed plan-vs-actual timeline (Gantt) served by the dashboard, and a
cross-process singleton for Cline ingestion. Suggested follow-ups: note
filtering in the dashboard and partitioned metrics for PostgreSQL.
