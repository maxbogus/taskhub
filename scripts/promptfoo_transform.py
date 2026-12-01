"""Transform for promptfoo: turn a contract case into an MCP tool call.

The MCP provider of promptfoo expects the prompt to be a JSON payload
with a tool name and its arguments::

    {"tool": "economics_summary", "args": {"project_slug": "demo"}}

The case file keeps the contract in a nested ``expect`` block, so this
transform flattens the case into the two variables the provider needs:
``tool_call`` (the JSON payload) and ``expect`` (the contract to check).

The same file also backs the deterministic replay
(``scripts/mock_eval_provider.py``), so the case set stays the single
source of truth for both layers.

The ITSF case set uses two path placeholders (``{itsf_root}``,
``{tmp_root}``) instead of machine constants. They are resolved here with
the same helper the pytest contract uses (``scripts/contract_cases.py``),
so the two layers cannot resolve a case differently.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Paths are resolved from the file itself: promptfoo loads the module directly.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from contract_cases import prepare_case  # noqa: E402


def _case(vars_block: dict[str, Any]) -> dict[str, Any]:
    """Return the case contract from the test variables.

    The contract travels as one JSON string in ``vars.contract``: promptfoo
    flattens arrays inside ``vars``, so a structured contract would lose
    its lists.

    Args:
        vars_block: The variables of the test case.

    Returns:
        The case contract (empty when it cannot be read).
    """
    raw = vars_block.get("contract")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _needs_placeholders(args: Any) -> bool:
    """Tell whether the arguments still carry a path placeholder.

    Args:
        args: The arguments of the case.

    Returns:
        True when a placeholder is present.
    """
    if isinstance(args, str):
        return any(
            marker in args
            for marker in ("{itsf_root}", "{tmp_root}", "{case_root}", "{required_case_root}")
        )
    if isinstance(args, list):
        return any(_needs_placeholders(item) for item in args)
    if isinstance(args, dict):
        return any(_needs_placeholders(item) for item in args.values())
    return False


def _prepare(case: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve the placeholders of a case.

    Args:
        case: The case as stored in the jsonl file.

    Returns:
        The prepared case, or None when the ITSF checkout is not available:
        the caller then keeps the case as it is and the run reports a
        failure instead of a crash.
    """
    try:
        return prepare_case(case)
    except FileNotFoundError:
        return None


def transform_vars(vars_block: dict[str, Any]) -> dict[str, Any]:
    """Build the prompt variables for one case.

    Args:
        vars_block: The variables of the test case as promptfoo sees them.

    Returns:
        The variables to substitute into the prompt.
    """
    case = _case(vars_block)
    if not case:
        return {}

    args = case.get("args") or {}
    expect = case.get("expect") or {}

    # Path placeholders are resolved here, not in the config: the config must
    # not know about the machine, and a case must not store one. The same
    # helper the pytest contract uses does the work, so the two layers
    # cannot resolve a case differently.
    if _needs_placeholders(args):
        prepared = _prepare(case)
        if prepared is not None:
            args = prepared["args"]

    tool = str(case.get("tool", ""))
    result: dict[str, Any] = {
        "tool_call": json.dumps({"tool": tool, "args": args}, ensure_ascii=False),
        "expect": json.dumps(expect, ensure_ascii=False),
    }
    if case.get("id"):
        result["case_id"] = str(case["id"])
    if case.get("description"):
        result["description"] = str(case["description"])
    return result


def get_transform(vars_block: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Entry point for promptfoo (``transformVars``).

    Args:
        vars_block: The variables of the test case.
        context: The promptfoo context (unused).

    Returns:
        The variables to substitute into the prompt.
    """
    return transform_vars(vars_block)


if __name__ == "__main__":
    print(json.dumps(transform_vars({}), ensure_ascii=False))
