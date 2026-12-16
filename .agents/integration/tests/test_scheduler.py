"""scheduler.py: its control harness, then its mutants, then a check of the mutants' crash detector.

Run with: python -m pytest .agents/integration/tests -n 0"""

import mutants
from integration_harness import DRIFT, SCHEDULER, check


def test_scheduler_controls(tmp_path):
    check("scheduler_controls.py", ["--scheduler", SCHEDULER, "--drift", DRIFT], [], tmp_path, "PASS")


def test_scheduler_mutants(tmp_path):
    check("mutants.py", ["--scheduler", SCHEDULER, "--drift", DRIFT], ["--tool", "scheduler"], tmp_path, "KILLED")


def test_crash_detector_reads_the_whole_output(tmp_path):
    """A planted crash whose message is longer than the harness's printed tail is still KILLED-BY-CRASH, not a kill;
    a real wrong-answer mutant (M03) is still KILLED."""
    with open(SCHEDULER) as f:
        src = f.read()
    tool = (src, ".py", "scheduler_controls.py", "--scheduler", ["--drift", DRIFT], str(tmp_path))
    anchor = 'line_fp = set(g.out("rev-list", "--first-parent", line).split())'
    crash = anchor + '; raise RuntimeError("x" * 700)'
    line, killed = mutants.run_one("MX a long-message crash", "K01-clean-fixture-exit0", anchor, crash, *tool)
    assert line.startswith("KILLED-BY-CRASH ") and not killed, line
    m03 = next(m for m in mutants.MUT if m[0].startswith("M03 "))
    line, killed = mutants.run_one(*m03, *tool)
    assert line.startswith("KILLED ") and killed, line
