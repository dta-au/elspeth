"""Execute the local gate against a tiny checkout in real, isolated pytest processes."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PROFILE = Path("config/cicd/pytest-duration-profile.json")

# Observe collection before deselection. A runner which imports every module in every
# child but filters down to the right test IDs would still produce perfect JUnit.
PROBE = """
import os
from pathlib import Path

import pytest

def pytest_sessionstart(session):
    assert session.config.option.numprocesses == 0
    assert session.config.pluginmanager.is_blocked("dotenv")
    assert not os.environ.get("PYTEST_ADDOPTS")

def pytest_collectstart(collector):
    if isinstance(collector, pytest.Module):
        with Path(f"modules-{os.getpid()}").open("a") as log:
            print(collector.nodeid, file=log)

def pytest_runtest_logstart(nodeid, location):
    with Path(f"executed-{os.getpid()}").open("a") as log:
        print(nodeid, file=log)
"""


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    tmp_path = tmp_path / "mini checkout"
    tmp_path.mkdir()
    shutil.copyfile(REPO / "pyproject.toml", tmp_path / "pyproject.toml")
    (tmp_path / PROFILE.parent).mkdir(parents=True)
    shutil.copyfile(REPO / PROFILE, tmp_path / PROFILE)
    (tmp_path / "run").mkdir()
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "conftest.py").write_text(PROBE, encoding="utf-8")
    for name in ("a", "b", "c"):
        (tests / f"test_{name}.py").write_text(
            "from pathlib import Path\n\ndef test_pass(tmp_path):\n    assert tmp_path.is_relative_to(Path.cwd() / 'run' / 'bt-pytest')\n",
            encoding="utf-8",
        )
    return tmp_path


def _start(checkout: Path, *, addopts: str = "", workers: int = 2) -> subprocess.Popen[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PYTEST_", "XDIST_"))}
    env.update(PYTHONPATH=str(REPO), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_PLUGINS="xdist.plugin")
    if addopts:
        env["PYTEST_ADDOPTS"] = addopts
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "scripts.local_pytest_shards",
            "--workers",
            str(workers),
            "--shards",
            "3",
            "--run-dir",
            str(checkout / "run"),
        ],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _run(checkout: Path, *, addopts: str = "", workers: int = 2) -> subprocess.CompletedProcess[str]:
    with _start(checkout, addopts=addopts, workers=workers) as runner:
        output, _ = runner.communicate()
        return subprocess.CompletedProcess(runner.args, runner.returncode, output)


def test_partial_canonical_collection_with_zero_exit_never_launches_shards(checkout: Path) -> None:
    with (checkout / "tests/conftest.py").open("a", encoding="utf-8") as stream:
        stream.write("""
def pytest_itemcollected(item):
    if item.config.option.collectonly and item.nodeid == "tests/test_b.py::test_pass":
        Path("partial").touch()
        pytest.exit("interrupted canonical collection", returncode=0)
""")
    result = _run(checkout)
    assert (checkout / "partial").exists(), result.stdout
    assert result.returncode > 0, result.stdout
    assert not list((checkout / "run/pytest-shards").glob("*/plan.json"))
    assert not list(checkout.glob("executed-*"))


@pytest.mark.parametrize("code", [1, 77])
def test_worker_loss_stops_queued_shards(checkout: Path, code: int) -> None:
    with (checkout / "tests/conftest.py").open("a", encoding="utf-8") as stream:
        stream.write(f"""
@pytest.fixture(autouse=True)
def lose_first_worker():
    if not Path("lost").exists():
        Path("lost").touch()
        os._exit({code})
""")
    result = _run(checkout, workers=1)
    assert (checkout / "lost").exists(), result.stdout
    assert result.returncode > 0, result.stdout
    assert len(list(checkout.glob("executed-*"))) == 1, result.stdout
    assert len(list((checkout / "run/pytest-shards").glob("*/plan.json"))) == 1


def test_inherited_addopts_cannot_narrow_default_selection(checkout: Path) -> None:
    result = _run(checkout, addopts="-k test_a")
    assert result.returncode > 0
    assert "PYTEST_ADDOPTS" in result.stdout
    assert not list(checkout.glob("modules-*"))


@pytest.mark.timing_sensitive
def test_cancellation_reaps_both_workers_without_launching_queued_shard(checkout: Path) -> None:
    # Keep the first two workers occupied until their parent cancels them. The
    # watchdog only bounds a broken implementation, it does not measure throughput.
    with (checkout / "tests/conftest.py").open("a", encoding="utf-8") as stream:
        stream.write("""
@pytest.fixture(autouse=True)
def block():
    import time
    Path(f"ready-{os.getpid()}").touch()
    time.sleep(90)
""")
    with _start(checkout) as runner:
        try:
            deadline = time.monotonic() + 60
            while len(list(checkout.glob("ready-*"))) < 2:
                assert runner.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.05)
        finally:
            runner.terminate()
            output, _ = runner.communicate()
        assert runner.returncode == 130, output
    assert len(list((checkout / "run/pytest-shards").glob("*/plan.json"))) == 2
    for marker in checkout.glob("ready-*"):
        with pytest.raises(ProcessLookupError):
            os.kill(int(marker.name.removeprefix("ready-")), 0)


def test_partial_collection_executes_default_selection_once_and_combines_junit(checkout: Path) -> None:
    (checkout / "tests/test_cases.py").write_text(
        """
import pytest

@pytest.mark.parametrize("value", [1, 2])
def test_param(value):
    assert value > 0

@pytest.mark.skip(reason="unavailable")
def test_skip():
    assert False

@pytest.mark.xfail(reason="known failure")
def test_xfail():
    assert False

@pytest.mark.xfail(reason="unexpected success", strict=False)
def test_xpass():
    pass

@pytest.mark.parametrize("marker", [
    pytest.param(mark, marks=mark)
    for mark in (pytest.mark.timing_sensitive, pytest.mark.testcontainer, pytest.mark.performance,
                 pytest.mark.slow, pytest.mark.stress, pytest.mark.live_provider)
])
def test_excluded(marker):
    assert False
""",
        encoding="utf-8",
    )
    (checkout / "tests/test_unavailable.py").write_text(
        'import pytest\npytest.skip("missing dependency", allow_module_level=True)\n', encoding="utf-8"
    )
    result = _run(checkout)
    assert result.returncode == 0, result.stdout
    assert "5 passed, 2 skipped, 1 xfailed, 1 xpassed in " in result.stdout
    assert len([path for path in (checkout / "run/pytest-shards").iterdir() if path.is_dir()]) >= 3
    executions = list(checkout.glob("executed-*"))
    assert len(executions) == 3
    assert sorted(node for log in executions for node in log.read_text().splitlines()) == [
        "tests/test_a.py::test_pass",
        "tests/test_b.py::test_pass",
        "tests/test_c.py::test_pass",
        "tests/test_cases.py::test_param[1]",
        "tests/test_cases.py::test_param[2]",
        "tests/test_cases.py::test_skip",
        "tests/test_cases.py::test_xfail",
        "tests/test_cases.py::test_xpass",
    ]
    for log in executions:
        modules = checkout / log.name.replace("executed-", "modules-")
        assert set(modules.read_text().splitlines()) == {node.split("::")[0] for node in log.read_text().splitlines()}

    xml = ET.parse(checkout / "run/pytest-junit.xml")
    suites = list(xml.iter("testsuite"))
    assert {key: sum(int(s.attrib[key]) for s in suites) for key in ("tests", "skipped", "errors", "failures")} == {
        "tests": 9,
        "skipped": 3,
        "errors": 0,
        "failures": 0,
    }
    cases = list(xml.iter("testcase"))
    assert len(cases) == 9
    assert sorted((case.attrib["classname"], case.attrib["name"], case.find("skipped") is not None) for case in cases) == [
        ("", "tests.test_unavailable", True),
        ("tests.test_a", "test_pass", False),
        ("tests.test_b", "test_pass", False),
        ("tests.test_c", "test_pass", False),
        ("tests.test_cases", "test_param[1]", False),
        ("tests.test_cases", "test_param[2]", False),
        ("tests.test_cases", "test_skip", True),
        ("tests.test_cases", "test_xfail", True),
        ("tests.test_cases", "test_xpass", False),
    ]


@pytest.mark.parametrize(
    ("fault", "markers"),
    [
        pytest.param(
            """
def pytest_generate_tests(metafunc):
    value = "planned" if metafunc.config.option.collectonly else "replacement"
    Path(value).touch()
    metafunc.parametrize("value", [value])

def test_fault(value):
    pass
""",
            ("planned", "replacement"),
            id="same-count-different-id",
        ),
        pytest.param('def test_fault():\n    Path("failed").touch()\n    assert False\n', ("failed",), id="test-failure"),
        pytest.param('def test_fault():\n    Path("early").touch()\n    os._exit(0)\n', ("early",), id="missing-results-zero-exit"),
        pytest.param(
            'import pytest\n\ndef test_fault():\n    Path("interrupted").touch()\n    pytest.exit("stop", returncode=0)\n',
            ("interrupted",),
            id="incomplete-call-zero-exit",
        ),
    ],
)
def test_child_fault_prevents_success(checkout: Path, fault: str, markers: tuple[str, ...]) -> None:
    (checkout / "tests/test_fault.py").write_text("import os\nfrom pathlib import Path\n" + fault, encoding="utf-8")
    result = _run(checkout)
    for marker in markers:
        assert (checkout / marker).exists(), result.stdout
    assert result.returncode > 0, result.stdout
    assert "Traceback (most recent call last)" not in result.stdout
