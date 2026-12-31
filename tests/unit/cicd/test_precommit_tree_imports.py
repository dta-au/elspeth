"""Check that local Python hooks import code from the tree being committed."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NotRequired, TypedDict

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / ".pre-commit-config.yaml"
VENV_PYTHON = ".venv/bin/python"
LINTS_PACKAGE = Path("elspeth-lints/src/elspeth_lints")
RUNTIME_HOOKS = ("check-contracts", "elspeth-lints-options-metadata")
MUTATIONS = {
    "check-contracts": (
        "env PYTHONPATH=src:elspeth-lints/src .venv/bin/python -m scripts.check_contracts --no-census-base",
        ".venv/bin/python -m scripts.check_contracts --no-census-base",
    ),
    "elspeth-lints-options-metadata": (
        "env PYTHONPATH=src:elspeth-lints/src .venv/bin/python -m elspeth_lints.core.cli check "
        "--rules plugin_contract.options_metadata --root .",
        "env PYTHONPATH=elspeth-lints/src .venv/bin/python -m elspeth_lints.core.cli check --rules plugin_contract.options_metadata --root .",
    ),
    "elspeth-lints-no-new-bespoke-enforcers": (
        "env PYTHONPATH=src:elspeth-lints/src .venv/bin/python -m elspeth_lints.core.cli check "
        "--rules meta.no-new-bespoke-cicd-enforcer --root .",
        "env PYTHONPATH=elspeth-lints/src .venv/bin/python -m elspeth_lints.core.cli check "
        "--rules meta.no-new-bespoke-cicd-enforcer --root .",
    ),
}


class _Hook(TypedDict):
    id: str
    entry: NotRequired[str]


@pytest.fixture(scope="module")
def config_text() -> str:
    return CONFIG.read_text(encoding="utf-8")


def _hooks(config_text: str) -> list[_Hook]:
    config = yaml.safe_load(config_text)
    return [hook for repo in config["repos"] for hook in repo["hooks"]]


def _assert_tree_pythonpath(config_text: str) -> None:
    hooks = _hooks(config_text)
    plain_count = sum(VENV_PYTHON in hook.get("entry", "") for hook in hooks)
    parsed_count = 0
    missing = []
    for hook in hooks:
        argv = shlex.split(hook.get("entry", ""))
        if VENV_PYTHON not in argv:
            continue
        parsed_count += 1
        if (
            len(argv) < 3
            or argv[0] != "env"
            or argv[2] != VENV_PYTHON
            or not argv[1].startswith("PYTHONPATH=")
            or argv[1].removeprefix("PYTHONPATH=").split(":")[:2] != ["src", "elspeth-lints/src"]
        ):
            missing.append(hook["id"])

    assert parsed_count > 0, "No venv Python hook entries found"
    assert parsed_count == plain_count, "Token and plain scans disagree on the number of venv Python hooks"
    assert not missing, f"Hooks missing tree-first PYTHONPATH: {', '.join(missing)}"


def test_venv_python_hooks_put_tree_roots_first(config_text: str) -> None:
    _assert_tree_pythonpath(config_text)


@pytest.fixture
def hook_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    stub = tree / "src/elspeth/__init__.py"
    stub.parent.mkdir(parents=True)
    stub.write_text(
        """\
import json
import os
import sys
from pathlib import Path

imports = {"elspeth": __file__}
if "elspeth_lints" in sys.modules:
    imports["elspeth_lints"] = sys.modules["elspeth_lints"].__file__
Path(os.environ["ELSPETH_PRECOMMIT_IMPORT_MARKER"]).write_text(json.dumps(imports), encoding="utf-8")
raise SystemExit(0)
""",
        encoding="utf-8",
    )
    (tree / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    shutil.copytree(REPO_ROOT / LINTS_PACKAGE, tree / LINTS_PACKAGE, ignore=shutil.ignore_patterns("__pycache__"))

    scripts = tree / "scripts"
    scripts.mkdir()
    (scripts / "__init__.py").touch()  # Mirror the inert package initializer in the real tree.
    shutil.copyfile(REPO_ROOT / "scripts/check_contracts.py", scripts / "check_contracts.py")
    return tree


def _assert_hook_imports_tree(config_text: str, hook_id: str, tree: Path) -> None:
    entry = next(hook["entry"] for hook in _hooks(config_text) if hook["id"] == hook_id)
    marker = tree / "imports.json"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("BASH_ENV", None)
    env.update(
        ELSPETH_PRECOMMIT_IMPORT_MARKER=str(marker),
        HOME=str(tree),
        PYTHONDONTWRITEBYTECODE="1",
        TMPDIR=str(tree),
        XDG_CACHE_HOME=str(tree / ".cache"),
    )
    # Replace the shell so the timeout applies to the hook process itself.
    result = subprocess.run(
        ["bash", "-c", f"exec {entry}"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    output = result.stdout + result.stderr
    assert marker.is_file(), f"{hook_id} did not import the fixture elspeth\n{output}"
    imports = json.loads(marker.read_text(encoding="utf-8"))
    assert result.returncode == 0, output
    assert Path(imports["elspeth"]).resolve() == tree.resolve() / "src/elspeth/__init__.py"
    if hook_id == "elspeth-lints-options-metadata":
        assert Path(imports["elspeth_lints"]).resolve() == tree.resolve() / LINTS_PACKAGE / "__init__.py"


@pytest.mark.parametrize("hook_id", RUNTIME_HOOKS)
def test_runtime_hook_imports_from_its_own_tree(config_text: str, hook_id: str, hook_tree: Path) -> None:
    _assert_hook_imports_tree(config_text, hook_id, hook_tree)


def _mutated_config(config_text: str, hook_id: str) -> str:
    original, replacement = MUTATIONS[hook_id]
    anchor = f"        entry: {original}\n"
    assert config_text.count(anchor) == 1, f"Expected one mutation anchor for {hook_id}"
    return config_text.replace(anchor, f"        entry: {replacement}\n", 1)


@pytest.mark.parametrize("hook_id", tuple(MUTATIONS))
def test_structure_check_rejects_missing_tree_roots(config_text: str, hook_id: str) -> None:
    mutated = _mutated_config(config_text, hook_id)
    with pytest.raises(AssertionError, match=rf"(?m)^Hooks missing tree-first PYTHONPATH: {hook_id}$"):
        _assert_tree_pythonpath(mutated)


@pytest.mark.parametrize("hook_id", RUNTIME_HOOKS)
def test_runtime_check_rejects_missing_tree_root(config_text: str, hook_id: str, hook_tree: Path) -> None:
    mutated = _mutated_config(config_text, hook_id)
    with pytest.raises(AssertionError, match=rf"(?m)^{hook_id} did not import the fixture elspeth$"):
        _assert_hook_imports_tree(mutated, hook_id, hook_tree)
