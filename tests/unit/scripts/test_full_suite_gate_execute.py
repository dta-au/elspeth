"""full-suite-gate.sh --execute on a minimal tree: temp placement, cleanup, quiet logs and the box lock."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import pytest

from tests.helpers.child_environment import child_environment

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "full-suite-gate.sh"
CI = REPO / ".github" / "workflows" / "ci.yaml"


@pytest.fixture(autouse=True)
def isolated_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for scope in ("GLOBAL", "SYSTEM"):
        config = tmp_path / f"git-{scope.lower()}.config"
        config.write_text("", encoding="utf-8")
        monkeypatch.setenv(f"GIT_CONFIG_{scope}", str(config))
    monkeypatch.delenv("ELSPETH_GATE_LOG_DIR", raising=False)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _venv_uv() -> str:
    """The uv version recorded in the running venv's pyvenv.cfg (the venv every fixture tree links)."""
    cfg = (Path(sys.prefix) / "pyvenv.cfg").read_text(encoding="utf-8")
    return next(line.split("=", 1)[1].strip() for line in cfg.splitlines() if line.startswith("uv ="))


def _write_workflow(root: Path, uv_version: str, *, env: dict[str, str] | None = None) -> None:
    workflows = root / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    env_header = f"env: {json.dumps(env)}\n" if env is not None else ""
    (workflows / "ci.yaml").write_text(
        f"{env_header}"
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        f"      - uses: astral-sh/setup-uv@{'a' * 40}\n"
        "        with:\n"
        f'          version: "{uv_version}"\n',
        encoding="utf-8",
    )


def _tree(tmp_path: Path, test_body: str, *, name: str = "tree", pytest_ini: str = "") -> Path:
    """A committed tree the gate accepts: pyproject, both packages, a venv python and one test."""
    root = tmp_path / name
    for source, package in (("src", "elspeth"), ("elspeth-lints/src", "elspeth_lints")):
        (root / source / package).mkdir(parents=True)
        (root / source / package / "__init__.py").write_text("", encoding="utf-8")
    # The venv registers a pytest11 entry point inside the elspeth package; the gate's
    # PYTHONPATH puts this stub first, so the stub must provide that module too.
    (root / "src" / "elspeth" / "testing").mkdir()
    (root / "src" / "elspeth" / "testing" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "elspeth" / "testing" / "pytest_xdist_auto.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n" + pytest_ini, encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_one.py").write_text(test_body, encoding="utf-8")
    # Link the whole venv, as worktrees do: a lone python symlink outside the venv
    # does not find pyvenv.cfg, so it runs without the venv's site-packages.
    (root / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    # The gate refuses a venv built by another uv than CI's, so the tree's one workflow pins the uv that built
    # the linked venv.
    _write_workflow(root, _venv_uv())
    (root / ".gitignore").write_text(".venv\n.pytest_cache/\n__pycache__/\n", encoding="utf-8")
    _git(root, "init", "--quiet", "--initial-branch=task")
    _git(root, "config", "user.name", "Gate Test")
    _git(root, "config", "user.email", "gate@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "tree")
    return root


def _invoke_gate(
    root: Path,
    log_dir: Path,
    *args: str,
    script: Path = SCRIPT,
    from_cwd: bool = False,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    workers: str = "0",
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in child_environment().items() if k not in ("ELSPETH_JUDGE_METADATA_HMAC_KEY", "PYTHONPATH")}
    env.update(extra_env or {})
    root_args = [] if from_cwd else ["--root", str(root)]
    return subprocess.run(
        [str(script), "--workers", workers, *root_args, "--log-dir", str(log_dir), *args],
        cwd=root if from_cwd else cwd,
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=300,
    )


def _gate(
    root: Path, log_dir: Path, *extra: str, stages: str = "pytest", script: Path = SCRIPT, workers: str = "0"
) -> tuple[subprocess.CompletedProcess[str], Path]:
    result = _invoke_gate(root, log_dir, "--execute", "--stages", stages, *extra, script=script, workers=workers)
    runs = sorted(log_dir.iterdir())
    assert len(runs) == 1, result.stdout + result.stderr
    return result, runs[0]


PASSING = "def test_ok(tmp_path):\n    (tmp_path / 'x').write_text('x')\n"
FAILING = "def test_bad(tmp_path):\n    (tmp_path / 'x').write_text('x')\n    assert False\n"


def _gate_variant(tmp_path: Path, original: str, replacement: str) -> Path:
    source = SCRIPT.read_text(encoding="utf-8")
    assert source.count(original) == 1, f"expected exactly one gate anchor: {original!r}"
    script = tmp_path / SCRIPT.name
    script.write_text(source.replace(original, replacement, 1), encoding="utf-8")
    script.chmod(0o700)
    return script


def _ci_timing_expression() -> str:
    """The marker expression of CI's timing job (the only ci.yaml -m ending in timing_sensitive)."""
    found = re.findall(r'-m "([^"]*\btiming_sensitive)"', CI.read_text(encoding="utf-8"))
    assert len(found) == 1, found
    return found[0]


def test_ci_has_one_timing_expression_that_excludes_testcontainer() -> None:
    expression = _ci_timing_expression()
    assert "not testcontainer" in expression  # why bare -m timing_sensitive is not the CI selection


def _assert_timing_stage_contract(tmp_path: Path, script: Path, expected_expression: str | None = None) -> None:
    if expected_expression is None:
        expected_expression = _ci_timing_expression()
    record = tmp_path / "timing-options.json"
    root = _tree(
        tmp_path,
        f"""\
import json
import sys
from pathlib import Path

import pytest

@pytest.mark.timing_sensitive
def test_timing_options(pytestconfig):
    options = {{
        "executable": sys.executable,
        "argv": sys.argv,
        "selection": pytestconfig.args,
        "markers": pytestconfig.getoption("markexpr"),
        "workers": pytestconfig.getoption("numprocesses"),
        "basetemp": pytestconfig.getoption("basetemp"),
        "junit": pytestconfig.getoption("--junitxml"),
        "verbosity": pytestconfig.getoption("verbose"),
    }}
    Path({str(record)!r}).write_text(json.dumps(options), encoding="utf-8")
""",
        name="timing tree[1]",
        pytest_ini='markers = ["timing_sensitive: timing stage probe"]\n',
    ).resolve()
    extra_arg = "--maxfail=42"
    result, run = _gate(root, tmp_path / "timing logs", "--pytest-args", extra_arg, stages="timing", script=script, workers="3")
    assert result.returncode == 0, result.stdout + result.stderr + (run / "timing.log").read_text(encoding="utf-8")
    assert f"provenance  : elspeth -> {root / 'src/elspeth/__init__.py'}" in result.stdout
    options = json.loads(record.read_text(encoding="utf-8"))
    assert options["executable"] == str(root / ".venv" / "bin" / "python"), "timing must use the preflighted interpreter"
    assert options["markers"] == expected_expression, "timing marker expression must match CI"
    assert options["workers"] == 0, "timing must run serially"
    assert options["selection"] == ["tests/"], "timing must select exactly tests/"
    assert options["basetemp"] == str(run / "bt-timing"), "timing basetemp must be under the run directory"
    assert options["junit"] == str(run / "timing-junit.xml"), "timing JUnit path must be under the run directory"
    assert (run / "timing-junit.xml").is_file()
    assert options["verbosity"] == -1, "timing must run quietly"
    assert extra_arg not in options["argv"], "timing must ignore --pytest-args"


@pytest.mark.parametrize("respell_interpreter", [False, True], ids=["unmodified", "respelt-interpreter"])
def test_local_timing_stage_matches_ci(tmp_path: Path, respell_interpreter: bool) -> None:
    script = SCRIPT
    if respell_interpreter:
        lines = [line for line in SCRIPT.read_text(encoding="utf-8").splitlines() if line.startswith("CMD_OF[timing]=")]
        assert len(lines) == 1, lines
        line = lines[0]
        prefix = 'CMD_OF[timing]="'
        assert line.startswith(prefix), line
        interpreter, separator, _ = line.removeprefix(prefix).partition(" -m pytest ")
        assert interpreter and separator, line
        assert line.count(interpreter) == 1, line
        replacement = "'$pytest_root/.venv/bin/python'" if interpreter == "$qPY" else "$qPY"
        script = _gate_variant(tmp_path, line, line.replace(interpreter, replacement, 1))
    _assert_timing_stage_contract(tmp_path, script)


@pytest.mark.parametrize(
    ("original", "replacement", "failure"),
    [
        pytest.param(
            " -m pytest -p no:dotenv tests/ -m '$TIMING_MARKERS'",
            " -m pytest -p no:dotenv tests/test_one.py -m '$TIMING_MARKERS'",
            "must select exactly tests/",
            id="file-selection",
        ),
        pytest.param("-m '$TIMING_MARKERS' -n 0", "-m timing_sensitive -n 0", "marker expression must match CI", id="bare-marker"),
        pytest.param("-m '$TIMING_MARKERS' -n 0", "-m '$TIMING_MARKERS'", "must run serially", id="missing-serial"),
        pytest.param("-m '$TIMING_MARKERS' -n 0", "-m '$TIMING_MARKERS' -n 12", "must run serially", id="parallel"),
        pytest.param(" and not live_provider ", " ", "marker expression must match CI", id="gate-marker-drift"),
        pytest.param(" --junitxml=<run-dir>/timing-junit.xml", "", "JUnit path must be under", id="missing-junit"),
        pytest.param("--basetemp=<run-dir>/bt-timing ", "", "basetemp must be under", id="missing-basetemp"),
        pytest.param("-q -rfE --basetemp=<run-dir>/bt-timing", "-v -rfE --basetemp=<run-dir>/bt-timing", "must run quietly", id="verbose"),
        pytest.param(
            '--junitxml=<run-dir>/timing-junit.xml"',
            '--junitxml=<run-dir>/timing-junit.xml -n $WORKERS"',
            "must run serially",
            id="inherits-workers",
        ),
        pytest.param(
            '--junitxml=<run-dir>/timing-junit.xml"',
            '--junitxml=<run-dir>/timing-junit.xml $PYTEST_ARGS"',
            "must ignore --pytest-args",
            id="forwards-pytest-args",
        ),
    ],
)
def test_local_timing_stage_contract_rejects_mutants(tmp_path: Path, original: str, replacement: str, failure: str) -> None:
    script = _gate_variant(tmp_path, original, replacement)
    with pytest.raises(AssertionError, match=failure):
        _assert_timing_stage_contract(tmp_path, script)


def test_timing_stage_contract_rejects_ci_marker_drift(tmp_path: Path) -> None:
    expression = _ci_timing_expression()
    original = " and not live_provider "
    assert expression.count(original) == 1, expression
    drifted_expression = expression.replace(original, " ", 1)
    with pytest.raises(AssertionError, match="marker expression must match CI"):
        _assert_timing_stage_contract(tmp_path, SCRIPT, expected_expression=drifted_expression)


def _assert_stage_plan(root: Path, log_dir: Path, *args: str, expected: list[str], script: Path = SCRIPT) -> None:
    result = _invoke_gate(root, log_dir, *args, script=script)
    assert result.returncode == 0, f"gate refused the stage plan: {result.stdout}{result.stderr}"
    stages = re.findall(r"^  \[([^\]\n]+)\] ", result.stdout, re.M)
    assert stages == expected, "gate listed unexpected stages"
    assert not log_dir.exists()


def test_default_gate_stages_are_ruff_and_pytest(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    _assert_stage_plan(root, tmp_path / "logs", expected=["ruff", "pytest"])


def test_local_shards_plan_only_changes_ordinary_pytest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _tree(tmp_path, PASSING)
    logs = tmp_path / "logs"
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\n[ "$*" = info ]\n', encoding="utf-8")
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    def plan(*options: str) -> dict[str, list[str]]:
        result = _invoke_gate(root, logs, "--stages", "pytest,timing,testcontainer", *options, workers="3")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not logs.exists()
        return {stage: shlex.split(cmd) for stage, cmd in re.findall(r"^  \[(\w+)\] (.+)$", result.stdout, re.M)}

    plain = plan()
    local = plan("--local-shards", "7")
    for stage in ("pytest", "timing", "testcontainer"):
        assert plain[stage][1:6] == ["-m", "pytest", "-p", "no:dotenv", "tests/"]
    assert plain["pytest"][6:8] == ["-n", "3"]
    assert local["pytest"][1:] == ["-m", "scripts.local_pytest_shards", "--workers", "3", "--shards", "7", "--run-dir", "<run-dir>"]
    for stage in ("timing", "testcontainer"):
        assert local[stage] == plain[stage]
        assert local[stage][local[stage].index("-n") + 1] == "0"


@pytest.mark.parametrize(
    ("options", "workers", "message"),
    [
        ([], "2", "positive integer"),
        (["0"], "2", "positive integer"),
        (["-1"], "2", "positive integer"),
        (["2.5"], "2", "positive integer"),
        (["3"], "0", "requires a positive integer --workers"),
        (["3"], "auto", "requires a positive integer --workers"),
        (["3", "--pytest-args", "-x"], "2", "cannot be combined with --pytest-args"),
    ],
)
def test_local_shards_refuses_invalid_options(tmp_path: Path, options: list[str], workers: str, message: str) -> None:
    root = _tree(tmp_path, PASSING)
    logs = tmp_path / "logs"
    result = _invoke_gate(root, logs, "--execute", "--stages", "pytest", "--local-shards", *options, workers=workers)
    assert result.returncode == 2
    assert result.stderr.startswith("--local-shards ")
    assert message in result.stderr
    assert not logs.exists()


@pytest.mark.parametrize("stage_exit", [0, 3])
def test_local_shards_uses_gate_interpreter_and_stage_receipts(tmp_path: Path, stage_exit: int) -> None:
    root = _tree(tmp_path, FAILING, name="local tree's [1]").resolve()
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "__init__.py").touch()
    (scripts / "local_pytest_shards.py").write_text(
        f"""\
import json
import sys
from pathlib import Path

run = Path(sys.argv[-1])
(run / "bt-pytest").mkdir()
(run / "pytest-shards").mkdir()
(run / "pytest-junit.xml").write_text("<testsuites/>", encoding="utf-8")
print(json.dumps([sys.executable, *sys.argv[1:]]))
sys.exit({stage_exit})
""",
        encoding="utf-8",
    )
    result, run = _gate(root, tmp_path / "shard logs & records", "--local-shards", "5", workers="2")
    log = (run / "pytest.log").read_text(encoding="utf-8")
    assert result.returncode == int(stage_exit != 0), result.stdout + result.stderr + log
    assert json.loads(log) == [str(root / ".venv/bin/python"), "--workers", "2", "--shards", "5", "--run-dir", str(run)]
    summary = (run / "summary.txt").read_text(encoding="utf-8")
    assert "frozen=yes" in summary
    assert f"stage=pytest exit={stage_exit} " in summary
    assert (run / "pytest-junit.xml").is_file()
    assert (run / "pytest-shards").is_dir()
    assert (run / "bt-pytest").exists() == (stage_exit != 0)


def test_gate_accepts_timing_stage(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    _assert_stage_plan(root, tmp_path / "logs", "--stages", "timing", expected=["timing"])


def test_default_stage_plan_rejects_mutant_that_adds_timing(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    script = _gate_variant(tmp_path, 'STAGES="ruff,pytest";', 'STAGES="ruff,pytest,timing";')
    with pytest.raises(AssertionError, match="gate listed unexpected stages"):
        _assert_stage_plan(root, tmp_path / "logs", expected=["ruff", "pytest"], script=script)


def test_timing_stage_plan_rejects_mutant_that_drops_timing(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    script = _gate_variant(tmp_path, "pytest|timing|testcontainer) ;;", "pytest|testcontainer) ;;")
    with pytest.raises(AssertionError, match="gate refused the stage plan: unknown stage: timing"):
        _assert_stage_plan(root, tmp_path / "logs", "--stages", "timing", expected=["timing"], script=script)


def _assert_relative_root_ignores_cdpath(tmp_path: Path, script: Path = SCRIPT) -> None:
    cwd = tmp_path / "local"
    cdpath = tmp_path / "other"
    root = _tree(cwd, PASSING)
    _tree(cdpath, PASSING)
    result = _invoke_gate(Path("tree"), tmp_path / "logs", script=script, cwd=cwd, extra_env={"CDPATH": str(cdpath)})
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"tree        : {root.resolve()}" in result.stdout.splitlines(), "relative --root must resolve from the cwd"


def test_gate_ignores_cdpath_for_relative_root(tmp_path: Path) -> None:
    _assert_relative_root_ignores_cdpath(tmp_path)


def test_relative_root_check_rejects_cdpath_mutant(tmp_path: Path) -> None:
    script = _gate_variant(tmp_path, 'CDPATH= cd -P -- "$ROOT"', 'cd -P -- "$ROOT"')
    with pytest.raises(AssertionError, match="relative --root must resolve from the cwd"):
        _assert_relative_root_ignores_cdpath(tmp_path, script)


def _live_group_members(pgid: int) -> list[int]:
    """Processes in group ``pgid`` that have not exited (zombies wait to be reaped, so they do not count)."""
    members = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        # After the command name: state, parent pid, process group.
        state, _parent, group = stat.rsplit(")", 1)[1].split()[:3]
        # Its future leader counts from the fork on: until it has reached setsid, the group has no member.
        if state != "Z" and pgid in (int(group), int(entry.name)):
            members.append(int(entry.name))
    return members


def _wait_for_detached_child(pid: int, timeout: float = 60) -> None:
    """Wait for the detached driver's whole process group, not only the driver, and kill what outlives it."""
    deadline = time.monotonic() + timeout
    try:
        while _live_group_members(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        survivors = _live_group_members(pid)
        if survivors:
            # The detached driver leads its own group, including the stage and watcher.
            with suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            pytest.fail(f"detached gate group {pid} still had live members {survivors} after {timeout} seconds")


def test_detached_wait_kills_a_member_that_outlives_its_driver() -> None:
    """A driver that dies while its watcher lives must not leave the watcher running."""

    def alive(pid: int) -> bool:
        # Checked through the pid itself, independently of the group scan under test.
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError):
            return False
        return stat.rsplit(")", 1)[1].split()[0] != "Z"

    driver = subprocess.Popen(
        ["bash", "-c", "sleep 300 >/dev/null 2>&1 & echo $!"],
        start_new_session=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert driver.stdout is not None
        survivor = int(driver.stdout.readline())
        driver.wait(timeout=60)
        assert not alive(driver.pid), "the control needs the driver gone"
        assert alive(survivor), "the control needs its member alive"
        with pytest.raises(pytest.fail.Exception, match="still had live members"):
            _wait_for_detached_child(driver.pid, timeout=0.5)
        deadline = time.monotonic() + 60
        while alive(survivor) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not alive(survivor), "the surviving member was not killed"
    finally:
        with suppress(ProcessLookupError):
            os.killpg(driver.pid, signal.SIGKILL)
        if driver.stdout is not None:
            driver.stdout.close()


def _assert_detached_relative_root(tmp_path: Path, script: Path = SCRIPT) -> None:
    root = _tree(tmp_path, PASSING).resolve()
    log_dir = tmp_path / "logs"
    try:
        result = _invoke_gate(Path("tree"), log_dir, "--execute", "--detach", "--stages", "pytest", cwd=tmp_path, script=script)
    finally:
        pid_files = list(log_dir.glob("*/pid"))
        for pid_file in pid_files:
            _wait_for_detached_child(int(pid_file.read_text(encoding="utf-8")))

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(pid_files) == 1, result.stdout + result.stderr
    run = pid_files[0].parent
    summary_path = run / "summary.txt"
    assert summary_path.is_file(), (run / "driver.log").read_text(encoding="utf-8")
    summary = summary_path.read_text(encoding="utf-8").splitlines()
    assert "RESULT=PASS" in summary, summary
    assert any(line.startswith(f"tree={root} head=") for line in summary), summary


def test_detach_accepts_relative_root(tmp_path: Path) -> None:
    _assert_detached_relative_root(tmp_path)


def test_detached_relative_root_check_rejects_mutant(tmp_path: Path) -> None:
    script = _gate_variant(tmp_path, '"${CHILD_ARGS[@]}" --root "$ROOT" --run-dir', '"${CHILD_ARGS[@]}" --run-dir')
    with pytest.raises(AssertionError, match="cannot enter --root tree"):
        _assert_detached_relative_root(tmp_path, script)


def _assert_missing_root_refused(tmp_path: Path, script: Path = SCRIPT) -> None:
    root = tmp_path / "missing"
    log_dir = tmp_path / "logs"
    result = _invoke_gate(root, log_dir, "--execute", script=script)
    assert result.returncode == 2, f"expected exit 2 for an inaccessible root, got {result.returncode}: {result.stderr}"
    assert f"cannot enter --root {root}" in result.stderr.splitlines(), result.stderr
    assert not log_dir.exists()


def test_gate_refuses_missing_root(tmp_path: Path) -> None:
    _assert_missing_root_refused(tmp_path)


def test_missing_root_check_rejects_unhandled_cd_failure(tmp_path: Path) -> None:
    script = _gate_variant(tmp_path, r""" || { printf 'cannot enter --root %s\n' "$requested_root" >&2; exit 2; }""", "")
    with pytest.raises(AssertionError, match="expected exit 2 for an inaccessible root"):
        _assert_missing_root_refused(tmp_path, script)


def _assert_path_refusal(result: subprocess.CompletedProcess[str], location: str, *log_paths: Path) -> None:
    refusal = (
        f"REFUSED     : the {location} path contains a '$' or a newline, which the stage commands can't carry safely. "
        f"Use a {location} path without them."
    )
    assert (result.returncode, result.stdout.splitlines()) == (2, [refusal]), (
        f"expected an early refusal for the {location} path: {result.stdout}{result.stderr}"
    )
    for path in log_paths:
        assert not path.exists(), f"the gate created {path} despite the refusal"


def _assert_checkout_path_refusal(tmp_path: Path, name: str, from_cwd: bool, script: Path = SCRIPT) -> None:
    root = _tree(tmp_path, PASSING, name=name)
    if name.endswith("\n"):
        # The stripped path leads to another valid tree that could pass the gate.
        _tree(tmp_path, PASSING, name=name.rstrip("\n"))
    log_dir = tmp_path / "logs"
    result = _invoke_gate(root, log_dir, "--execute", "--stages", "pytest", script=script, from_cwd=from_cwd)
    _assert_path_refusal(result, "checkout", log_dir)


@pytest.mark.parametrize(
    ("name", "from_cwd"),
    [
        pytest.param("tree$GATE_PATH", False, id="dollar"),
        pytest.param("tree\nsuffix", False, id="embedded-newline"),
        pytest.param("tree\n", False, id="trailing-newline-explicit-root"),
        pytest.param("tree\n", True, id="trailing-newline-git-root"),
    ],
)
def test_gate_refuses_unsafe_checkout_paths(tmp_path: Path, name: str, from_cwd: bool) -> None:
    _assert_checkout_path_refusal(tmp_path, name, from_cwd)


@pytest.mark.parametrize(
    ("flag", "location"),
    [("--log-dir", "log directory"), ("--run-dir", "run directory")],
)
@pytest.mark.parametrize("suffix", ["$GATE_PATH", "\n"], ids=["dollar", "newline"])
def test_gate_refuses_unsafe_log_locations(tmp_path: Path, flag: str, location: str, suffix: str) -> None:
    root = _tree(tmp_path, PASSING)
    log_dir = tmp_path / "logs"
    unsafe_dir = tmp_path / ("unsafe" + suffix)
    result = _invoke_gate(root, log_dir, "--execute", "--stages", "pytest", flag, str(unsafe_dir))
    _assert_path_refusal(result, location, log_dir, unsafe_dir)


@pytest.mark.parametrize("name", ["tree with space", "tree[1]"], ids=["space", "brackets"])
def test_gate_accepts_checkout_paths_with_supported_characters(tmp_path: Path, name: str) -> None:
    root = _tree(tmp_path, PASSING, name=name)
    _assert_stage_plan(root, tmp_path / "logs", "--stages", "pytest", expected=["pytest"])


@pytest.mark.parametrize(
    ("name", "from_cwd", "original", "replacement"),
    [
        pytest.param("tree$GATE_PATH", False, " == *'$'* || \"$1\"", "", id="missing-dollar-check"),
        pytest.param("tree\nsuffix", False, " || \"$1\" == *$'\\n'*", "", id="missing-newline-check"),
        pytest.param(
            "tree\n",
            False,
            "pwd -P && printf x",
            "pwd -P",
            id="missing-explicit-root-sentinel",
        ),
        pytest.param(
            "tree\n",
            True,
            "git rev-parse --show-toplevel 2>/dev/null && printf x",
            "git rev-parse --show-toplevel 2>/dev/null",
            id="missing-git-root-sentinel",
        ),
    ],
)
def test_checkout_path_refusal_rejects_mutants(tmp_path: Path, name: str, from_cwd: bool, original: str, replacement: str) -> None:
    script = _gate_variant(tmp_path, original, replacement)
    with pytest.raises(AssertionError, match="expected an early refusal for the checkout path"):
        _assert_checkout_path_refusal(tmp_path, name, from_cwd, script)


def test_contracts_dry_run_shows_the_census_base_flag(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    result = _invoke_gate(root, tmp_path / "logs", "--stages", "contracts")
    assert result.returncode == 0, result.stdout + result.stderr
    contracts_line = next(line for line in result.stdout.splitlines() if line.startswith("  [contracts] "))
    assert "--census-base" in contracts_line


def test_contracts_stage_fails_before_checking_when_merge_base_is_missing(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    scripts = root / "scripts"
    scripts.mkdir()
    invoked = tmp_path / "contracts-invoked"
    (scripts / "check_contracts.py").write_text(f"from pathlib import Path\nPath({str(invoked)!r}).touch()\n", encoding="utf-8")

    result, run = _gate(root, tmp_path / "logs", stages="contracts")
    assert not invoked.exists(), "check_contracts.py ran without a resolved census base"
    assert result.returncode == 1, result.stdout + result.stderr
    assert "stage=contracts exit=1 " in (run / "summary.txt").read_text(encoding="utf-8")
    assert (run / "contracts.log").read_text(encoding="utf-8").splitlines() == [
        "Cannot resolve census base with git merge-base HEAD refs/remotes/origin/main"
    ]


def test_contracts_stage_passes_the_merge_base_to_the_checker(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    _git(root, "switch", "--quiet", "--detach", base)
    _git(root, "commit", "--quiet", "--allow-empty", "-m", "advance remote")
    remote_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    _git(root, "update-ref", "refs/remotes/origin/main", remote_tip)

    _git(root, "switch", "--quiet", "task")
    _git(root, "commit", "--quiet", "--allow-empty", "-m", "advance task")
    task_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    _git(root, "update-ref", "refs/heads/origin/main", task_tip)
    assert base != remote_tip
    assert base != task_tip

    scripts = root / "scripts"
    (scripts / "cicd").mkdir(parents=True)
    argv = tmp_path / "contracts-argv.json"
    (scripts / "check_contracts.py").write_text(
        f"""\
import json
import sys
from pathlib import Path

Path({str(argv)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
""",
        encoding="utf-8",
    )
    (scripts / "cicd" / "generate_skill_inventory.py").write_text("", encoding="utf-8")

    result, run = _gate(root, tmp_path / "logs", stages="contracts")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "stage=contracts exit=0" in (run / "summary.txt").read_text(encoding="utf-8")
    assert json.loads(argv.read_text(encoding="utf-8")) == ["--census-base", base]


def test_passing_run_cleans_its_temp_and_writes_a_quiet_log(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    result, run = _gate(root, tmp_path / "logs")
    assert result.returncode == 0, result.stdout + result.stderr
    summary = (run / "summary.txt").read_text(encoding="utf-8")
    assert "RESULT=PASS" in summary
    assert "stage=pytest exit=0" in summary
    assert "1 passed in" in summary  # the -q summary line is still extracted
    assert not (run / "bt-pytest").exists(), "a green stage's basetemp is deleted"
    assert not (run / "tmp").exists(), "a passing run's TMPDIR is deleted"
    log = (run / "pytest.log").read_text(encoding="utf-8")
    assert "PASSED" not in log  # -v would print one PASSED line per test
    assert (run / "pytest-junit.xml").is_file()


@pytest.mark.parametrize(
    ("name", "unquote_interpreter"),
    [
        pytest.param("tree with space", False, id="space"),
        pytest.param("tree[1]", False, id="brackets"),
        pytest.param("tree[1]", True, id="unquoted-interpreter-mutant"),
    ],
)
def test_pytest_stage_uses_the_preflighted_interpreter(tmp_path: Path, name: str, unquote_interpreter: bool) -> None:
    record = tmp_path / "stage-interpreter"
    root = _tree(
        tmp_path,
        f"""\
import sys
from pathlib import Path

def test_paths(pytestconfig):
    Path({str(record)!r}).write_text(sys.executable, encoding="utf-8")
    assert pytestconfig.getini("pythonpath") == [Path.cwd() / "src", Path.cwd() / "elspeth-lints" / "src"]
""",
        name=name,
    ).resolve()
    # The unquoted bracket path expands to this executable. Let it exit zero so
    # only the interpreter record distinguishes that run from the preflighted one.
    sibling_python = root.with_name("tree1") / ".venv" / "bin" / "python"
    sibling_python.parent.mkdir(parents=True)
    sibling_python.write_text(f'#!/bin/bash\nprintf "%s" "$0" > {shlex.quote(str(record))}\n', encoding="utf-8")
    sibling_python.chmod(0o700)

    script = SCRIPT
    if unquote_interpreter:
        script = _gate_variant(tmp_path, 'CMD_OF[pytest]="$qPY -m pytest ', 'CMD_OF[pytest]="$PY -m pytest ')

    result, run = _gate(root, tmp_path / "logs", script=script)
    assert result.returncode == 0, result.stdout + result.stderr + (run / "pytest.log").read_text(encoding="utf-8")
    assert f"provenance  : elspeth -> {root / 'src/elspeth/__init__.py'}" in result.stdout
    preflighted_python = root / ".venv" / "bin" / "python"
    expected_python = sibling_python if unquote_interpreter else preflighted_python
    assert record.read_text(encoding="utf-8") == str(expected_python)


def test_failing_run_keeps_its_basetemp(tmp_path: Path) -> None:
    root = _tree(tmp_path, FAILING)
    result, run = _gate(root, tmp_path / "logs")
    assert result.returncode == 1
    summary = (run / "summary.txt").read_text(encoding="utf-8")
    assert "RESULT=FAIL" in summary
    assert "1 failed in" in summary
    assert (run / "bt-pytest").is_dir(), "a red stage's basetemp is kept for diagnosis"
    assert (run / "tmp").is_dir()
    assert "FAILED tests/test_one.py::test_bad" in (run / "pytest.log").read_text(encoding="utf-8")  # -rfE


def test_default_log_dir_is_not_tmp() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'LOG_DIR="${LOG_DIR:-${ELSPETH_GATE_LOG_DIR:-$HOME/.pt/gates}}"' in source
    assert "/tmp/elspeth-gates" not in source


def _blocked_flock_waiters(lock: Path) -> set[int]:
    """PIDs the kernel lists in /proc/locks as blocked waiting for an exclusive flock on `lock`.

    The match is by inode only, so a waiter on another filesystem can match too; callers keep
    only waiters in their own process tree (see `_ancestors`).
    """
    inode = lock.stat().st_ino
    return {
        int(match.group("pid"))
        for line in Path("/proc/locks").read_text(encoding="utf-8").splitlines()
        if (match := re.match(r"^\d+:\s+->\s+FLOCK\s+ADVISORY\s+WRITE\s+(?P<pid>\d+)\s+\S+:(?P<inode>\d+)\s+", line))
        and int(match.group("inode")) == inode
    }


def _ancestors(pid: int) -> list[int]:
    """`pid` and its parents up to init, from /proc/<pid>/stat; the chain stops at a process that has exited."""
    chain: list[int] = []
    while pid > 0:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError):
            break
        chain.append(pid)
        # The command name in parentheses may hold spaces; the fields after the last ")" are state, then ppid.
        pid = int(stat.rsplit(")", 1)[1].split()[1])
    return chain


def _seen_within(find_waiters: Callable[[], set[int]], attempts: int = 50, pause: float = 0.01) -> bool:
    """True if any of `attempts` reads of /proc/locks lists a waiter.

    A single read of /proc/locks can omit a live record while other locks on the host change
    (measured under lock churn), so absence counts only when it persists across reads.
    """
    for _ in range(attempts):
        if find_waiters():
            return True
        time.sleep(pause)
    return False


# The stage's own test records when it started, whether the lock was held when it
# tried to acquire it, and which CPUs it could run on.
_STAGE_BODY = """\
import fcntl
import json
import os
import time

def test_ok(tmp_path):
    started = time.monotonic_ns()
    fd = os.open({lock!r}, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        held = True
    else:
        held = False
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    record = {{
        "started": started,
        "held": held,
        "cpus": sorted(os.sched_getaffinity(0)),
    }}
    open({record!r}, "w", encoding="utf-8").write(json.dumps(record))
"""


def test_lock_queues_the_stage(tmp_path: Path) -> None:
    if not Path("/proc/locks").exists():
        pytest.skip("requires Linux /proc/locks waiter visibility")
    available_cpus = sorted(os.sched_getaffinity(0))
    # Two CPUs above the caller's lowest show that the gate passes the whole --cores list. A host with
    # fewer usable CPUs requests its lowest one: the lock checks still run in full, and the exact-affinity
    # check then covers only that one CPU.
    expected_cpus = available_cpus[1:3] if len(available_cpus) >= 3 else available_cpus[:1]
    cores = ",".join(map(str, expected_cpus))
    lock = tmp_path / "box.lock"
    lock.touch()
    record = tmp_path / "stage-command.json"
    root = _tree(tmp_path, _STAGE_BODY.format(lock=str(lock), record=str(record)))
    fd = os.open(lock, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    gate_waiters: set[int] = set()
    gate_done = threading.Event()
    queued_until_release = False
    unlocked_at: list[int] = []

    def find_gate_waiters() -> set[int]:
        return {pid for pid in _blocked_flock_waiters(lock) if os.getpid() in _ancestors(pid)}

    def release_once_the_gate_waits() -> None:
        nonlocal queued_until_release
        # Hold the lock until the kernel shows a process of this test's own tree (the gate) blocked
        # on it, so the stage has to queue. A fixed delay raced the gate's own preflight.
        deadline = time.monotonic() + 120
        try:
            while not gate_done.is_set() and time.monotonic() < deadline:
                ours = find_gate_waiters()
                if ours:
                    gate_waiters.update(ours)
                    # Measure the hold from the actual wait, not from process launch.
                    # Check that the gate is still queued even if stage startup is slow.
                    if not gate_done.wait(5):
                        queued_until_release = _seen_within(find_gate_waiters)
                    break
                gate_done.wait(0.02)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            # Stamped after the unlock: a stage that started before this instant ran while this
            # test's own holder still had the lock, so its probe proves nothing about the gate.
            unlocked_at.append(time.monotonic_ns())
            os.close(fd)

    releaser = threading.Thread(target=release_once_the_gate_waits)
    releaser.start()
    try:
        result, _ = _gate(root, tmp_path / "logs", "--lock", str(lock), "--cores", cores)
    finally:
        gate_done.set()
        releaser.join()
    assert result.returncode == 0, result.stdout + result.stderr
    assert gate_waiters, "the gate never blocked on the held lock"
    assert queued_until_release, "the gate stopped waiting before the holder released the lock"
    stage = json.loads(record.read_text(encoding="utf-8"))
    assert stage["started"] >= unlocked_at[0], "the stage started before the holder released the lock"
    assert stage["held"], "the lock was free while the stage ran: the gate did not run the stage under it"
    assert stage["cpus"] == expected_cpus, f"the stage ran on CPUs {stage['cpus']}, not the requested CPUs {expected_cpus}"


def test_no_lock_or_pinning_by_default(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    dry = subprocess.run(
        [str(SCRIPT), "--stages", "pytest", "--root", str(root), "--log-dir", str(tmp_path / "logs")],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "every stage runs under" not in dry.stdout
    assert "lock        :" not in dry.stdout


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [("--lock", "absent.lock", "does not exist"), ("--cores", "99999", "not a usable cpu list")],
)
def test_bad_lock_or_cores_is_refused(tmp_path: Path, flag: str, value: str, message: str) -> None:
    root = _tree(tmp_path, PASSING)
    log_dir = tmp_path / "logs"
    arg = str(tmp_path / value) if flag == "--lock" else value
    env = {k: v for k, v in os.environ.items() if k != "ELSPETH_JUDGE_METADATA_HMAC_KEY"}
    result = subprocess.run(
        [str(SCRIPT), "--execute", "--stages", "pytest", "--root", str(root), "--log-dir", str(log_dir), flag, arg],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=120,
    )
    assert result.returncode == 2
    assert message in result.stdout
    assert not log_dir.exists()
    assert not (tmp_path / "absent.lock").exists()


def test_a_venv_built_by_another_uv_than_ci_is_refused(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    _write_workflow(root, "0.0.1")
    _git(root, "commit", "--quiet", "-am", "pin another uv")
    result = _invoke_gate(root, tmp_path / "logs", "--stages", "pytest")
    assert result.returncode == 2, result.stdout + result.stderr
    refusal = next(line for line in result.stdout.splitlines() if line.startswith("REFUSED     : uv toolchain:"))
    assert f"built by uv {_venv_uv()}" in refusal and "ci.yaml:test=0.0.1" in refusal
    assert "Rebuild the venv with the uv CI installs (0.0.1), or align the workflow pins" in refusal


@pytest.mark.parametrize("requested", ["${{env.UV_VERSION}}", "${{ env.UV_VERSION }}", "${{  env.UV_VERSION  }}"])
def test_uv_toolchain_resolves_env_expressions(tmp_path: Path, requested: str) -> None:
    root = _tree(tmp_path, PASSING)
    uv_version = _venv_uv()
    _write_workflow(root, requested, env={"UV_VERSION": uv_version})
    _git(root, "commit", "--quiet", "-am", "pin uv through workflow env")
    result = _invoke_gate(root, tmp_path / "logs", "--stages", "pytest")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"uv toolchain: venv built by uv {uv_version} = all 1 setup-uv steps" in result.stdout


@pytest.mark.parametrize("other_version", ["0.0.1", None], ids=["different", "unset"])
def test_uv_toolchain_checks_the_named_env_var(tmp_path: Path, other_version: str | None) -> None:
    root = _tree(tmp_path, PASSING)
    env = {"UV_VERSION": _venv_uv()}
    if other_version is not None:
        env["OTHER"] = other_version
    _write_workflow(root, "${{env.OTHER}}", env=env)
    _git(root, "commit", "--quiet", "-am", "pin uv through another env name")
    result = _invoke_gate(root, tmp_path / "logs", "--stages", "pytest")
    assert result.returncode == 2, result.stdout + result.stderr
    refusal = next(line for line in result.stdout.splitlines() if line.startswith("REFUSED     : uv toolchain:"))
    assert f"ci.yaml:test={other_version or 'unset'}." in refusal


@pytest.mark.parametrize("name", ["tree", "tree[1]"], ids=["plain", "brackets"])
def test_the_uv_toolchain_line_records_the_match(tmp_path: Path, name: str) -> None:
    root = _tree(tmp_path, PASSING, name=name)
    result = _invoke_gate(root, tmp_path / "logs", "--stages", "pytest")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"uv toolchain: venv built by uv {_venv_uv()} = all 1 setup-uv steps" in result.stdout
