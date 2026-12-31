"""Engine sweeps belong to ordinary selection and run once in CI."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from scripts.ci_test_shards import load_duration_profile
from tests.helpers.child_environment import child_environment

ROOT = Path(__file__).resolve().parents[3]
NESTED_FILE = "tests/integration/pipeline/test_nested_loss_stop_and_crash.py"
STOP_FILE = "tests/integration/pipeline/test_stop_probe_sweep.py"
ANCHORS = {
    NESTED_FILE: (
        "test_a_stop_that_leaves_nothing_to_do_is_not_interrupted",
        "test_a_fault_at_any_read_resumes_with_new_objects_to_the_uninterrupted_result",
    ),
    STOP_FILE: (
        "test_a_stop_at_any_read_is_equal_resumable_or_declared",
        "test_the_sweep_sees_a_stop_that_is_not_recorded",
    ),
}


def _collect() -> set[str]:
    env = child_environment(PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "src"), str(ROOT / "elspeth-lints/src"))))
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--collect-only", "-n", "0", *ANCHORS],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return {line for line in result.stdout.splitlines() if any(line.startswith(f"{path}::") for path in ANCHORS)}


def _anchored(nodeids: set[str]) -> set[str]:
    selected = set()
    for path, functions in ANCHORS.items():
        for function in functions:
            anchor = f"{path}::{function}"
            matches = {nodeid for nodeid in nodeids if nodeid == anchor or nodeid.startswith(f"{anchor}[")}
            assert matches, f"No ordinary collection IDs for {anchor}"
            selected.update(matches)
    return selected


def test_engine_sweeps_remain_in_the_local_default_selection() -> None:
    engine_ids = _anchored(_collect())
    weights = load_duration_profile(ROOT).weights_ms
    missing = sorted(nodeid for nodeid in engine_ids if nodeid not in weights)
    assert not missing, f"The duration profile has no weight for these engine-sweep IDs: {missing}"
    light = sorted(nodeid for nodeid in engine_ids if weights[nodeid] <= 10_000)
    assert not light, f"These engine-sweep weights are not above 10 s: {light}"
