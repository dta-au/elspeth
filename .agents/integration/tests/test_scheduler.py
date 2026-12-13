"""scheduler.py: its control harness, then its mutants.

Run with: python -m pytest .agents/integration/tests -n 0"""

from integration_harness import DRIFT, SCHEDULER, check


def test_scheduler_controls(tmp_path):
    check("scheduler_controls.py", ["--scheduler", SCHEDULER, "--drift", DRIFT], [], tmp_path, "PASS")


def test_scheduler_mutants(tmp_path):
    check("mutants.py", ["--scheduler", SCHEDULER, "--drift", DRIFT], ["--tool", "scheduler"], tmp_path, "KILLED")
