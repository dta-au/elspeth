"""The CLI loads the ``.env`` of the folder it is started in, and litellm loads none.

Every check starts a real child process from a script file: ``python -c`` has no
main file, and python-dotenv then searches from the working directory instead of
from the calling module, which hides litellm's own search. The child refuses to
run unless ``LITELLM_MODE`` was removed from its environment, because this test
process already carries the value that ``import elspeth`` sets.

The child wraps ``dotenv.load_dotenv`` and records each path. A call without a
path is a search of python-dotenv's own; it is recorded and not carried out, so
no ``.env`` outside ``tmp_path`` is ever read.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_MARKER = "ELSPETH_TEST_START_FOLDER_MARKER"
_EXPORTED = "ELSPETH_TEST_START_FOLDER_EXPORTED"
_SEARCH = "<search>"

_CHILD = f"""
import json
import os
import sys
from pathlib import Path

report = Path(sys.argv.pop(1))
steps = sys.argv.pop(1).split(",")
if "LITELLM_MODE" in os.environ and "operator-mode" not in steps:
    sys.exit("LITELLM_MODE reached the child")
if {_MARKER!r} in os.environ:
    sys.exit("the marker reached the child")

import dotenv

paths = []
load_dotenv = dotenv.load_dotenv


def recording_load_dotenv(dotenv_path=None, *args, **kwargs):
    if dotenv_path is None:
        paths.append({_SEARCH!r})
        return False
    paths.append(str(dotenv_path))
    return load_dotenv(dotenv_path, *args, **kwargs)


dotenv.load_dotenv = recording_load_dotenv

import elspeth

try:
    if "cli" in steps:
        from elspeth.cli import app

        app()
finally:
    if "litellm" in steps:
        assert "litellm" not in sys.modules
        import litellm
    report.write_text(
        json.dumps(
            {{
                "elspeth": elspeth.__file__,
                "paths": paths,
                "marker": os.environ.get({_MARKER!r}),
                "exported": os.environ.get({_EXPORTED!r}),
            }}
        ),
        encoding="utf-8",
    )
"""


@dataclass(frozen=True)
class _Outcome:
    paths: list[str]
    marker: str | None
    exported: str | None
    stdout: str
    stderr: str


def _start(tmp_path: Path, cwd: Path, steps: str, *arguments: str, extra_environment: dict[str, str] | None = None) -> _Outcome:
    script = tmp_path / "child" / "start.py"
    script.parent.mkdir()
    script.write_text(_CHILD, encoding="utf-8")
    report = script.with_name("report.json")
    environment = os.environ.copy()
    for name in ("LITELLM_MODE", "LITELLM_DEV_ENV_HOT_RELOAD", "PYTHON_DOTENV_DISABLED", _MARKER, _EXPORTED):
        environment.pop(name, None)
    environment["PYTHONPATH"] = os.pathsep.join((str(_ROOT / "src"), str(_ROOT / "elspeth-lints" / "src")))
    environment.update(extra_environment or {})
    result = subprocess.run(
        [sys.executable, str(script), str(report), steps, *arguments],
        cwd=cwd,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(report.read_text(encoding="utf-8"))
    assert Path(seen["elspeth"]) == _ROOT / "src" / "elspeth" / "__init__.py"
    return _Outcome(seen["paths"], seen["marker"], seen["exported"], result.stdout, result.stderr)


def _write_dotenv(folder: Path, value: str, name: str = ".env") -> Path:
    file = folder / name
    file.write_text(f"{_MARKER}={value}\n{_EXPORTED}={value}\n", encoding="utf-8")
    return file


@pytest.fixture
def start_folder(tmp_path: Path) -> Path:
    """A start folder whose parent holds a ``.env``."""
    folder = tmp_path / "project" / "examples"
    folder.mkdir(parents=True)
    _write_dotenv(folder.parent, "marker-from-parent")
    return folder


_JSON_COMMAND = ("plugins", "list", "--format", "json")


def test_a_dotenv_in_the_parent_folder_is_not_loaded(tmp_path: Path, start_folder: Path) -> None:
    outcome = _start(tmp_path, start_folder, "cli", *_JSON_COMMAND)

    assert outcome.marker is None
    assert _SEARCH not in outcome.paths
    assert "source" in json.loads(outcome.stdout)
    assert ".env" not in outcome.stderr


def test_the_dotenv_of_the_start_folder_is_loaded_and_named_on_stderr(tmp_path: Path, start_folder: Path) -> None:
    own = _write_dotenv(start_folder, "marker-from-start-folder")

    outcome = _start(tmp_path, start_folder, "cli", *_JSON_COMMAND, extra_environment={_EXPORTED: "exported-first"})

    assert outcome.marker == "marker-from-start-folder"
    assert outcome.exported == "exported-first"
    assert outcome.stderr.splitlines().count(f"Environment loaded from {own}") == 1
    assert "source" in json.loads(outcome.stdout)
    for text in (_MARKER, _EXPORTED, "marker-from"):
        assert text not in outcome.stdout + outcome.stderr


@pytest.mark.parametrize("machine", [True, False], ids=["json", "text"])
def test_the_line_stays_off_stdout(tmp_path: Path, start_folder: Path, machine: bool) -> None:
    own = _write_dotenv(start_folder, "marker-from-start-folder")

    outcome = _start(tmp_path, start_folder, "cli", "plugins", "list", "--format", "json" if machine else "text")

    assert str(own) not in outcome.stdout
    assert f"Environment loaded from {own}" in outcome.stderr.splitlines()


def test_a_named_env_file_is_loaded_in_place_of_the_start_folder_one(tmp_path: Path, start_folder: Path) -> None:
    _write_dotenv(start_folder, "marker-from-start-folder")
    named = _write_dotenv(start_folder, "marker-from-named-file", name="other.env")

    outcome = _start(tmp_path, start_folder, "cli", "--env-file", "other.env", *_JSON_COMMAND)

    assert outcome.marker == "marker-from-named-file"
    assert outcome.stderr.splitlines().count(f"Environment loaded from {named}") == 1


def test_no_dotenv_loads_no_file_at_all(tmp_path: Path, start_folder: Path) -> None:
    _write_dotenv(start_folder, "marker-from-start-folder")

    outcome = _start(tmp_path, start_folder, "cli,litellm", "--no-dotenv", *_JSON_COMMAND)

    assert outcome.paths == []
    assert outcome.marker is None
    assert "Environment loaded" not in outcome.stderr


def test_litellm_searches_for_no_dotenv(tmp_path: Path, start_folder: Path) -> None:
    assert _start(tmp_path, start_folder, "litellm").paths == []


def test_an_operator_can_turn_the_litellm_search_on(tmp_path: Path, start_folder: Path) -> None:
    """Control: the recorder sees litellm's own search when the operator exports the mode for it."""
    outcome = _start(tmp_path, start_folder, "litellm,operator-mode", extra_environment={"LITELLM_MODE": "DEV"})

    assert set(outcome.paths) == {_SEARCH}
