#!/usr/bin/env python3
"""Convert the MCP contract cases into promptfoo test files.

``eval/cases/tool_contract.jsonl`` is the single source of truth: the
pytest contract (``tests/test_eval_contract.py``) reads it directly.
Promptfoo, however, expects each test case to carry a ``vars`` block and
treats unknown top-level keys as an error, so the cases are converted
here into the shape promptfoo understands.

The whole contract travels in one JSON string (``vars.contract``)
because promptfoo flattens arrays in ``vars`` — the same reason the
donor harnesses (``school21intensive3``, ``architectureKata``) keep their
contract in a single string.

Several case files may be converted: each source gets its own promptfoo
file, because one promptfoo run has one provider allowlist. The ITSF
tools live in their own set (``itsf_tool_contract.jsonl``) — they call
the framework CLI, not the tracker, and mixing them would put unrelated
tools in one allowlist.

Usage:
    python scripts/build_promptfoo_cases.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

#: Source case files and their promptfoo targets.
#:
#: One source per target: the pytest contract reads the sources directly,
#: promptfoo reads the generated files.
CASE_SETS: dict[str, str] = {
    "tool_contract.jsonl": "tool_contract.promptfoo.jsonl",
    "itsf_tool_contract.jsonl": "itsf_tool_contract.promptfoo.jsonl",
}


def convert(case: dict[str, Any]) -> dict[str, Any]:
    """Convert one contract case into a promptfoo test case.

    Args:
        case: The contract case.

    Returns:
        The promptfoo test case.
    """
    return {
        "description": case.get("description", case.get("id", "")),
        "vars": {
            "case_id": str(case.get("id", "")),
            "contract": json.dumps(case, ensure_ascii=False),
        },
    }


def main(argv: list[str]) -> int:
    """Write the promptfoo test files.

    A missing source is reported and skipped, not fatal: the case sets are
    independent, and one absent set must not stop the other from being
    generated.

    Args:
        argv: Unused.

    Returns:
        0 on success, 1 when no source file was found at all.
    """
    cases_dir = ROOT / "eval" / "cases"
    written = 0
    found = 0
    for source_name, target_name in CASE_SETS.items():
        source = cases_dir / source_name
        if not source.is_file():
            print(f"source not found, skipped: {source}", file=sys.stderr)
            continue
        found += 1
        cases = [
            json.loads(line)
            for line in source.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        lines = [json.dumps(convert(case), ensure_ascii=False) for case in cases]
        (cases_dir / target_name).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"wrote {len(lines)} cases to {target_name}")
        written += len(lines)
    if not found:
        print("no case sets found", file=sys.stderr)
        return 1
    print(f"total: {written} cases")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
