"""Interpreter module admission requires provenance from the loaded module."""

import os
import sys
from importlib.machinery import FrozenImporter
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.unit.web.test_lean_startup import _ROOT, _run_startup


def test_lean_startup_checks_preloaded_external_file_under_frozen_name() -> None:
    name = "__hello__"
    assert FrozenImporter.find_spec(name) is not None
    temp_root = Path(os.environ.get("TMPDIR", _ROOT)).resolve()
    if temp_root.is_relative_to(Path("/tmp").resolve()):
        temp_root = _ROOT
    with TemporaryDirectory(dir=temp_root) as temp:
        directory = Path(temp).resolve()
        module = directory / f"{name}.py"
        module.write_text("imported = True\n", encoding="utf-8")
        result = _run_startup(directory, "cli-list", preloaded_module=module)
        assert result.returncode != 0
        assert f"outside dependency profile: {name}" in result.stderr
        assert "lean_startup_completed" not in result.stdout


def test_lean_startup_refuses_fileless_preload_without_frozen_provenance(tmp_path: Path) -> None:
    name = "__hello__"
    assert FrozenImporter.find_spec(name) is not None
    result = _run_startup(tmp_path, "cli-list", fileless_child=name)
    assert result.returncode != 0
    assert f"outside dependency profile: {name}\n" in result.stderr
    assert "lean_startup_completed" not in result.stdout


def test_lean_startup_refuses_fileless_builtin_preload_with_mismatched_loader(tmp_path: Path) -> None:
    name = "errno"
    assert name in sys.builtin_module_names
    result = _run_startup(tmp_path, "cli-list", fileless_child=name, fileless_loader="builtin-mismatch")
    assert result.returncode != 0
    assert f"outside dependency profile: {name}\n" in result.stderr
    assert "lean_startup_completed" not in result.stdout
