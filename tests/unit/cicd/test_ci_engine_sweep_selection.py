"""Engine sweeps belong to ordinary selection and run once in CI."""

from __future__ import annotations

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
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
EXCLUSION = ("-p", "scripts.ci_test_shards", "--ci-exclude-engine-long-run")


def _run_pytest(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    env = child_environment(PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "src"), str(ROOT / "elspeth-lints/src"))))
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(root),
            *extra,
            *ANCHORS,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _collect(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return _run_pytest(root, "--collect-only", "-n", "0", *extra)


def _collected(result: subprocess.CompletedProcess[str]) -> set[str]:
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


def _assert_integration_excludes_only_anchored(root: Path) -> None:
    default = _collected(_collect(root))
    excluded = _anchored(default)
    integration = _collected(_collect(root, *EXCLUSION))
    assert integration == default - excluded


def _write_fixture(root: Path, *, omit: str | None = None) -> set[str]:
    controls = set()
    for path, functions in ANCHORS.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        new_function = f"{functions[-1]}_new_case"
        controls.add(f"{path}::{new_function}")
        second_anchor = f"def {functions[1]}():\n    pass\n\n" if functions[1] != omit else ""
        file.write_text(
            "import pytest\n\n"
            f"@pytest.mark.parametrize('value', [0, 1])\ndef {functions[0]}(value):\n    pass\n\n"
            f"{second_anchor}"
            f"def {new_function}():\n    pass\n",
            encoding="utf-8",
        )
    return controls


def test_engine_sweeps_remain_in_the_local_default_selection() -> None:
    engine_ids = _anchored(_collected(_collect(ROOT)))
    weights = load_duration_profile(ROOT).weights_ms
    missing = sorted(nodeid for nodeid in engine_ids if nodeid not in weights)
    assert not missing, f"The duration profile has no weight for these engine-sweep IDs: {missing}"
    light = sorted(nodeid for nodeid in engine_ids if weights[nodeid] <= 10_000)
    assert not light, f"These engine-sweep weights are not above 10 s: {light}"


def test_integration_excludes_exactly_the_resolved_anchors() -> None:
    _assert_integration_excludes_only_anchored(ROOT)


def test_integration_keeps_new_functions_in_both_sweep_files(tmp_path: Path) -> None:
    controls = _write_fixture(tmp_path)
    assert _collected(_collect(tmp_path, *EXCLUSION)) == controls


def test_integration_shards_cover_each_file_once_after_sweep_exclusion(tmp_path: Path) -> None:
    controls = _write_fixture(tmp_path)
    files = list(ANCHORS)
    for i in range(12):
        path = f"tests/integration/test_part_{i}.py"
        (tmp_path / path).write_text("def test_first(): pass\ndef test_second(): pass\n", encoding="utf-8")
        files.append(path)
        controls.update((f"{path}::test_first", f"{path}::test_second"))

    def collect(count: int, index: int) -> list[str]:
        result = _collect(tmp_path, *EXCLUSION, f"--ci-shard-count={count}", f"--ci-shard-index={index}", *files[len(ANCHORS) :])
        assert result.returncode == 0, result.stdout + result.stderr
        return [line for line in result.stdout.splitlines() if line.startswith("tests/integration/") and "::" in line]

    assert Counter(collect(1, 0)) == Counter(controls)
    shards = [collect(3, index) for index in range(3)]
    assert all(shards)
    assert Counter(node for shard in shards for node in shard) == Counter(controls)
    assert Counter(path for shard in shards for path in {node.partition("::")[0] for node in shard}) == Counter(files)


@pytest.mark.parametrize(
    "options",
    [
        ("--ci-shard-count=3",),
        ("--ci-shard-index=0",),
        ("--ci-shard-count=3", "--ci-shard-index=3"),
        ("--ci-shard-count=3", "--ci-shard-index=0", "--ci-shard-report=report.json"),
        ("--ci-partition=ordinary",),
    ],
)
def test_integration_refuses_incomplete_shards_or_evidence_options(tmp_path: Path, options: tuple[str, ...]) -> None:
    _write_fixture(tmp_path)
    result = _collect(tmp_path, *EXCLUSION, *options)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr


def test_integration_refuses_an_anchor_deselected_by_default_markers(tmp_path: Path) -> None:
    _write_fixture(tmp_path)
    file = tmp_path / STOP_FILE
    name = ANCHORS[STOP_FILE][1]
    file.write_text(file.read_text(encoding="utf-8").replace(f"def {name}():", f"@pytest.mark.slow\ndef {name}():"), encoding="utf-8")
    result = _collect(tmp_path, *EXCLUSION)
    assert result.returncode == 4, result.stdout + result.stderr
    assert f"Missing engine sweep anchors after marker selection: {STOP_FILE}::{name}" in result.stderr


def _run_xdist(root: Path) -> subprocess.CompletedProcess[str]:
    return _run_pytest(root, "-n", "2", "--basetemp", str(root / "workers"), *EXCLUSION)


def _assert_missing_anchor_failure(result: subprocess.CompletedProcess[str], name: str) -> None:
    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, f"Expected pytest exit 1, got {result.returncode}\n{output}"
    assert f"Missing engine sweep anchors after marker selection: {STOP_FILE}::{name}" in output


def test_integration_refuses_a_missing_anchor_with_xdist(tmp_path: Path) -> None:
    name = ANCHORS[STOP_FILE][1]
    _write_fixture(tmp_path, omit=name)
    _assert_missing_anchor_failure(_run_xdist(tmp_path), name)


def test_integration_runs_with_intact_anchors_with_xdist(tmp_path: Path) -> None:
    _write_fixture(tmp_path)
    result = _run_xdist(tmp_path)
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr


def test_missing_anchor_check_rejects_xdist_internal_error(tmp_path: Path) -> None:
    name = ANCHORS[STOP_FILE][1]
    _write_fixture(tmp_path, omit=name)
    # Crash in the controller after it receives the worker's actual diagnostic.
    (tmp_path / "conftest.py").write_text(
        """\
from xdist import is_xdist_controller


class FailOnCollectionReport:
    def pytest_collectreport(self, report):
        if report.failed:
            raise RuntimeError(str(report.longrepr))


def pytest_sessionstart(session):
    if is_xdist_controller(session):
        session.config.pluginmanager.register(FailOnCollectionReport())
""",
        encoding="utf-8",
    )
    result = _run_xdist(tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.INTERNAL_ERROR, output
    assert f"Missing engine sweep anchors after marker selection: {STOP_FILE}::{name}" in output
    with pytest.raises(AssertionError, match="Expected pytest exit 1, got 3"):
        _assert_missing_anchor_failure(result, name)
