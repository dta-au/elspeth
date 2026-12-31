"""Tests for the skill RGR CLI entrypoint."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from scripts.skill_rgr import run

REPO_ROOT = Path(__file__).resolve().parents[3]

_SCENARIOS = (
    ("batch1", "batch1_mechanical_fact_fixes"),
    ("batch1_pressured", "batch1_pressured"),
    ("batch1_refactor_incomplete", "batch1_refactor_incomplete"),
    ("batch1_refactor_insist", "batch1_refactor_insist"),
    ("batch1_refactor_override", "batch1_refactor_override"),
    ("batch3_bootstrap", "batch3_bootstrap"),
    ("batch3_contract_loop", "batch3_contract_loop"),
    ("batch3_contract_loop_insist", "batch3_contract_loop_insist"),
    ("calibration", "calibration"),
)


@pytest.mark.parametrize(("name", "expected_scenario_name"), _SCENARIOS)
def test_closed_scenario_registry_loads_every_supported_scenario(name: str, expected_scenario_name: str) -> None:
    scenario = run._load_scenario(name)

    assert scenario.name == expected_scenario_name


def test_closed_scenario_registry_rejects_unknown_before_import() -> None:
    with pytest.raises(ValueError, match="Unknown scenario"):
        run._load_scenario("unknown")


def test_scenarios_take_no_top_level_module_name() -> None:
    """A scenario file must not hide a module of the same name elsewhere, such as the battery's ``calibration``."""
    names = [name for name, _ in _SCENARIOS]
    probe = (
        "import importlib.util, json, sys\n"
        "from scripts.skill_rgr import run\n"
        f"names = {names!r}\n"
        "loaded = [run._load_scenario(name).name for name in names]\n"
        "taken = [name for name in names if name in sys.modules or importlib.util.find_spec(name)]\n"
        "print(json.dumps([len(loaded), taken]))\n"
    )
    result = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT, text=True, capture_output=True, check=True)

    assert json.loads(result.stdout) == [len(names), []]


def test_help_does_not_import_harness_before_argument_parsing(tmp_path: Path) -> None:
    sitecustomize = tmp_path / "sitecustomize.py"
    sitecustomize.write_text(
        "\n".join(
            [
                "import importlib.abc",
                "import sys",
                "",
                "class BlockHarness(importlib.abc.MetaPathFinder):",
                "    def find_spec(self, fullname, path, target=None):",
                "        if fullname == 'harness':",
                "            raise RuntimeError('harness imported before args parsed')",
                "        return None",
                "",
                "sys.meta_path.insert(0, BlockHarness())",
            ]
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{tmp_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else str(tmp_path)

    result = subprocess.run(
        [sys.executable, "-m", "scripts.skill_rgr.run", "--help"],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    # Python 3.14 argparse names the interpreter by its basename (CI runs .venv/bin/python3).
    assert f"usage: {Path(sys.executable).name} -m scripts.skill_rgr.run" in result.stdout
    assert "harness imported before args parsed" not in result.stderr


_KEY = "ELSPETH_TEST_SKILL_RGR_KEY"


def _run_main(monkeypatch: pytest.MonkeyPatch, *options: str) -> list[str | None]:
    """Run the entry point without a provider; return the key each model run would have used."""
    import harness  # type: ignore[import-not-found]

    keys: list[str | None] = []

    def record_key(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        keys.append(os.environ.get(_KEY))
        return []

    monkeypatch.setattr(harness, "run_scenario", record_key)
    monkeypatch.setattr(sys, "argv", ["run", "calibration", *options])
    # ``load_dotenv`` writes ``os.environ`` directly; restore it afterwards.
    with patch.dict(os.environ, os.environ.copy(), clear=True):
        run.main()
    return keys


def test_env_file_supplies_the_provider_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    named = tmp_path / "keys.env"
    named.write_text(f"{_KEY}=from-named-file\n", encoding="utf-8")

    assert _run_main(monkeypatch, "--env-file", str(named)) == ["from-named-file"]
    assert _run_main(monkeypatch) == [None]


def test_an_env_file_that_sets_nothing_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.env"

    with pytest.raises(SystemExit) as refused:
        _run_main(monkeypatch, "--env-file", str(missing))

    assert refused.value.code == 2
    assert str(missing) in capsys.readouterr().err


def test_the_harness_loads_no_dotenv_by_itself(tmp_path: Path) -> None:
    """A copy of the harness in a checkout-shaped folder leaves that checkout's ``.env`` alone, and litellm does too."""
    copy = tmp_path / "scripts" / "skill_rgr" / "harness.py"
    copy.parent.mkdir(parents=True)
    copy.write_bytes((REPO_ROOT / "scripts" / "skill_rgr" / "harness.py").read_bytes())
    (tmp_path / ".env").write_text(f"{_KEY}=from-checkout\n", encoding="utf-8")
    child = copy.with_name("start.py")
    child.write_text(
        "import os\n"
        "assert 'LITELLM_MODE' not in os.environ\n"
        "import dotenv\n"
        "searches = []\n"
        "dotenv.load_dotenv = lambda *args, **kwargs: searches.append(args)\n"
        "import harness\n"
        "import litellm\n"
        f"print(os.environ.get({_KEY!r}), len(searches))\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.pop("LITELLM_MODE", None)
    env.pop(_KEY, None)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")

    result = subprocess.run([sys.executable, str(child)], cwd=tmp_path, env=env, text=True, capture_output=True, check=False)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "None 0\n"
