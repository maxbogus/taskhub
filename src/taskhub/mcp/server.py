"""FastMCP entry point for TaskHub.

The server answers with **one compact copy** of every payload, and publishes a
**thin** tool surface. Four levers do that, and all of them live here rather
than in the tools:

* ``structured_output=False`` on registration — no ``outputSchema`` per tool
  (it cost ~5 KB of every session's ``tools/list`` and forced a second copy of
  the data);
* ``call_tool`` is overridden to rebuild the reply through
  :func:`taskhub.mcp.reply.as_result` — compact JSON, no ``indent=2``, no
  per-item content blocks, no duplicated ``structuredContent``;
* ``list_tools`` publishes a one-line, markup-free description
  (:func:`taskhub.mcp.reply.publish_description`) instead of the docstring;
* ``list_tools`` strips pydantic's ``title`` keys and collapses
  ``anyOf: [X, null]`` unions (:func:`taskhub.mcp.reply.squash_nullable`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any, cast

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ContentBlock
from mcp.types import Tool as MCPTool

from taskhub.config import get_settings
from taskhub.db import dispose_engine, init_db
from taskhub.mcp import resources, tools
from taskhub.mcp.reply import as_result, publish_description, squash_nullable, strip_titles
from taskhub.services.ingest_lock import run_ingest_once

logger = logging.getLogger(__name__)

_settings = get_settings()


class TaskHubMCP(FastMCP):
    """FastMCP with compact, single-copy tool replies."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        """Run a tool and wrap its payload into one compact result.

        Args:
            name: Tool name.
            arguments: Tool arguments.

        Returns:
            A ``CallToolResult`` carrying the payload once.
        """

        result = await self._tool_manager.call_tool(
            name, arguments, context=self.get_context(), convert_result=False
        )
        payload = result if isinstance(result, CallToolResult) else as_result(result)
        # The lowlevel handler accepts a ``CallToolResult`` verbatim; the base
        # annotation is simply narrower than the protocol allows.
        return cast("Sequence[ContentBlock] | dict[str, Any]", payload)

    async def list_tools(self) -> list[MCPTool]:
        """Publish the tool surface without markup, title or null-branch noise."""

        definitions = await super().list_tools()
        for definition in definitions:
            definition.inputSchema = squash_nullable(strip_titles(definition.inputSchema))
            definition.description = publish_description(definition.description)
        return definitions


mcp = TaskHubMCP("taskhub", host=_settings.host, port=_settings.port)


def _register(fn: Any) -> Any:
    """Register a tool as unstructured: the payload is serialised by us."""

    return mcp.tool(structured_output=False)(fn)


_register(tools.create_task)
_register(tools.update_task)
_register(tools.link_tasks)
_register(tools.change_status)
_register(tools.get_workflow)
_register(tools.get_context)
_register(tools.get_task)
_register(tools.get_next_item)
_register(tools.list_projects)
_register(tools.find_project)
_register(tools.project_summary)
_register(tools.project_status)
_register(tools.evaluate_project)
_register(tools.forecast_project)
_register(tools.import_backlog)
_register(tools.backup_db)
_register(tools.ingest_metrics)
_register(tools.log_activity)
_register(tools.task_metrics)
_register(tools.metrics_report)
_register(tools.add_note)
_register(tools.search_notes)
_register(tools.upsert_document)
_register(tools.get_document)
_register(tools.list_documents)
_register(tools.list_templates)
_register(tools.apply_template)
_register(tools.import_templates)
_register(tools.register_agent)
_register(tools.claim_task)
_register(tools.renew_claim)
_register(tools.release_task)
_register(tools.list_claims)
_register(tools.list_tasks)
_register(tools.register_projects)
_register(tools.sync_projects)
_register(tools.project_audit)
_register(tools.move_project)
_register(tools.archive_project)
_register(tools.import_all_backlogs)
_register(tools.import_notes)
_register(tools.export_notes)
_register(tools.economics_report)
_register(tools.economics_summary)
_register(tools.cost_series)
_register(tools.list_prices)
_register(tools.sync_prices)
_register(tools.set_model_price)
_register(tools.close_model_price)
_register(tools.set_project_economics)
_register(tools.portfolio_summary)

mcp.resource("task://{item_id}")(resources.task_doc)
mcp.resource("task://{item_id}/context")(resources.task_context)
mcp.resource("project://{slug}/backlog")(resources.project_backlog)
mcp.resource("project://{slug}/specs")(resources.project_specs)
mcp.resource("project://{slug}/notes")(resources.project_notes)
mcp.resource("project://{slug}/claims")(resources.project_claims)


async def _startup_ingest() -> None:
    """Run the singleton Cline ingest once at startup, then free the engine.

    A fresh event loop runs before ``mcp.run`` creates its own, so the engine is
    disposed here: pooled connections belong to the loop that opened them.
    """

    try:
        await init_db()
        await run_ingest_once()
    except Exception:  # blind catch is deliberate: a scan must not block the server
        logger.warning("startup ingest failed", exc_info=True)
    finally:
        await dispose_engine()


def run() -> None:
    """Run the MCP server using the configured transport."""

    settings = get_settings()
    asyncio.run(_startup_ingest())
    if settings.transport == "http":
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")
