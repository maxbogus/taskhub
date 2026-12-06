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

    Pydantic emits a ``title`` for every property; the 51-tool surface carries
    233 of them (~6 KB) and no client reads a single one.
    """

    if isinstance(schema, dict):
        return {key: strip_titles(value) for key, value in schema.items() if key != "title"}
    if isinstance(schema, list):
        return [strip_titles(entry) for entry in schema]
    return schema


def squash_nullable(schema: Any) -> Any:
    """Collapse ``anyOf: [X, {"type": "null"}]`` into a plain ``X``.

    An ``Optional[str]`` argument is published as a two-branch union plus
    ``"default": null`` — three keys that tell the caller what it already
    knows: omit the argument and it is null. 31 of 51 tools carried that
    union, ~2 KB of every session's ``tools/list``. The Python signature keeps
    ``str | None = None``, so an explicit ``null`` is still accepted.
    """

    if isinstance(schema, dict):
        branches = schema.get("anyOf")
        if isinstance(branches, list):
            rest = [
                branch
                for branch in branches
                if not (isinstance(branch, dict) and branch.get("type") == "null")
            ]
            if len(rest) == 1 and len(rest) < len(branches) and isinstance(rest[0], dict):
                merged = {
                    key: value for key, value in schema.items() if key not in {"anyOf", "default"}
                }
                merged.update(rest[0])
                return squash_nullable(merged)
        return {
            key: squash_nullable(value)
            for key, value in schema.items()
            if not (key == "default" and value is None)
        }
    if isinstance(schema, list):
        return [squash_nullable(entry) for entry in schema]
    return schema


#: How long a published tool description may be.
DESCRIPTION_LIMIT = 140


def publish_description(docstring: str | None, limit: int = DESCRIPTION_LIMIT) -> str:
    """Turn a docstring into the single line the tool list shows.

    FastMCP publishes the whole docstring as the tool ``description``: RST
    markup (double backticks), the indentation of a multi-paragraph body and
    the trailing newline all travel to the model in every session. The
    docstring stays for the developer; the wire carries the first paragraph,
    stripped to plain words and cut at a word boundary.

    Args:
        docstring: The function's docstring, possibly empty.
        limit: Maximum length of the published line.

    Returns:
        One line, no markup, no trailing whitespace.
    """

    if not docstring:
        return ""
    first = docstring.strip().split("\n\n")[0]
    collapsed = " ".join(first.replace("``", "").replace("`", "").split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit].rsplit(" ", 1)[0].rstrip(",;:") or collapsed[:limit]
    return cut if cut.endswith(".") else f"{cut}."
