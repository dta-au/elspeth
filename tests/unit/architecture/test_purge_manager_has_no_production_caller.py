"""Whole-tree gate: no production module reaches the payload purge manager.

Payload purge is not available in this release. ``elspeth purge`` refuses with
``PurgeUnavailableError`` from ``elspeth.core.retention.availability``, and no
other entry point may call the purge manager in its place. This gate asserts
over the ENTIRE ``src/elspeth`` tree, so a green scoped run elsewhere proves
nothing about its subject.

Outside ``elspeth/core/retention`` a module may import only
``elspeth.core.retention.availability``. Every other route into the package is
refused: ``import``, ``from ... import`` (absolute or relative, the package
re-export included) and a dotted module-name string such as one handed to
``importlib.import_module``. Re-enabling purge removes this gate in the same
change.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from tests.helpers.tree_gate import iter_gate_sources

SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
PACKAGE_ROOT = SRC_ROOT / "elspeth"
RETENTION_DIR = PACKAGE_ROOT / "core" / "retention"
RETENTION_PACKAGE = "elspeth.core.retention"
ALLOWED_MODULE = "elspeth.core.retention.availability"


def _containing_package(path: Path) -> list[str]:
    """Dotted parts of the package a relative import in ``path`` resolves against."""
    return list(path.relative_to(SRC_ROOT).parent.parts)


def _absolute_module(node: ast.ImportFrom, path: Path) -> str:
    if node.level == 0:
        return node.module or ""
    package = _containing_package(path)
    base = package[: len(package) - (node.level - 1)]
    return ".".join([*base, node.module] if node.module else base)


def _reaches_retention(module: str) -> bool:
    if module == ALLOWED_MODULE:
        return False
    return module == RETENTION_PACKAGE or module.startswith(f"{RETENTION_PACKAGE}.")


def _from_import_reaches_retention(module: str, name: str) -> bool:
    if module == RETENTION_PACKAGE:
        return f"{module}.{name}" != ALLOWED_MODULE
    if module.startswith(f"{RETENTION_PACKAGE}."):
        return _reaches_retention(module)
    return f"{module}.{name}" == RETENTION_PACKAGE


def purge_manager_routes(tree: ast.AST, path: Path) -> list[str]:
    """Every route by which the module at ``path`` reaches the retention package beyond its availability module."""
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            hits.extend(f"{node.lineno}: import {alias.name}" for alias in node.names if _reaches_retention(alias.name))
        elif isinstance(node, ast.ImportFrom):
            module = _absolute_module(node, path)
            hits.extend(
                f"{node.lineno}: from {module} import {alias.name}"
                for alias in node.names
                if _from_import_reaches_retention(module, alias.name)
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _reaches_retention(node.value):
            hits.append(f"{node.lineno}: module name string {node.value!r}")
    return [f"{path.relative_to(SRC_ROOT)}:{hit}" for hit in hits]


def test_no_production_module_outside_retention_reaches_the_purge_manager() -> None:
    scanned = 0
    violations: list[str] = []
    for parsed in iter_gate_sources(PACKAGE_ROOT):
        if parsed.path.is_relative_to(RETENTION_DIR):
            continue
        scanned += 1
        violations.extend(purge_manager_routes(parsed.tree, parsed.path))
    assert scanned > 500, f"the gate scanned only {scanned} modules; it is not measuring the tree"
    assert not violations, f"payload purge is not available in this release; these modules reach the purge manager: {violations}"


def test_the_refusing_command_imports_only_the_availability_module() -> None:
    """Positive control on the live tree: the CLI imports the allowed module, and the scan sees that import."""
    cli = PACKAGE_ROOT / "cli.py"
    tree = ast.parse(cli.read_text(encoding="utf-8"))
    imported = {_absolute_module(node, cli) for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module is not None}
    assert ALLOWED_MODULE in imported
    assert purge_manager_routes(tree, cli) == []


@pytest.mark.parametrize(
    ("source", "module_path"),
    [
        ("from elspeth.core.retention.purge import PurgeManager", "elspeth/cli.py"),
        ("from elspeth.core.retention import PurgeManager", "elspeth/cli.py"),
        ("from elspeth.core import retention", "elspeth/cli.py"),
        ("import elspeth.core.retention.purge", "elspeth/cli.py"),
        ("import elspeth.core.retention", "elspeth/cli.py"),
        ("from ..retention.purge import PurgeManager", "elspeth/core/landscape/database.py"),
        ("from ..retention import purge", "elspeth/core/landscape/database.py"),
        ("from ..core.retention import PurgeResult", "elspeth/web/app.py"),
        ("from ...core.retention.purge import PurgeManager", "elspeth/web/composer/state.py"),
        ("importlib.import_module('elspeth.core.retention.purge')", "elspeth/cli.py"),
    ],
)
def test_the_scan_refuses_each_import_form(source: str, module_path: str) -> None:
    assert purge_manager_routes(ast.parse(source), SRC_ROOT / module_path)


@pytest.mark.parametrize(
    ("source", "module_path"),
    [
        ("from elspeth.core.retention.availability import PurgeUnavailableError", "elspeth/cli.py"),
        ("from elspeth.core.retention import availability", "elspeth/cli.py"),
        ("from ..retention.availability import PurgeUnavailableError", "elspeth/core/landscape/database.py"),
        ("from elspeth.core.landscape import retention_policy", "elspeth/cli.py"),
        ("x = 'elspeth.core.retention_extra'", "elspeth/cli.py"),
    ],
)
def test_the_scan_admits_the_availability_module_and_unrelated_names(source: str, module_path: str) -> None:
    assert purge_manager_routes(ast.parse(source), SRC_ROOT / module_path) == []
