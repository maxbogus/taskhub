"""FastAPI REST API and single-page dashboard (M8)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from taskhub.config import get_settings
from taskhub.db import dispose_engine, init_db, session_scope
from taskhub.mcp import tools
from taskhub.prices import load_prices
from taskhub.services.ingest_lock import run_ingest_once
from taskhub.services.price_store import sync_prices as sync_prices_service
from taskhub.services.subscriptions import (
    delete_subscription,
    list_subscriptions,
    subscription_to_dict,
    upsert_subscription,
)

STATIC_DIR = Path(__file__).parent / "static"
# Uvicorn attaches handlers to its own loggers, not the root; using its error
# logger keeps the startup-ingest report visible in the server log.
logger = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create tables on startup and dispose the engine on shutdown."""

    await init_db()
    # Apply the declarative price list before serving, so `prices.yaml` edits
    # reach the database without a manual `taskhub prices sync` (idempotent).
    await _startup_prices_sync()
    # Kick off the singleton Cline ingest in the background: the dashboard need
    # not wait for a scan, and the file lock keeps a parallel MCP server from
    # repeating it.
    ingest_task = asyncio.create_task(_startup_ingest())
    try:
        yield
    finally:
        ingest_task.cancel()
        await asyncio.gather(ingest_task, return_exceptions=True)
        await dispose_engine()


async def _startup_ingest() -> None:
    """Best-effort Cline ingest at startup; it must never take the API down."""

    try:
        report = await run_ingest_once()
    except Exception:  # blind catch is deliberate: a scan must not crash the app
        logger.warning("startup ingest failed", exc_info=True)
        return
    logger.info(
        "startup ingest: status=%s scanned=%s new=%s updated=%s metrics=%s skipped=%s",
        report.get("status"),
        report.get("scanned"),
        report.get("sessions_created"),
        report.get("sessions_updated"),
        report.get("metrics_written"),
        report.get("skipped"),
    )


async def _startup_prices_sync() -> None:
    """Apply ``prices.yaml`` to the database at startup (idempotent, best-effort)."""

    try:
        specs = load_prices().to_specs()
        async with session_scope() as session:
            report = await sync_prices_service(session, specs, dry_run=False)
            await session.commit()
    except Exception:  # a price sync must never take the API down
        logger.warning("startup prices sync failed", exc_info=True)
        return
    logger.info(
        "startup prices sync: created=%s updated=%s unchanged=%s",
        report.created,
        report.updated,
        report.unchanged,
    )


app = FastAPI(title="TaskHub API", version="0.1.0", lifespan=lifespan)

#: Paths that stay reachable without a token.
#:
#: The liveness probe must stay open: a health check that needs a token
#: cannot be used by Docker or by a load balancer.
OPEN_PATHS = frozenset({"/healthz", "/docs", "/openapi.json", "/redoc"})

#: Header carrying the token.
TOKEN_HEADER = "X-TaskHub-Token"


def _presented_token(request: Request) -> str | None:
    """Read the token from the request headers.

    Both a dedicated header and the usual ``Authorization: Bearer`` are
    accepted, so a browser, a CLI and a proxy can all pass the token.

    Args:
        request: The incoming request.

    Returns:
        The token, or ``None`` when it was not presented.
    """
    direct = request.headers.get(TOKEN_HEADER)
    if direct:
        return direct.strip()
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


@app.middleware("http")
async def token_guard(request: Request, call_next: Callable[[Request], Awaitable[Any]]) -> Any:
    """Require the configured token for every endpoint but the probe.

    Without a configured token the API stays open, so a local setup
    keeps working unchanged; the guard only bites when the operator
    asked for it.
    """

    token = get_settings().token
    path = request.url.path
    if not token or path in OPEN_PATHS or path.startswith("/static"):
        return await call_next(request)

    presented = _presented_token(request)
    if presented != token:
        return JSONResponse(
            {"detail": "invalid or missing token"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await call_next(request)


async def _guard[T](awaitable: Awaitable[T]) -> T:
    """Translate domain ``ValueError`` into HTTP errors."""

    try:
        return await awaitable
    except ValueError as exc:
        message = str(exc)
        status = 404 if "not found" in message else 400
        raise HTTPException(status_code=status, detail=message) from exc


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness probe."""

    return {"status": "ok", "service": "taskhub"}


@app.get("/api/projects")
async def api_projects() -> list[dict[str, Any]]:
    """Projects with names and per-status counters for the dashboard.

    The MCP map is compact; the dashboard needs the human name and a stable
    ``by_status`` key (an empty map for a project with no items), so the REST
    view widens the projection and never leaks the absolute ``root_path``.
    """

    payload = await tools.list_projects(full=True)
    return [
        {
            "slug": project["slug"],
            "name": project.get("name", project["slug"]),
            "by_status": project.get("by_status", {}),
            "requirements": project.get("requirements", 0),
        }
        for project in payload["projects"]
    ]


@app.get("/api/projects/{slug}/status")
async def api_project_status(slug: str) -> dict[str, Any]:
    """EVM, forecast and health snapshot for one project."""

    return await _guard(tools.project_status(slug))


@app.get("/api/projects/{slug}/timeline")
async def api_project_timeline(slug: str) -> dict[str, Any]:
    """Plan-vs-actual rows and dependency edges for the Gantt view."""

    return await _guard(tools.project_timeline(slug))


@app.get("/api/projects/{slug}/items")
async def api_project_items(
    slug: str,
    status: str | None = None,
    limit: int = 20,
    offset: int = 0,
    include_requirements: bool = False,
) -> list[dict[str, Any]]:
    """One page of work items for a project.

    The MCP tool answers with ``{items, count, truncated, next_offset}`` and a
    narrow default projection (``id, title, status, priority``); the REST
    endpoint keeps the plain list its callers already parse and widens the
    projection to the columns the dashboard renders. Requirements are reference
    nodes, so they stay hidden unless ``include_requirements`` is set — the same
    contract as the MCP tool.
    """

    page = await _guard(
        tools.list_tasks(
            slug,
            status=status,
            limit=limit,
            offset=offset,
            # The default projection plus the columns the dashboard renders.
            fields=[*tools.LISTED_FIELDS, "type", "estimate_hours", "due_at"],
            include_requirements=include_requirements,
        )
    )
    items: list[dict[str, Any]] = page["items"]
    return items


@app.get("/api/projects/{slug}/documents")
async def api_project_documents(slug: str, type: str | None = None) -> list[dict[str, Any]]:
    """Documents for a project, optionally filtered by type."""

    return await _guard(tools.list_documents(slug, type=type))


@app.get("/api/projects/{slug}/claims")
async def api_project_claims(slug: str) -> list[dict[str, Any]]:
    """Active claim leases for a project."""

    return await _guard(tools.list_claims(slug))


@app.get("/api/claims")
async def api_claims() -> list[dict[str, Any]]:
    """Active claim leases across all projects."""

    return await tools.list_claims()


@app.get("/api/tasks/{item_id}")
async def api_task(item_id: str) -> dict[str, Any]:
    """Task context: item, parent, children, blockers and recent notes."""

    return await _guard(tools.get_context(item_id))


@app.get("/api/metrics")
async def api_metrics(
    project: str | None = None,
    group_by: str = "model",
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Aggregated token/cost/time metrics."""

    return await _guard(tools.metrics_report(project_slug=project, group_by=group_by, since=since))


@app.post("/api/metrics/ingest")
async def api_metrics_ingest(
    project: str | None = None,
    tasks_root: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run one Cline ingest under the singleton lock (the dashboard button)."""

    return await run_ingest_once(
        project_slug=project, tasks_root=tasks_root, limit=limit, dry_run=dry_run
    )


@app.get("/api/economics")
async def api_economics(
    project: str | None = None,
    group_by: str = "model",
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Money view of the agent usage, grouped by model/agent/task/project."""

    return await _guard(
        tools.economics_report(project_slug=project, group_by=group_by, since=since)
    )


@app.get("/api/economics/summary")
async def api_economics_summary(project: str | None = None) -> dict[str, Any]:
    """Totals, human baseline, savings, ROI and the money-scale EVM."""

    if not project:
        raise HTTPException(status_code=400, detail="project is required")
    return await _guard(tools.economics_summary(project))


@app.get("/api/economics/series")
async def api_economics_series(
    project: str | None = None,
    bucket: str = "day",
    since: str | None = None,
) -> dict[str, Any]:
    """Burn-rate series of the agent spend."""

    return await _guard(tools.cost_series(project_slug=project, bucket=bucket, since=since))


@app.get("/api/prices")
async def api_prices(model: str | None = None) -> list[dict[str, Any]]:
    """Known model prices (database first, then the bundled price list)."""

    return await tools.list_prices(model=model)


@app.post("/api/prices")
async def api_set_price(body: dict[str, Any]) -> dict[str, Any]:
    """Create or update the price of a model pattern."""

    return await _guard(
        tools.set_model_price(
            pattern=str(body.get("pattern") or ""),
            input_usd_per_mtok=float(body.get("input_usd_per_mtok") or 0),
            output_usd_per_mtok=float(body.get("output_usd_per_mtok") or 0),
            cache_read_usd_per_mtok=float(body.get("cache_read_usd_per_mtok") or 0),
            cache_write_usd_per_mtok=float(body.get("cache_write_usd_per_mtok") or 0),
            provider=body.get("provider") or None,
            valid_from=body.get("valid_from") or None,
        )
    )


@app.post("/api/prices/close")
async def api_close_price(body: dict[str, Any]) -> dict[str, Any]:
    """Close a price by setting its end date; the row is kept."""

    return await _guard(
        tools.close_model_price(str(body.get("pattern") or ""), str(body.get("valid_from") or ""))
    )


@app.post("/api/prices/sync")
async def api_sync_prices(dry_run: bool = False) -> dict[str, Any]:
    """Apply the declarative price list to the database."""

    return await _guard(tools.sync_prices(dry_run=dry_run))


@app.get("/api/subscriptions")
async def api_subscriptions() -> list[dict[str, Any]]:
    """Global flat monthly subscriptions."""

    async with session_scope() as session:
        rows = await list_subscriptions(session)
        return [subscription_to_dict(row) for row in rows]


@app.post("/api/subscriptions")
async def api_upsert_subscription(body: dict[str, Any]) -> dict[str, Any]:
    """Create or update a provider's flat monthly subscription."""

    async with session_scope() as session:
        try:
            row = await upsert_subscription(
                session,
                provider=str(body.get("provider") or ""),
                usd_per_month=float(body.get("usd_per_month") or 0),
                note=body.get("note") or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.commit()
        return subscription_to_dict(row)


@app.delete("/api/subscriptions/{provider}")
async def api_delete_subscription(provider: str) -> dict[str, Any]:
    """Soft-archive a provider's subscription."""

    async with session_scope() as session:
        deleted = await delete_subscription(session, provider)
        await session.commit()
        return {"provider": provider, "deleted": deleted}


@app.get("/", include_in_schema=False)
async def dashboard() -> FileResponse:
    """Serve the single-page dashboard."""

    return FileResponse(STATIC_DIR / "index.html")


def run() -> None:
    """Run the web process (``taskhub-web``)."""

    settings = get_settings()
    uvicorn.run(
        "taskhub.api.main:app",
        host=settings.host,
        port=settings.web_port,
        reload=False,
    )
