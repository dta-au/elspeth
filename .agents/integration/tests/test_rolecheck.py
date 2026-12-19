"""rolecheck.py: its control harness and its mutants."""

from integration_harness import ROLECHECK, check


def test_rolecheck_controls(tmp_path):
    check("rolecheck_controls.py", ["--rolecheck", ROLECHECK], [], tmp_path, "PASS")


def test_rolecheck_mutants(tmp_path):
    check("mutants.py", ["--rolecheck", ROLECHECK], ["--tool", "rolecheck"], tmp_path, "KILLED")
