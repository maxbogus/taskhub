"""Shared helpers for the MCP tool contract case sets (M11, M-0.2).

The contract cases live in ``eval/cases/*.jsonl``. The pytest contract
(``tests/test_eval_contract.py``) and the promptfoo replay
(``eval/promptfooconfig*.yaml``) must read the *same* file: two copies of a
case set are two truths, and the drift shows up as a green run that checks
nothing.

This module holds the parts both layers need:

- loading a case set;
- resolving the two path placeholders (``{itsf_root}``, ``{tmp_root}``);
- checking a tool response against a case's ``expect`` block.

The placeholders exist because a case must not carry a machine constant. A
hardcoded ``output/`` or ``/tmp/itsf-scaffold`` is either wrong on another
machine or wrong on the second run of the same case, and the failure looks
like a broken tool instead of a broken fixture.

The module is deliberately free of TaskHub imports: promptfoo loads the
transform with the system interpreter, which has no project dependencies.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

#: Root of the checkout (the directory holding ``pyproject.toml``).
REPO_ROOT = Path(__file__).resolve().parent.parent

#: Directory with the case sets.
CASES_DIR = REPO_ROOT / "eval" / "cases"

#: Environment variable pointing at the ITSF checkout.
ITSF_ROOT_ENV = "TASKHUB_ITSF_ROOT"

#: Environment variable pointing at the scratch directory of an eval run.
TMP_ROOT_ENV = "TASKHUB_ITSF_EVAL_TMP"

#: Placeholder for the ITSF checkout in a case's arguments.
ITSF_ROOT_PLACEHOLDER = "{itsf_root}"

#: Placeholder for the scratch directory of a run in a case's arguments.
TMP_ROOT_PLACEHOLDER = "{tmp_root}"

#: Placeholder for the scratch directory of one case.
#:
#: Every case gets its own directory: two cases that shared one directory
#: would depend on the order of the run, and promptfoo runs cases in
#: parallel (``maxConcurrency`` defaults to 4). A case that must not depend
#: on its neighbours is the rule, not the exception.
CASE_ROOT_PLACEHOLDER = "{case_root}"

#: Placeholder for the scratch directory of the case a case depends on.
#:
#: A case that needs the state another case created (the second scaffold of
#: the same run) names that case in ``requires`` and points at this
#: placeholder. The dependency is then explicit instead of an accident of
#: the run order.
REQUIRED_CASE_ROOT_PLACEHOLDER = "{required_case_root}"


def load_cases(source_name: str) -> list[dict[str, Any]]:
    """Load one case set by file name.

    Args:
        source_name: File name inside ``eval/cases`` (e.g. ``tool_contract.jsonl``).

    Returns:
        The parsed cases; an empty list when the file is absent.
    """
    path = CASES_DIR / source_name
    if not path.is_file():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _looks_like_itsf(path: Path) -> bool:
    """Tell an ITSF checkout from a directory that merely shares its name.

    Args:
        path: Candidate directory.

    Returns:
        True when the directory holds the ITSF Makefile and its entry point.
    """
    return (path / "Makefile").is_file() and (path / "idea_to_spec_framework.py").is_file()


def find_itsf_root() -> Path | None:
    """Locate the ITSF checkout.

    The lookup order is the environment variable first, then the usual
    places under the repositories root. Nothing is hardcoded: a published
    package must not carry a personal path (``make check-public`` in ITSF
    checks the same rule).

    Returns:
        The checkout root, or None when it cannot be found.
    """
    configured = os.environ.get(ITSF_ROOT_ENV, "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_dir():
            return candidate.resolve()

    repositories = Path.home() / "Repositories"
    candidates = [
        repositories / "frameworks" / "idea-to-spec-framework",
        repositories / "idea-to-spec-framework",
    ]
    for parent in ("frameworks", "study", "workshops"):
        candidates.extend(sorted(repositories.glob(f"{parent}/*idea-to-spec-framework")))
    candidates.extend(sorted(repositories.glob("*idea-to-spec-framework")))

    for candidate in candidates:
        if _looks_like_itsf(candidate):
            return candidate.resolve()
    return None


def resolve_tmp_root(explicit: str | Path | None = None) -> Path:
    """Resolve the scratch directory of an eval run.

    Args:
        explicit: Directory to use; the environment variable and the system
            temporary directory are the fallbacks.

    Returns:
        The scratch directory (it is not created here).
    """
    if explicit:
        return Path(explicit).expanduser()
    configured = os.environ.get(TMP_ROOT_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(tempfile.gettempdir()) / "taskhub-itsf-eval"


def substitute(
    value: Any,
    itsf_root: str,
    tmp_root: str,
    case_root: str = "",
    required_case_root: str = "",
) -> Any:
    """Replace the path placeholders inside a case.

    Args:
        value: A value from the case: a string, a list or a mapping.
        itsf_root: Replacement for ``{itsf_root}``.
        tmp_root: Replacement for ``{tmp_root}``.
        case_root: Replacement for ``{case_root}``.
        required_case_root: Replacement for ``{required_case_root}``.

    Returns:
        The value with the placeholders replaced.
    """
    if isinstance(value, str):
        replaced = value.replace(ITSF_ROOT_PLACEHOLDER, itsf_root).replace(
            TMP_ROOT_PLACEHOLDER, tmp_root
        )
        if case_root:
            replaced = replaced.replace(CASE_ROOT_PLACEHOLDER, case_root)
        if required_case_root:
            replaced = replaced.replace(REQUIRED_CASE_ROOT_PLACEHOLDER, required_case_root)
        return replaced
    if isinstance(value, list):
        return [
            substitute(item, itsf_root, tmp_root, case_root, required_case_root) for item in value
        ]
    if isinstance(value, dict):
        return {
            key: substitute(item, itsf_root, tmp_root, case_root, required_case_root)
            for key, item in value.items()
        }
    return value


def prepare_case(
    case: dict[str, Any],
    *,
    itsf_root: str | Path | None = None,
    tmp_root: str | Path | None = None,
) -> dict[str, Any]:
    """Prepare one case for execution: placeholders are resolved.

    Each case gets its own scratch directory, named after the case id. Two
    cases sharing one directory would make the run order matter, and the
    runner is parallel — an order-dependent case fails at random.

    Args:
        case: The case as stored in the jsonl file.
        itsf_root: The ITSF checkout; discovered when omitted.
        tmp_root: The scratch directory; resolved when omitted.

    Returns:
        A copy of the case with the arguments resolved.

    Raises:
        FileNotFoundError: When the ITSF checkout cannot be found.
    """
    root = Path(itsf_root).expanduser() if itsf_root else find_itsf_root()
    if root is None:
        raise FileNotFoundError(
            f"не найден checkout ITSF: задайте {ITSF_ROOT_ENV} или положите фреймворк "
            "в ~/Repositories/frameworks/idea-to-spec-framework"
        )
    scratch = resolve_tmp_root(tmp_root)
    case_root = scratch / _safe_name(str(case.get("id", "case")))
    required_root = str(scratch / _safe_name(str(case.get("requires", ""))))
    prepared = dict(case)
    prepared["args"] = substitute(
        case.get("args") or {}, str(root), str(scratch), str(case_root), required_root
    )
    prepared["case_root"] = str(case_root)
    prepared["required_case_root"] = required_root
    return prepared


def _safe_name(value: str) -> str:
    """Turn a case id into a directory name.

    Args:
        value: The case identifier.

    Returns:
        A name that is safe to use as a path segment.
    """
    cleaned = "".join(char if char.isalnum() or char in "-_." else "-" for char in value)
    return cleaned.strip("-.") or "case"


def check_expectations(payload: dict[str, Any], expect: dict[str, Any]) -> list[str]:
    """Check a tool response against the expectation of a case.

    The checks are deterministic — presence, exact value, "at least" and
    "the list mentions this". A counter that depends on the content of a
    run is checked with ``json_gte``, because an exact number would make the
    case fail on any edit of the run instead of on a broken tool.

    Args:
        payload: The structured response of the tool.
        expect: The ``expect`` block of the case.

    Returns:
        The list of problems; empty means the contract holds.
    """
    problems: list[str] = []

    for key, value in expect.get("json_contains", {}).items():
        if key not in payload:
            problems.append(f"нет обязательного поля: {key}")
        elif payload[key] != value:
            problems.append(f"{key}: ожидалось {value}, получено {payload[key]}")

    for key, value in expect.get("json_path_equals", {}).items():
        if key not in payload:
            problems.append(f"нет поля: {key}")
        elif payload[key] != value:
            problems.append(f"{key}: ожидалось {value}, получено {payload[key]}")

    for key, value in expect.get("json_gte", {}).items():
        if key not in payload:
            problems.append(f"нет поля: {key}")
        elif isinstance(payload[key], bool) or not isinstance(payload[key], (int, float)):
            problems.append(f"{key}: ожидалось число, получено {payload[key]!r}")
        elif payload[key] < value:
            problems.append(f"{key}: ожидалось не меньше {value}, получено {payload[key]}")

    for key, needles in expect.get("json_contains_list", {}).items():
        items = payload.get(key)
        if not isinstance(items, list):
            problems.append(f"нет списка: {key}")
            continue
        for needle in needles:
            if not any(isinstance(item, str) and needle in item for item in items):
                problems.append(f"в {key} нет «{needle}»")

    return problems
