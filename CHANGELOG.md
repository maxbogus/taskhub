# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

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
