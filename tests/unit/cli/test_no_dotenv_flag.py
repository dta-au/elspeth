"""The CLI's ``.env`` is the one of the working directory (GitHub issue #353).

The CLI is invoked in-process, so ``dotenv_free_environment`` first removes
what pytest-dotenv loaded from the checkout's own ``.env``; every ``.env`` these
tests write lives in ``tmp_path``.  The probe is where
``composer users bootstrap-admin`` puts the sessions store: the ``.env`` names
``ELSPETH_WEB__SESSION_DB_URL``, so a honoured file moves the store out of
``--data-dir``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from dotenv import dotenv_values
from typer.testing import CliRunner

import elspeth.cli
from elspeth.cli import app

pytestmark = pytest.mark.usefixtures("dotenv_free_environment")

_SENTINEL = "ELSPETH_TEST_ISSUE_353_DOTENV_SENTINEL"
_ROOT = Path(__file__).resolve().parents[3]
_PARSE_WARNING = "python-dotenv could not parse statement"


@pytest.fixture(autouse=True)
def _dotenv_loading_is_on(monkeypatch: pytest.MonkeyPatch, _checkout_dotenv_is_not_loaded: None) -> None:
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED")


def _write_dotenv(directory: Path) -> tuple[Path, Path]:
    """Write a ``.env`` that relocates the sessions store; return (file, relocated store)."""
    relocated_store = directory / "from_dotenv_sessions.db"
    dotenv_file = directory / ".env"
    dotenv_file.write_text(
        f"ELSPETH_WEB__SESSION_DB_URL=sqlite:///{relocated_store}\n{_SENTINEL}=loaded\n",
        encoding="utf-8",
    )
    return dotenv_file, relocated_store


def _nearest_dotenv(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None


def _invoke(arguments: list[str], watched: tuple[str, ...]) -> tuple[int, str, dict[str, str | None]]:
    """Invoke the CLI; return (exit code, output, the watched variables as seen inside the call)."""
    # ``load_dotenv`` writes ``os.environ`` directly; restore it so a honoured
    # file cannot leak into later tests.
    with patch.dict(os.environ, os.environ.copy(), clear=True):
        result = CliRunner().invoke(app, arguments)
        return result.exit_code, result.output, {key: os.environ.get(key) for key in watched}


def _bootstrap_admin(global_options: list[str], data_dir: Path) -> tuple[int, str, dict[str, str | None]]:
    arguments = [
        *global_options,
        "composer",
        "users",
        "bootstrap-admin",
        "local",
        "operator",
        "--note",
        "issue 353 dotenv regression",
        "--data-dir",
        str(data_dir),
    ]
    return _invoke(arguments, (_SENTINEL, "ELSPETH_WEB__SESSION_DB_URL"))


@pytest.mark.parametrize(
    "global_options",
    [
        pytest.param(["--no-dotenv"], id="cwd-dotenv"),
        pytest.param(["--no-dotenv", "--env-file", ".env"], id="cwd-dotenv-and-explicit-env-file"),
    ],
)
def test_no_dotenv_ignores_a_dotenv_in_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, global_options: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _dotenv_file, relocated_store = _write_dotenv(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    exit_code, output, seen = _bootstrap_admin(global_options, data_dir)

    assert exit_code == 0, output
    assert seen == {_SENTINEL: None, "ELSPETH_WEB__SESSION_DB_URL": None}
    assert (data_dir / "sessions.db").is_file()
    assert not relocated_store.exists()


def test_without_no_dotenv_the_working_directory_dotenv_is_honoured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: the file the test above ignores is discovered from the cwd once the flag is absent."""
    monkeypatch.chdir(tmp_path)
    _dotenv_file, relocated_store = _write_dotenv(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    exit_code, output, seen = _bootstrap_admin([], data_dir)

    assert exit_code == 0, output
    assert seen == {_SENTINEL: "loaded", "ELSPETH_WEB__SESSION_DB_URL": f"sqlite:///{relocated_store}"}
    assert relocated_store.is_file()
    assert not (data_dir / "sessions.db").exists()


def test_explicit_env_file_is_honoured_without_no_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_cwd = tmp_path / "cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    dotenv_file, relocated_store = _write_dotenv(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    exit_code, output, seen = _bootstrap_admin(["--env-file", str(dotenv_file)], data_dir)

    assert exit_code == 0, output
    assert seen == {_SENTINEL: "loaded", "ELSPETH_WEB__SESSION_DB_URL": f"sqlite:///{relocated_store}"}
    assert relocated_store.is_file()


def test_a_dotenv_beside_the_package_is_not_loaded_from_another_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI loads the .env of cwd even when the caller's source directory has a .env."""
    fake_package = tmp_path / "elspeth"
    fake_package.mkdir()
    cli_file = fake_package / "cli.py"
    cli_file.touch()
    beside_package = fake_package / ".env"
    package_sentinel = "ELSPETH_TEST_ISSUE_353_PACKAGE_DOTENV_SENTINEL"
    beside_package.write_text(f"{package_sentinel}=beside_package\n", encoding="utf-8")
    monkeypatch.delenv(package_sentinel, raising=False)
    # python-dotenv's caller-based search reads the executing frame's filename.
    monkeypatch.setattr(elspeth.cli._load_dotenv, "__code__", elspeth.cli._load_dotenv.__code__.replace(co_filename=str(cli_file)))
    assert _nearest_dotenv(cli_file.parent) == beside_package
    assert dotenv_values(beside_package) == {package_sentinel: "beside_package"}
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    cwd_sentinel = "ELSPETH_TEST_ISSUE_353_CWD_DOTENV_SENTINEL"
    (cwd / ".env").write_text(f"{cwd_sentinel}=from_cwd\n", encoding="utf-8")
    monkeypatch.delenv(cwd_sentinel, raising=False)
    monkeypatch.chdir(cwd)

    exit_code, output, seen = _invoke(["plugins", "list"], (package_sentinel, cwd_sentinel))

    assert exit_code == 0, output
    assert seen == {package_sentinel: None, cwd_sentinel: "from_cwd"}


def _run_cli(cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (_ROOT / "src", _ROOT / "elspeth-lints" / "src")))}
    env.pop("DATABASE_URL", None)
    return subprocess.run(
        [sys.executable, "-c", "from elspeth.cli import app; app()", *arguments],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.fixture
def malformed_env_file(tmp_path: Path) -> Path:
    file = tmp_path / "malformed.env"
    file.write_text('BROKEN="unterminated\n', encoding="utf-8")
    return file


@pytest.mark.parametrize(
    ("arguments", "output_key"),
    [
        pytest.param(["plugins", "list", "--format", "json"], "source", id="plugins-list"),
        pytest.param(["plugins", "inspect", "source", "csv", "--format", "json"], "name", id="plugins-inspect"),
        pytest.param(["health", "--json", "--skip-web"], "checks", id="health"),
    ],
)
def test_dotenv_warning_stays_off_json_stdout(malformed_env_file: Path, arguments: list[str], output_key: str) -> None:
    result = _run_cli(malformed_env_file.parent, "--env-file", str(malformed_env_file), *arguments)
    assert result.returncode == 0, result.stderr
    assert output_key in json.loads(result.stdout)
    assert _PARSE_WARNING in result.stderr


def test_dotenv_warning_stays_off_executed_run_json_stdout(malformed_env_file: Path) -> None:
    """An executed ``run --format json`` writes only JSON event objects to stdout.

    The example's settings use repository-relative paths, so it is copied under the
    working directory and its outputs and audit database stay in ``tmp_path``.
    """
    example = malformed_env_file.parent / "examples" / "boolean_routing"
    example.mkdir(parents=True)
    for name in ("settings.yaml", "input.csv"):
        (example / name).write_bytes((_ROOT / "examples" / "boolean_routing" / name).read_bytes())

    result = _run_cli(
        malformed_env_file.parent,
        "--env-file",
        str(malformed_env_file),
        "run",
        "--settings",
        "examples/boolean_routing/settings.yaml",
        "--execute",
        "--format",
        "json",
    )

    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert events
    assert all(type(event) is dict for event in events)
    assert events[-1]["event"] == "execution_result"
    assert events[-1]["status"] == "completed"
    assert _PARSE_WARNING in result.stderr


def test_dotenv_warning_stays_on_text_stdout(malformed_env_file: Path) -> None:
    result = _run_cli(malformed_env_file.parent, "--env-file", str(malformed_env_file), "plugins", "list", "--format", "text")
    assert result.returncode == 0, result.stderr
    assert _PARSE_WARNING in result.stdout
    assert "SOURCES:" in result.stdout
    assert _PARSE_WARNING not in result.stderr


def test_explicit_missing_env_file_still_exits_one(tmp_path: Path) -> None:
    missing = tmp_path / "missing.env"
    result = _run_cli(tmp_path, "--env-file", str(missing), "plugins", "list")
    assert result.returncode == 1
    assert f"Error: .env file not found: {missing}" in result.stderr


def test_no_dotenv_still_warns_about_ignored_explicit_file(malformed_env_file: Path) -> None:
    result = _run_cli(
        malformed_env_file.parent, "--no-dotenv", "--env-file", str(malformed_env_file), "plugins", "list", "--format", "json"
    )
    assert result.returncode == 0, result.stderr
    assert "source" in json.loads(result.stdout)
    assert "Warning: --env-file ignored because --no-dotenv is set." in result.stderr
    assert _PARSE_WARNING not in result.stderr


def test_usage_error_leaves_dotenv_unloaded(malformed_env_file: Path) -> None:
    result = _run_cli(malformed_env_file.parent, "--env-file", str(malformed_env_file), "plugins", "inspect", "source")
    assert result.returncode == 2
    assert _PARSE_WARNING not in result.stdout
    assert _PARSE_WARNING not in result.stderr
