"""Whole-tree gate: payload purge refuses at its one authority, and nothing goes around it.

Payload purge is not available in this release. ``refuse_payload_purge`` in
``elspeth.core.retention.availability`` is the one refusal. This gate asserts
over the ENTIRE ``src/elspeth`` tree, so a green scoped run elsewhere proves
nothing about its subject. It pins three facts:

1. The refusal is the first statement of both purge entries: the ``elspeth
   purge`` command (``cli.py``, as the sole statement of a ``try`` whose
   handler reports the error) and ``PurgeManager.purge_payloads``.
2. ``PurgeManager.purge_payloads`` holds the only payload-store delete. Every
   ``.delete`` attribute in src (call or bound-method reference, plus
   ``getattr(..., "delete")``), except a route decorator such as
   ``@router.delete(...)``, is pinned as an exact set. A new site anywhere goes
   red and must be reviewed; only database-table and session-manager deletes
   join the set.
3. Outside ``elspeth/core/retention`` a module imports only
   ``elspeth.core.retention.availability``: no ``import``, ``from ... import``
   (absolute or relative) or dotted module-name string reaches the purge
   manager.

Re-enabling purge removes this gate in the same change.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest
from tests.helpers.tree_gate import iter_gate_sources

SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
PACKAGE_ROOT = SRC_ROOT / "elspeth"
RETENTION_DIR = PACKAGE_ROOT / "core" / "retention"
RETENTION_PACKAGE = "elspeth.core.retention"
ALLOWED_MODULE = "elspeth.core.retention.availability"
REFUSAL = "refuse_payload_purge"

# (module, enclosing qualified name, receiver) for every `.delete` site in src.
# Exactly one is a payload-store delete: PurgeManager.purge_payloads.
PAYLOAD_STORE_DELETE = ("elspeth/core/retention/purge.py", "PurgeManager.purge_payloads", "self._payload_store")
EXPECTED_DELETE_SITES: Counter[tuple[str, str, str]] = Counter(
    {
        PAYLOAD_STORE_DELETE: 1,
        ("elspeth/composer_mcp/server.py", "_dispatch_session_tool", "manager"): 1,
        ("elspeth/web/blobs/service.py", "BlobServiceImpl._delete_fork_blob_row_locked", "blobs_table"): 1,
        ("elspeth/web/blobs/service.py", "BlobServiceImpl._finalize_registered_fork_blob_deletion", "blob_deletion_cleanups_table"): 1,
        ("elspeth/web/blobs/service.py", "_discard_nonidempotent_reservation", "blobs_table"): 1,
        ("elspeth/web/secrets/user_store.py", "RepositoryUserSecretAuthority.delete_secret", "user_secrets_table"): 1,
    }
)
ENTRIES = (
    ("elspeth/cli.py", "purge"),
    ("elspeth/core/retention/purge.py", "PurgeManager.purge_payloads"),
)


# -- fact 1: the refusal is the first statement of both entries ---------------


def _functions(tree: ast.AST) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Every function in ``tree`` by qualified name (``Class.method`` or ``name``)."""
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[f"{prefix}{child.name}"] = child
                visit(child, f"{prefix}{child.name}.")

    visit(tree, "")
    return found


def _is_refusal_call(statement: ast.stmt) -> bool:
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Name)
        and statement.value.func.id == REFUSAL
        and not statement.value.args
        and not statement.value.keywords
    )


def refusal_is_first_statement(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the first statement after any docstring is the refusal, or a ``try`` whose whole body is the refusal."""
    body = function.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    if not body:
        return False
    first = body[0]
    if isinstance(first, ast.Try):
        return len(first.body) == 1 and _is_refusal_call(first.body[0]) and not first.orelse and not first.finalbody
    return _is_refusal_call(first)


def test_the_refusal_is_the_first_statement_of_both_purge_entries() -> None:
    for module, qualname in ENTRIES:
        path = SRC_ROOT / module
        functions = _functions(ast.parse(path.read_text(encoding="utf-8")))
        assert qualname in functions, f"purge entry {module}:{qualname} not found"
        assert refusal_is_first_statement(functions[qualname]), f"{module}:{qualname} does not start with {REFUSAL}()"


@pytest.mark.parametrize(
    "source",
    [
        'def purge():\n    """Doc."""\n    try:\n        refuse_payload_purge()\n    except E as e:\n        raise X from e\n',
        "def purge():\n    refuse_payload_purge()\n    work()\n",
        'class M:\n    def purge_payloads(self, refs):\n        """Doc."""\n        refuse_payload_purge()\n        return 1\n',
    ],
)
def test_the_first_statement_check_admits_the_refusal_forms(source: str) -> None:
    function = next(iter(_functions(ast.parse(source)).values()))
    assert refusal_is_first_statement(function)


@pytest.mark.parametrize(
    "source",
    [
        "def purge():\n    load_settings()\n    refuse_payload_purge()\n",
        "def purge():\n    try:\n        open_db()\n        refuse_payload_purge()\n    except E:\n        pass\n",
        "def purge():\n    try:\n        refuse_payload_purge()\n    except E:\n        pass\n    finally:\n        cleanup()\n",
        "def purge():\n    if flag:\n        refuse_payload_purge()\n",
        "def purge():\n    refuse_payload_purge(skip=True)\n",
        "def purge():\n    other.refuse_payload_purge()\n",
        'def purge():\n    """Only a docstring."""\n',
    ],
)
def test_the_first_statement_check_refuses_a_late_conditional_or_altered_refusal(source: str) -> None:
    function = next(iter(_functions(ast.parse(source)).values()))
    assert not refusal_is_first_statement(function)


# -- fact 2: one payload-store delete, inside purge_payloads -------------------


def delete_sites(tree: ast.AST, module: str) -> Counter[tuple[str, str, str]]:
    """Every ``.delete`` attribute and ``getattr(..., "delete")`` in ``tree``, by enclosing function and receiver."""
    decorator_attributes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(target, ast.Attribute):
                    decorator_attributes.add(id(target))

    sites: Counter[tuple[str, str, str]] = Counter()

    def visit(node: ast.AST, qualname: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{qualname}{child.name}." if qualname else f"{child.name}.")
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, f"{qualname}{child.name}.")
                continue
            enclosing = qualname.rstrip(".") or "<module>"
            if isinstance(child, ast.Attribute) and child.attr == "delete" and id(child) not in decorator_attributes:
                sites[(module, enclosing, ast.unparse(child.value))] += 1
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "getattr"
                and len(child.args) >= 2
                and isinstance(child.args[1], ast.Constant)
                and child.args[1].value == "delete"
            ):
                sites[(module, enclosing, f"getattr({ast.unparse(child.args[0])})")] += 1
            visit(child, qualname)

    visit(tree, "")
    return sites


def test_the_only_payload_store_delete_is_inside_purge_payloads() -> None:
    found: Counter[tuple[str, str, str]] = Counter()
    scanned = 0
    for parsed in iter_gate_sources(PACKAGE_ROOT):
        scanned += 1
        found += delete_sites(parsed.tree, str(parsed.path.relative_to(SRC_ROOT)))
    assert scanned > 500, f"the gate scanned only {scanned} modules; it is not measuring the tree"
    assert found[PAYLOAD_STORE_DELETE] == 1, "positive control: the purge manager's payload-store delete is seen"
    assert found == EXPECTED_DELETE_SITES, (
        "the set of .delete sites in src changed; payload purge is not available in this release and the purge "
        f"manager holds the only payload-store delete. Added: {dict(found - EXPECTED_DELETE_SITES)}; "
        f"removed: {dict(EXPECTED_DELETE_SITES - found)}"
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("class S:\n    def sweep(self):\n        self.store.delete(ref)\n", ("m.py", "S.sweep", "self.store")),
        ("def f(store):\n    remover = store.delete\n    remover(ref)\n", ("m.py", "f", "store")),
        ("def f(store):\n    getattr(store, 'delete')(ref)\n", ("m.py", "f", "getattr(store)")),
        ("payload_store.delete(ref)\n", ("m.py", "<module>", "payload_store")),
        ("async def f(s):\n    await s.delete(ref)\n", ("m.py", "f", "s")),
    ],
)
def test_the_delete_scan_sees_each_form(source: str, expected: tuple[str, str, str]) -> None:
    assert delete_sites(ast.parse(source), "m.py") == Counter({expected: 1})


def test_the_delete_scan_ignores_route_decorators() -> None:
    source = "@router.delete('/x')\nasync def remove():\n    return None\n"
    assert delete_sites(ast.parse(source), "m.py") == Counter()


# -- fact 3: no production module outside retention reaches the purge manager --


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
        ("from elspeth.core.retention import refuse_payload_purge", "elspeth/cli.py"),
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
def test_the_import_scan_refuses_each_import_form(source: str, module_path: str) -> None:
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
def test_the_import_scan_admits_the_availability_module_and_unrelated_names(source: str, module_path: str) -> None:
    assert purge_manager_routes(ast.parse(source), SRC_ROOT / module_path) == []
