"""branch-drift.sh: its control harness (exit codes, report sections, the landed rule), then its mutants, then a check
of the mutants' crash detector.

Run with: python -m pytest .agents/integration/tests -n 0"""

import mutants
from integration_harness import DRIFT, SCHEDULER, check


def test_branch_drift_controls(tmp_path):
    check("drift_controls.py", ["--drift", DRIFT], [], tmp_path, "PASS")


def test_branch_drift_mutants(tmp_path):
    check("mutants.py", ["--scheduler", SCHEDULER, "--drift", DRIFT], ["--tool", "drift"], tmp_path, "KILLED")


def test_crash_detector_reads_the_whole_output(tmp_path):
    """A planted crash whose message is longer than the harness's printed tail is still KILLED-BY-CRASH, not a kill;
    a real wrong-answer mutant (DM1) is still KILLED."""
    with open(DRIFT) as f:
        src = f.read()
    tool = (src, ".sh", "drift_controls.py", "--drift", [], str(tmp_path))
    anchor = "def main():\n    if not os.path.isfile(reg):"
    crash = "def main():\n    raise RuntimeError('x' * 700)\n    if not os.path.isfile(reg):"
    line, killed = mutants.run_one("DMX a long-message crash", "D00a-clean-fixture-exit0", anchor, crash, *tool)
    assert line.startswith("KILLED-BY-CRASH ") and not killed, line
    dm1 = next(m for m in mutants.DRIFT_MUT if m[0].startswith("DM1 "))
    line, killed = mutants.run_one(*dm1, *tool)
    assert line.startswith("KILLED ") and killed, line
