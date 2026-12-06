"""Helpers for reading MCP tool results in tests.

The server answers with a ``CallToolResult``: the compact JSON text sits in
``content`` and, only when ``TASKHUB_MCP_STRUCTURED=1``, the same data is also
returned in ``structuredContent``. Tests read the payload without caring which
of the two channels carries it.
"""

from __future__ import annotations

import json
from typing import Any

from mcp.types import CallToolResult


def tool_data(result: Any) -> Any:
    """Return the payload of a tool call as plain Python data.

    Args:
        result: Whatever ``FastMCP.call_tool`` returned.

    Returns:
        The parsed payload: ``structuredContent`` when present, otherwise the
        JSON text of the first content block.
    """

    if isinstance(result, tuple):  # legacy (unstructured, structured) pair
        return result[1]
    if isinstance(result, CallToolResult):
        if result.structuredContent is not None:
            return result.structuredContent
        return json.loads(tool_text(result)) if result.content else None
    return result


def tool_text(result: Any) -> str:
    """Return the text the client actually sees (the ``content`` blocks)."""

    if isinstance(result, CallToolResult):
        return "".join(
            block.text for block in result.content if getattr(block, "text", None) is not None
        )
    return json.dumps(result, ensure_ascii=False)


def tool_bytes(result: Any) -> int:
    """Size of the whole tool reply in bytes (content plus structured data)."""

    if isinstance(result, CallToolResult):
        size = len(tool_text(result).encode())
        if result.structuredContent is not None:
            size += len(json.dumps(result.structuredContent, ensure_ascii=False).encode())
        return size
    return len(json.dumps(result, ensure_ascii=False, default=str).encode())
