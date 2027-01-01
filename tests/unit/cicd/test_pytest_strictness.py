"""The repository's pytest configuration enforces marker and config strictness.

CI splits the suite into required jobs by marker name (the default selection,
``testcontainer`` and ``timing_sensitive``), so a misspelled marker must fail
collection instead of silently moving a test between jobs. pytest 9 applies the
``--strict-*`` flags as ini overrides that are read before ``addopts`` is
merged, so the flags had no effect from ``addopts``; strictness is configured as
ini options and pinned here by its effect.

The plugin-owned ``env_files`` key is left to pytest-dotenv's default so that
strict_config still accepts a run that disables the plugin; that default, and
the ``.env`` loading it gives, are pinned here too.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from tests.helpers.child_environment import child_environment

ROOT = Path(__file__).resolve().parents[3]


def _run_pytest_under_repository_configuration(tmp_path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    environment = child_environment()
    # The child can explicitly load tests.conftest from its temporary cwd.
    environment["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / "elspeth-lints/src"), str(ROOT)])
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(tmp_path),
            "-n",
            "0",
            "-p",
            "no:cacheprovider",
            *arguments,
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_effective_configuration_is_strict(pytestconfig: pytest.Config) -> None:
    assert pytestconfig.getini("strict_markers") is True
    assert pytestconfig.getini("strict_config") is True


def test_child_keeps_coverage_and_worktree_paths_but_owns_runner_options(monkeypatch: pytest.MonkeyPatch) -> None:
    controls = {
        "PYTEST_ADDOPTS": "-m live_provider -p no:dotenv -n 2",
        "PYTEST_PLUGINS": "parent_plugin",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_XDIST_WORKER": "gw3",
        "PYTEST_XDIST_WORKER_COUNT": "4",
        "PYTEST_XDIST_TESTRUNUID": "parent",
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "4",
        "PYTEST_WORKERS": "4",
        "XDIST_TESTRUNUID": "parent",
        "RUFF_OUTPUT_FORMAT": "json",
    }
    roots = os.pathsep.join([str(ROOT / "src"), str(ROOT / "elspeth-lints/src")])
    for name, value in controls.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PYTHONPATH", roots)
    monkeypatch.setenv("COVERAGE_FILE", "coverage-data")

    env = child_environment()
    assert controls.keys().isdisjoint(env)
    assert env["PYTHONPATH"] == roots
    assert env["COVERAGE_FILE"] == "coverage-data"
    assert child_environment(PYTEST_PLUGINS="xdist.plugin")["PYTEST_PLUGINS"] == "xdist.plugin"
    assert all(os.environ[name] == value for name, value in controls.items())


def test_unregistered_marker_fails_collection_under_the_repository_configuration(tmp_path: Path) -> None:
    planted = tmp_path / "test_planted.py"
    planted.write_text(
        "import pytest\n\n\n@pytest.mark.unregistered_marker_name\ndef test_planted() -> None:\n    pass\n", encoding="utf-8"
    )

    result = _run_pytest_under_repository_configuration(tmp_path, str(planted))

    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.INTERRUPTED, output
    assert "'unregistered_marker_name' not found in `markers` configuration option" in output, output


def test_dotenv_plugin_reads_dot_env_by_default(tmp_path: Path) -> None:
    # pyproject.toml does not set the plugin-owned ``env_files`` key, so which
    # file loads rests on pytest-dotenv's own default.
    (tmp_path / ".env").write_text("", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "import pytest\n\n\ndef pytest_configure(config: pytest.Config) -> None:\n"
        "    print(f'env_files={config.getini(\"env_files\")!r}')\n",
        encoding="utf-8",
    )
    planted = tmp_path / "test_planted.py"
    planted.write_text("def test_planted() -> None:\n    pass\n", encoding="utf-8")

    result = _run_pytest_under_repository_configuration(tmp_path, "-p", "dotenv", "-s", str(planted))

    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.OK, output
    assert "env_files=['.env']" in result.stdout.splitlines(), output


_DOTENV_PROBE = "ELSPETH_STRICTNESS_DOTENV_PROBE"


def _plant_dotenv_probe(tmp_path: Path) -> Path:
    (tmp_path / ".env").write_text(f"{_DOTENV_PROBE}=planted\n", encoding="utf-8")
    planted = tmp_path / "test_planted.py"
    planted.write_text(
        f"import os\n\n\ndef test_planted() -> None:\n    print('{_DOTENV_PROBE}=' + str(os.environ.get('{_DOTENV_PROBE}')))\n",
        encoding="utf-8",
    )
    return planted


def test_dot_env_is_loaded_under_the_repository_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_DOTENV_PROBE, raising=False)
    planted = _plant_dotenv_probe(tmp_path)

    result = _run_pytest_under_repository_configuration(tmp_path, "-s", str(planted))

    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.OK, output
    assert f"{_DOTENV_PROBE}=planted" in output, output


def test_disabling_the_dotenv_plugin_is_accepted_and_loads_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Callers that must not see ``.env`` (the evidence-selector collector)
    # disable the plugin; strict_config must still accept the configuration.
    monkeypatch.delenv(_DOTENV_PROBE, raising=False)
    planted = _plant_dotenv_probe(tmp_path)

    result = _run_pytest_under_repository_configuration(tmp_path, "-p", "no:dotenv", "-s", str(planted))

    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.OK, output
    assert f"{_DOTENV_PROBE}=None" in output, output


def _plant_envfile_case(tmp_path: Path, expected_value: str | None) -> tuple[Path, Path]:
    envfile = tmp_path / "foo"
    envfile.write_text(f"{_DOTENV_PROBE}=planted\n", encoding="utf-8")
    planted = tmp_path / "test_planted.py"
    planted.write_text(
        f"import os\n\n\ndef test_planted() -> None:\n    assert os.environ.get({_DOTENV_PROBE!r}) == {expected_value!r}\n",
        encoding="utf-8",
    )
    return envfile, planted


def test_implicit_envfile_is_not_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_DOTENV_PROBE, raising=False)
    _, planted = _plant_envfile_case(tmp_path, expected_value=None)

    result = _run_pytest_under_repository_configuration(tmp_path, "-p", "tests.conftest", "-p", "dotenv", "-o", "env_files=", str(planted))

    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr


@pytest.mark.parametrize("absolute", [True, False], ids=["absolute-path", "relative-default-name"])
def test_explicit_envfile_is_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, absolute: bool) -> None:
    monkeypatch.setenv(_DOTENV_PROBE, "exported")
    envfile, planted = _plant_envfile_case(tmp_path, expected_value="planted")
    option = f"--envfile={envfile if absolute else envfile.name}"

    result = _run_pytest_under_repository_configuration(
        tmp_path, "-p", "tests.conftest", "-p", "dotenv", "-o", "env_files=", option, str(planted)
    )

    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr


def test_dotenv_free_environment_runs_without_the_dotenv_plugin(tmp_path: Path) -> None:
    planted = tmp_path / "test_planted.py"
    planted.write_text(
        "def test_planted(dotenv_free_environment: None) -> None:\n    print('dotenv-free fixture ready')\n",
        encoding="utf-8",
    )

    result = _run_pytest_under_repository_configuration(tmp_path, "-p", "tests.conftest", "-p", "no:dotenv", "-s", str(planted))

    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.OK, output
    assert "dotenv-free fixture ready" in result.stdout, output


def test_unknown_config_option_fails_under_the_repository_configuration(tmp_path: Path) -> None:
    planted = tmp_path / "test_planted.py"
    planted.write_text("def test_planted() -> None:\n    pass\n", encoding="utf-8")

    result = _run_pytest_under_repository_configuration(tmp_path, "-o", "unknown_config_option_name=1", str(planted))

    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, output
    assert "Unknown config option: unknown_config_option_name" in output, output
