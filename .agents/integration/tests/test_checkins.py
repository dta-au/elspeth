"""checkins.py: its control harness and its mutants."""

from integration_harness import CHECKINS, check


def test_checkins_controls(tmp_path):
    check("checkins_controls.py", ["--checkins", CHECKINS], [], tmp_path, "PASS")


def test_checkins_mutants(tmp_path):
    check("mutants.py", ["--checkins", CHECKINS], ["--tool", "checkins"], tmp_path, "KILLED")
