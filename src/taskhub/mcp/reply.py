"""Compact MCP replies: one copy, one line, no noise.

FastMCP serialises a ``dict``-returning tool **twice** — a pretty-printed copy
in ``content`` (one text block per list element, ``indent=2``) and the raw dict
in ``structuredContent``. A 100-item list therefore cost 190 KB, of which every
byte is billed twice and a quarter is indentation.

The server answers with a ``CallToolResult`` built here instead:

* ``content`` holds exactly one compact JSON line (UTF-8, no indentation);
* ``structuredContent`` is added only when ``TASKHUB_MCP_STRUCTURED=1``, so a
  programmatic client can opt into the typed channel while the default reply
  carries the data once.
"""

from __future__ import annotations

import json
import os
from typing import Any

from mcp.types import CallToolResult, TextContent

#: Values that switch a boolean environment flag on.
_TRUTHY = {"1", "true", "yes", "on"}


def structured_enabled() -> bool:
    """Whether replies also carry ``structuredContent``."""

    return os.environ.get("TASKHUB_MCP_STRUCTURED", "").strip().lower() in _TRUTHY


def compact_json(data: Any) -> str:
    """Serialise a payload as one compact UTF-8 line.

    ``ensure_ascii=False`` keeps Cyrillic as two bytes per character instead of
    six ``\\uXXXX`` bytes, ``separators`` drops the spaces, and ``default=str``
    keeps dates and enums serialisable without a custom encoder.
    """

    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)


def as_result(data: Any) -> CallToolResult:
    """Wrap a tool payload into a single-copy ``CallToolResult``.

    Args:
        data: What the tool returned (a ``dict`` for every paged read).

    Returns:
        A result whose ``content`` is one compact JSON line and whose
        ``structuredContent`` mirrors the data only when the opt-in flag is set.
        The structured channel accepts a mapping, so a bare list stays
        text-only.
    """

    structured = data if structured_enabled() and isinstance(data, dict) else None
    return CallToolResult(
        content=[TextContent(type="text", text=compact_json(data))],
        structuredContent=structured,
    )


def strip_titles(schema: dict[str, Any]) -> dict[str, Any]:
    """Drop pydantic's ``title`` keys from a JSON schema.

    Pydantic emits a ``title`` for every property; a 48-tool surface carries
    219 of them (~5 KB) and no client reads a single one.
    """

    if isinstance(schema, dict):
        return {key: strip_titles(value) for key, value in schema.items() if key != "title"}
    if isinstance(schema, list):
        return [strip_titles(entry) for entry in schema]
    return schema
