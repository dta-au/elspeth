"""branch-drift.sh: its control harness (exit codes, report sections, the landed rule), then its mutants.

Run with: python -m pytest .agents/integration/tests -n 0"""

from integration_harness import DRIFT, SCHEDULER, check


def test_branch_drift_controls(tmp_path):
    check("drift_controls.py", ["--drift", DRIFT], [], tmp_path, "PASS")


def test_branch_drift_mutants(tmp_path):
    check("mutants.py", ["--scheduler", SCHEDULER, "--drift", DRIFT], ["--tool", "drift"], tmp_path, "KILLED")
