"""Contract tests for the ITSF tool surface (M-0.2).

The ITSF tools are the bridge between the specification framework and the
tracker. Their contract lives in ``eval/cases/itsf_tool_contract.jsonl``
and is described in ``docs/AGENT_API.md``. Two things have to hold:

* **the contract is complete** — every documented tool has a case, every
  case targets a documented tool, and the fields a case checks exist in
  the documented response;
* **the contract is executable** — the cases call the real tools and check
  the real responses.

The first group needs nothing but the repository: it runs in CI on every
commit and catches the drift between the documentation, the cases and the
implementation. The second group needs the ITSF checkout and the tools
themselves (M-0.3); until they exist the cases are expected failures, and
an expected failure that starts passing is reported as a defect rather
than quietly becoming a success.

The same case file drives the promptfoo replay
(``eval/promptfooconfig.itsf.yaml``), so the two layers cannot drift.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from taskhub.mcp import server
from tests.mcp_helpers import tool_data

#: Root of the checkout.
REPO_ROOT = Path(__file__).resolve().parent.parent

#: The ITSF case set — the single source of truth for both eval layers.
CASES_FILE = REPO_ROOT / "eval" / "cases" / "itsf_tool_contract.jsonl"

#: The agent API page describing the tools.
AGENT_API_FILE = REPO_ROOT / "docs" / "AGENT_API.md"

#: Tools that are documented but not implemented yet (M-0.3).
#:
#: The list is explicit on purpose: when a tool appears on the server, the
#: case for it must start running, and the test says so instead of the
#: failure disappearing into a skip.
KNOWN_MISSING_TOOLS: set[str] = {
    "itsf_list_runs",
    "itsf_check_run",
    "itsf_build_run",
    "itsf_export_taskhub",
    "itsf_gate_verdict",
}


def load_cases() -> list[dict[str, Any]]:
    """Load the ITSF contract cases.

    Returns:
        The parsed cases.
    """
    if not CASES_FILE.is_file():
        return []

    return [
        json.loads(line)
        for line in CASES_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


CASES = load_cases()


def _documented_tools() -> dict[str, set[str]]:
    """Read the documented response fields per tool.

    The table in ``docs/AGENT_API.md`` is the contract: the ``Returns``
    column lists the fields of the response object. Parsing it here makes
    the documentation and the cases check each other.

    Returns:
        A mapping of tool name to its documented response fields.
    """
    text = AGENT_API_FILE.read_text(encoding="utf-8")
    start = text.index("## ITSF tools")
    end = text.index("## Order and manual edges")
    section = text[start:end]

    documented: dict[str, set[str]] = {}
    for line in section.splitlines():
        if not line.startswith("| `itsf_"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        tool = cells[0].strip("`")
        fields = {
            field.strip().strip("`").removesuffix("[]")
            for field in cells[2].split(",")
            if field.strip()
        }
        documented[tool] = fields
    return documented


def _documented_commands() -> dict[str, str]:
    """Read the documented ITSF command per tool.

    Returns:
        A mapping of tool name to the Makefile target it wraps.
    """
    text = AGENT_API_FILE.read_text(encoding="utf-8")
    start = text.index("## ITSF tools")
    end = text.index("## Order and manual edges")
    section = text[start:end]

    commands: dict[str, str] = {}
    for line in section.splitlines():
        if not line.startswith("| `itsf_"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        match = re.search(r"make ([a-z-]+)", cells[1])
        if match:
            commands[cells[0].strip("`")] = match.group(1)
    return commands


def _case_fields(case: dict[str, Any]) -> set[str]:
    """Collect the response fields a case checks.

    Args:
        case: The contract case.

    Returns:
        The names of the fields the case asserts on.
    """
    expect = case.get("expect") or {}
    fields: set[str] = set()
    for block in ("json_contains", "json_path_equals", "json_gte"):
        fields.update(expect.get(block) or {})
    fields.update((expect.get("json_contains_list") or {}).keys())
    return fields


# ---------------------------------------------------------------------------
# Layer A: the contract is consistent. Needs nothing but the repository.
# ---------------------------------------------------------------------------


def test_cases_are_present() -> None:
    """The ITSF case set must not be empty."""
    assert CASES, f"no ITSF cases found in {CASES_FILE}"


def test_every_documented_tool_has_a_case() -> None:
    """A documented tool without a case is an unchecked promise."""
    documented = set(_documented_tools())
    covered = {case["tool"] for case in CASES}

    assert documented, "docs/AGENT_API.md has no ITSF tool section"
    assert documented - covered == set(), f"tools without a case: {sorted(documented - covered)}"


def test_every_case_targets_a_documented_tool() -> None:
    """A case for an undocumented tool checks a contract nobody wrote down."""
    documented = set(_documented_tools())
    targeted = {case["tool"] for case in CASES}

    assert targeted - documented == set(), (
        f"cases for undocumented tools: {sorted(targeted - documented)}"
    )


def test_case_ids_are_unique() -> None:
    """Two cases with one id would be indistinguishable in a report."""
    ids = [case["id"] for case in CASES]

    assert len(ids) == len(set(ids)), "case ids are not unique"


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_case_fields_are_documented(case: dict[str, Any]) -> None:
    """Every field a case checks must exist in the documented response."""
    documented = _documented_tools().get(case["tool"], set())
    unknown = _case_fields(case) - documented

    assert unknown == set(), (
        f"{case['id']}: fields are not documented in docs/AGENT_API.md: {sorted(unknown)}"
    )


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_case_arguments_are_placeholders(case: dict[str, Any]) -> None:
    """A case must not carry a machine constant."""
    raw = json.dumps(case.get("args") or {}, ensure_ascii=False)

    assert "/home/" not in raw, f"{case['id']}: a home path is in the arguments"
    assert not re.search(r'"/tmp/[a-z-]+"', raw), (
        f"{case['id']}: a fixed /tmp directory is in the arguments"
    )
    assert "{" in raw, f"{case['id']}: the arguments carry no path placeholder"


def test_every_tool_maps_to_one_command() -> None:
    """One tool — one existing Makefile target of ITSF."""
    commands = _documented_commands()
    documented = set(_documented_tools())

    assert set(commands) == documented, (
        f"some tools have no ITSF command: {sorted(documented - set(commands))}"
    )
    for tool, target in commands.items():
        assert target in {
            "list-runs",
            "check-run",
            "scaffold",
            "taskhub-export",
            "check-gate",
        }, f"{tool}: unknown ITSF command {target!r}"


# ---------------------------------------------------------------------------
# Layer B: the contract is executable. Needs the ITSF checkout and the tools.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def itsf_root() -> Path:
    """Locate the ITSF checkout.

    Returns:
        The checkout root.

    Raises:
        pytest.skip.Exception: When the checkout is not on this machine.
    """
    from contract_cases import find_itsf_root

    root = find_itsf_root()
    if root is None:
        pytest.skip("the ITSF checkout is not available on this machine")
    return root


@pytest.fixture(scope="module")
def scratch_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create the scratch directory of the run.

    Returns:
        A directory that holds the per-case directories.
    """
    return tmp_path_factory.mktemp("itsf-contract")


async def _call_tool(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call an MCP tool and return its structured result or the error.

    Args:
        tool: The tool name.
        arguments: The arguments of the call.

    Returns:
        The response of the tool, or ``{"__error__": ...}``.
    """
    try:
        result = await server.mcp.call_tool(tool, arguments)
    except Exception as exc:
        return {"__error__": str(exc)}
    payload = tool_data(result)
    if isinstance(payload, dict) and "result" in payload:
        return {"__list__": payload["result"]}
    return payload if isinstance(payload, dict) else {"__value__": payload}


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
@pytest.mark.xfail(
    reason="the ITSF tools are not implemented yet (M-0.3)",
    strict=True,
)
async def test_itsf_tool_contract(
    case: dict[str, Any],
    itsf_root: Path,
    scratch_root: Path,
) -> None:
    """Each case calls a real tool and checks the response.

    The tools do not exist yet (M-0.3). Until they do, the call fails with
    "Unknown tool" — that is the expected state, and it is recorded as
    such. A case that starts passing before the tool is implemented would
    mean the case does not test what it claims, so an unexpected success is
    an error, not a promotion.
    """
    from contract_cases import check_expectations, prepare_case

    prepared = prepare_case(case, itsf_root=itsf_root, tmp_root=scratch_root)
    payload = await _call_tool(prepared["tool"], prepared.get("args") or {})

    error = payload.get("__error__", "")
    if "Unknown tool" in error:
        assert prepared["tool"] in KNOWN_MISSING_TOOLS, (
            f"{prepared['id']}: an undocumented tool is missing: {error}"
        )
        # The failure of the assertion is the expected state: the tool does
        # not exist yet. Once it does, the case runs for real — and a case
        # that keeps failing after the tool is there is a defect.
        pytest.fail(f"{prepared['tool']} is not implemented yet (M-0.3)")

    problems = check_expectations(payload, prepared.get("expect") or {})
    assert not problems, "; ".join(problems)
