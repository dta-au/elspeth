"""Local ordinary suite with bounded concurrency and fresh, partial collections.

Run via scripts/full-suite-gate.sh --local-shards COUNT --workers N. The
collector exits before any execution worker starts. Pytest owns selection and
outcomes. The parent checks native IDs at collection and completion because
JUnit display names alone cannot establish that every selected test ran.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from collections.abc import Generator, Iterator
from pathlib import Path
from threading import Event

import pytest

from scripts.ci_test_shards import LONG_RUN_CASES, DurationProfile, load_duration_profile, ordinary_assignment

# A signal during Popen must not lose the child before we can reap it.
_STOP = Event()

_ENGINE_SWEEP_ANCHORS = (
    "tests/integration/pipeline/test_nested_loss_stop_and_crash.py::test_a_stop_that_leaves_nothing_to_do_is_not_interrupted",
    "tests/integration/pipeline/test_nested_loss_stop_and_crash.py::test_a_fault_at_any_read_resumes_with_new_objects_to_the_uninterrupted_result",
    "tests/integration/pipeline/test_stop_probe_sweep.py::test_a_stop_at_any_read_is_equal_resumable_or_declared",
    "tests/integration/pipeline/test_stop_probe_sweep.py::test_the_sweep_sees_a_stop_that_is_not_recorded",
)

# CI runs these Landscape cases on separate jobs. The large SQLite cases
# each use their own tmp_path. Use local measurements for these independent
# cases missing from the shared profile. This never selects tests.
_SINK = "tests/unit/engine/test_sink_effect_returned_record_bound.py::"
_INDEPENDENT_MS = {
    # Local default JUnit at 0d6eda5e30 (completed cases in an interrupted run).
    LONG_RUN_CASES["no-escape"]: 306_625,
    LONG_RUN_CASES["reserve-actual-sources"]: 204_796,
    LONG_RUN_CASES["protected-formal-recovery"]: 593_449,
    # Local contracts + engine JUnit at d9f5ba4526, four workers.
    _SINK + "test_database_effect_over_many_rows_publishes_once_and_finalizes[7000]": 25_066,
    _SINK + "test_database_effect_over_many_rows_publishes_once_and_finalizes[10000]": 34_998,
    _SINK + "test_lost_database_commit_over_many_rows_reconciles_without_republishing[7000]": 25_639,
    _SINK + "test_lost_database_commit_over_many_rows_reconciles_without_republishing[10000]": 40_609,
    _SINK + "test_database_effect_attempt_storage_grows_linearly": 35_766,
    _SINK + "test_oversized_member_record_ends_response_lost": 37_332,
}


def _file(nodeid: str) -> str:
    path, _, name = nodeid.partition("::")
    if not name or not path.startswith("tests/") or not path.endswith(".py") or ".." in Path(path).parts:
        raise ValueError(f"Expected a test file and native pytest ID, got {nodeid!r}")
    return path


def plan_shards(nodeids: list[str], count: int, profile: DurationProfile) -> list[list[str]]:
    """Keep files together except for known independent long-running cases."""
    if not nodeids or len(nodeids) != len(set(nodeids)) or count < 1:
        raise ValueError("Expected a nonempty unique selection and positive shard count")

    def estimate(node: str) -> int:
        return profile.weights_ms.get(node, _INDEPENDENT_MS.get(node, profile.default_weight_ms))

    units = {}
    weights: Counter[str] = Counter()
    for node in nodeids:
        path = _file(node)
        unit = node if node in _INDEPENDENT_MS or node.partition("[")[0] in _ENGINE_SWEEP_ANCHORS else path
        units[node] = unit
        weights[unit] += estimate(node)
    size = min(count, len(weights))
    assignment = ordinary_assignment(list(weights), size, DurationProfile(1, weights, profile.sha256))
    groups: list[list[str]] = [[] for _ in range(size)]
    for node, unit in units.items():
        groups[assignment[unit]].append(node)
    return sorted(groups, key=lambda group: -sum(estimate(n) for n in group))


def validate_reports(expected: list[str], reports: dict[str, list[str]]) -> None:
    """Successful exit alone does not exclude pytest.exit(returncode=0)."""
    if len(expected) != len(reports) or set(expected) != reports.keys():
        raise ValueError("Completed IDs differ from the plan")
    for node, phases in reports.items():
        if phases not in (["setup", "call", "teardown"], ["skipped", "teardown"]):
            raise ValueError(f"Incomplete or duplicate test {node}: {phases}")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--local-shard-dir", type=Path, required=True)


def pytest_configure(config: pytest.Config) -> None:
    config.pluginmanager.register(_Recorder(config.getoption("local_shard_dir"), config.option.collectonly))


class _Recorder:
    def __init__(self, directory: Path, collecting: bool) -> None:
        self.directory = directory
        self.plan = None if collecting else json.loads((directory / "plan.json").read_text())
        self.phases: dict[str, list[str]] = defaultdict(list)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> Iterator[None]:
        yield
        if self.plan is None:
            return
        # Explicit file arguments can change conftest discovery. Check every
        # selected case in those files before narrowing the split sweeps.
        if Counter(i.nodeid for i in items) != Counter(self.plan["scope"]):
            raise pytest.UsageError("Local shard collection differs from the canonical file selection")
        wanted = set(self.plan["run"])
        dropped = [item for item in items if item.nodeid not in wanted]
        if dropped:
            config.hook.pytest_deselected(items=dropped)
            items[:] = [item for item in items if item.nodeid in wanted]

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection(self, session: pytest.Session) -> Generator[None, object, object]:
        # pytest_collection_finish also fires on interrupted collection. Only
        # publish the inventory after normal return from the whole hook.
        result = yield
        ids = [item.nodeid for item in session.items]
        if not ids or session.testscollected != len(ids):
            raise pytest.UsageError("Empty or incomplete local collection")
        (self.directory / "collected.json").write_text(json.dumps(ids))
        if self.plan is not None and Counter(ids) != Counter(self.plan["run"]):
            raise pytest.UsageError("Local shard did not collect its planned IDs")

        return result

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        phase = "skipped" if report.when == "setup" and report.skipped else report.when
        self.phases[report.nodeid].append(phase)

    def pytest_sessionfinish(self) -> None:
        (self.directory / "reports.json").write_text(json.dumps(self.phases))

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        # JUnit groups xfail with skip and xpass with pass. Preserve pytest's
        # own outcome categories so the gate reports the same totals as xdist.
        totals = {status: len(terminalreporter.stats.get(status, ())) for status in ("passed", "skipped", "xfailed", "xpassed")}
        (self.directory / "outcomes.json").write_text(json.dumps(totals))


def _launch(directory: Path, files: list[str]) -> subprocess.Popen[bytes]:
    base = directory.parents[1] / "bt-pytest" / directory.name
    base.mkdir(parents=True)
    roots = [Path.cwd() / "src", Path.cwd() / "elspeth-lints/src"]
    args = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "no:dotenv",
        "-n",
        "0",
        "-vv" if files else "-q",
        "-rfE",
        "-p",
        "scripts.local_pytest_shards",
        f"--local-shard-dir={directory}",
        "-o",
        "pythonpath=" + shlex.join(map(str, roots)),
        "-o",
        f"cache_dir={base / 'cache'}",
        f"--basetemp={base / 'work'}",
        f"--junitxml={directory / 'junit.xml'}",
    ]
    if not files:
        args += ["--collect-only", "tests/"]
    with (directory / "run.log").open("wb") as output:
        return subprocess.Popen([*args, *files], env=dict(os.environ, TMPDIR=str(base)), stdout=output, stderr=subprocess.STDOUT)


def _execute(root: Path, shards: list[list[str]], workers: int) -> bool:
    """One bounded pool, no nested xdist, retries or work after interruption."""
    by_file: dict[str, list[str]] = defaultdict(list)
    for group in shards:
        for node in group:
            by_file[_file(node)].append(node)
    pending = iter(enumerate(shards))
    active: dict[Path, subprocess.Popen[bytes]] = {}
    success = True
    try:
        while True:
            if _STOP.is_set():
                raise KeyboardInterrupt
            while len(active) < workers and not _STOP.is_set():
                job = next(pending, None)
                if job is None:
                    break
                index, ids = job
                directory = root / (f"{index:03d}" if ids else "collect")
                directory.mkdir()
                files = list(dict.fromkeys(map(_file, ids)))
                if ids:
                    scope = [node for path in files for node in by_file[path]]
                    (directory / "plan.json").write_text(json.dumps({"scope": scope, "run": ids}))
                active[directory] = _launch(directory, files)
            if not active:
                return success
            for directory, process in list(active.items()):
                rc = process.poll()
                if rc is None:
                    continue
                del active[directory]
                (directory / "exit").write_text(f"{rc}\n")
                print(f"{directory.name} exit={rc} log={directory / 'run.log'}", flush=True)
                # A process can die with the same status as a failed assertion.
                # Only keep scheduling if pytest completed the session.
                reports = directory / "reports.json"
                if rc not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED) or not reports.is_file():
                    raise ValueError(f"Abnormal worker exit {rc} in {directory.name}, stopping remaining work")
                if rc:
                    success = False
                elif directory.name != "collect":
                    validate_reports(shards[int(directory.name)], json.loads(reports.read_text()))
            if active:
                time.sleep(0.1)
    finally:
        for child in active.values():
            child.terminate()
        for directory, child in active.items():
            (directory / "exit").write_text(f"{child.wait()}\n")


def _combine(root: Path, shards: list[list[str]], success: bool) -> bool:
    combined = ET.Element("testsuites")
    counts: Counter[str] = Counter()
    for index, ids in enumerate([[], *shards], start=-1):
        directory = root / ("collect" if index < 0 else f"{index:03d}")
        try:
            suites = ET.parse(directory / "junit.xml").findall("testsuite")
            if not suites:
                raise ValueError("Missing JUnit suite")
            combined.extend(suites)
            if any(int(s.attrib["errors"]) or int(s.attrib["failures"]) for s in suites):
                success = False
                continue
            outcomes = json.loads((directory / "outcomes.json").read_text())
            total = sum(int(s.attrib["tests"]) for s in suites)
            if total != sum(outcomes.values()) or (ids and total != len(ids)):
                raise ValueError("JUnit total differs from pytest outcomes or planned IDs")
            counts.update(outcomes)
        except (OSError, ET.ParseError, KeyError, ValueError) as exc:
            print(f"Incomplete evidence for {directory}: {exc}", file=sys.stderr)
            success = False
    ET.ElementTree(combined).write(root.parent / "pytest-junit.xml", encoding="utf-8", xml_declaration=True)
    if success:
        print(", ".join(f"{count} {status}" for status, count in counts.items() if count), end=" ")
    return success


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args()
    if args.workers < 1 or args.shards < 1 or os.environ.get("PYTEST_ADDOPTS", "").strip():
        parser.error("Use positive workers and shards and unset PYTEST_ADDOPTS")
    start = time.monotonic()
    root = args.run_dir.resolve() / "pytest-shards"
    signal.signal(signal.SIGTERM, lambda *_: _STOP.set())
    signal.signal(signal.SIGINT, lambda *_: _STOP.set())
    try:
        root.mkdir()
        if not _execute(root, [[]], 1):
            return 1
        selected = json.loads((root / "collect/collected.json").read_text())
        shards = plan_shards(selected, args.shards, load_duration_profile(Path.cwd()))
        if any(not group for group in shards) or Counter(node for group in shards for node in group) != Counter(selected):
            raise ValueError("Local shards do not partition the default selection")
        print(f"{len(selected)} selected, {len(shards)} shards, up to {args.workers} workers", flush=True)
        success = _execute(root, shards, args.workers)
        if _combine(root, shards, success) and not _STOP.is_set():
            print(f"in {time.monotonic() - start:.2f}s")
            return 0
    except (OSError, ValueError) as exc:
        print(f"Local shard gate failed: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
