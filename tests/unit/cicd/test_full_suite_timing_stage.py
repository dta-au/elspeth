"""The local timing stage is serial, selects exactly CI's timing job and keeps its own JUnit evidence."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "full-suite-gate.sh"
CI = REPO / ".github" / "workflows" / "ci.yaml"


def _ci_timing_expression() -> str:
    """The marker expression of CI's timing job (the only ci.yaml -m ending in timing_sensitive)."""
    found = re.findall(r'-m "([^"]*\btiming_sensitive)"', CI.read_text(encoding="utf-8"))
    assert len(found) == 1, found
    return found[0]


def _assert_timing_stage_contract(source: str, ci_expression: str) -> None:
    assert 'STAGES="ruff,pytest";' in source
    assert 'case "$s" in ruff|mypy|contracts|lints|pytest|timing|testcontainer)' in source
    markers = [line for line in source.splitlines() if line.startswith("TIMING_MARKERS=")]
    assert len(markers) == 1
    assert markers[0] == f'TIMING_MARKERS="{ci_expression}"'
    assignments = [line for line in source.splitlines() if line.startswith("CMD_OF[timing]=")]
    assert len(assignments) == 1
    command = assignments[0].removeprefix('CMD_OF[timing]="').removesuffix('"')
    args = shlex.split(command)
    assert args[:4] == ["$PY", "-m", "pytest", "tests/"]
    assert args.count("-m") == 2  # Python module invocation and pytest marker selection.
    assert args[args.index("-m", 2) + 1] == "$TIMING_MARKERS"
    assert args.count("-n") == 1
    assert args[args.index("-n") + 1] == "0"
    assert "--junitxml=<run-dir>/timing-junit.xml" in args
    assert "--basetemp=<run-dir>/bt-timing" in args
    assert "-v" not in args
    assert "$PYTEST_ARGS" not in args


def test_ci_has_one_timing_expression_that_excludes_testcontainer() -> None:
    expression = _ci_timing_expression()
    assert "not testcontainer" in expression  # why bare -m timing_sensitive is not the CI selection


def test_local_timing_stage_matches_ci() -> None:
    _assert_timing_stage_contract(SCRIPT.read_text(encoding="utf-8"), _ci_timing_expression())


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ('STAGES="ruff,pytest";', 'STAGES="ruff,pytest,timing";'),
        ("pytest|timing|testcontainer)", "pytest|testcontainer)"),
        ("-m '$TIMING_MARKERS' -n 0", "-m '$TIMING_MARKERS' -n 12"),
        ("-m '$TIMING_MARKERS' -n 0", "-m timing_sensitive -n 0"),
        ("and not live_provider and timing_sensitive", "and timing_sensitive"),
        ("--junitxml=<run-dir>/timing-junit.xml", ""),
        ("--basetemp=<run-dir>/bt-timing ", ""),
        ("-q -rfE --basetemp=<run-dir>/bt-timing", "-v --basetemp=<run-dir>/bt-timing"),
    ],
    ids=["default-stage-drift", "stage-rejected", "parallel", "bare-marker", "ci-drift", "missing-junit", "no-basetemp", "verbose"],
)
def test_local_timing_stage_contract_rejects_broken_fixture(original: str, replacement: str) -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    expression = _ci_timing_expression()
    _assert_timing_stage_contract(source, expression)
    assert original in source
    with pytest.raises(AssertionError):
        _assert_timing_stage_contract(source.replace(original, replacement), expression)


def test_ci_drift_is_caught_from_the_ci_side() -> None:
    """Mutate ci.yaml's expression instead of the gate's: the contract must go red."""
    source = SCRIPT.read_text(encoding="utf-8")
    with pytest.raises(AssertionError):
        _assert_timing_stage_contract(source, _ci_timing_expression().replace("not live_provider and ", ""))
