"""Whole-tree gate: payload purge refuses at its one authority, and nothing goes around it.

Payload purge is not available in this release. ``refuse_payload_purge`` in
``elspeth.core.retention.availability`` is the one refusal. This gate asserts
over the ENTIRE ``src/elspeth`` tree, so a green scoped run elsewhere proves
nothing about its subject. It pins four facts:

1. The refusal is the first statement of both purge entries: the ``elspeth
   purge`` command (``cli.py``) and ``PurgeManager.purge_payloads``. The
   command's whole body is pinned: ``try`` holding only the refusal, one
   ``except PurgeUnavailableError`` handler that only echoes the error and
   raises ``typer.Exit(1)`` from it, and nothing else. In both modules the
   refusal names are imported once from the availability module and never
   rebound or shadowed.
2. ``PurgeManager._purge_payloads_body`` holds the only payload-store delete.
   Every ``.delete`` attribute in src (call or bound-method reference, plus
   ``getattr(..., "delete")``), except a route decorator such as
   ``@router.delete(...)``, is pinned as an exact set. A new site anywhere goes
   red and must be reviewed; only database-table and session-manager deletes
   join the set. A companion inventory pins store capabilities, callbacks,
   path operations, publication writers and Landscape text classifications.
3. The private body's only reference in src is the call in
   ``PurgeManager.purge_payloads``, whose whole body is the refusal and then
   ``return self._purge_payloads_body(...)``. No other caller, alias or
   ``getattr`` name string reaches the body. Tests reach the body directly to
   keep the deletion logic tested; no runtime switch exists.
4. Outside ``elspeth/core/retention`` a module imports only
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
from sqlalchemy import String
from tests.helpers.tree_gate import iter_gate_sources
from tests.unit.architecture.payload_purge_inventory import payload_sites
from tests.unit.architecture.payload_purge_sites import (
    EXPECTED_SITES,
    EXPORT_REFERENCES,
    OTHER_TEXT,
    PARENT_REFERENCES,
    RECOVERY_AND_MEMBER_DIGESTS,
)

from elspeth.core.landscape.schema import metadata
from elspeth.core.payload_ledger.semantics import FieldRole, classify_landscape_fields

SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
PACKAGE_ROOT = SRC_ROOT / "elspeth"
RETENTION_DIR = PACKAGE_ROOT / "core" / "retention"
RETENTION_PACKAGE = "elspeth.core.retention"
ALLOWED_MODULE = "elspeth.core.retention.availability"
REFUSAL = "refuse_payload_purge"

# (module, enclosing qualified name, receiver) for every `.delete` site in src.
# Exactly one is a payload-store delete: PurgeManager._purge_payloads_body.
BODY = "_purge_payloads_body"
PAYLOAD_STORE_DELETE = ("elspeth/core/retention/purge.py", f"PurgeManager.{BODY}", "self._payload_store")
EXPECTED_DELETE_SITES: Counter[tuple[str, str, str]] = Counter(
    {
        PAYLOAD_STORE_DELETE: 1,
        ("elspeth/composer_mcp/server.py", "_dispatch_session_tool", "manager"): 1,
        ("elspeth/web/blobs/service.py", "BlobServiceImpl._delete_fork_blob_row_locked", "blobs_table"): 1,
        ("elspeth/web/blobs/service.py", "BlobServiceImpl._finalize_registered_fork_blob_deletion", "blob_deletion_cleanups_table"): 1,
        ("elspeth/web/blobs/service.py", "_discard_nonidempotent_reservation", "blobs_table"): 1,
        ("elspeth/web/secrets/user_store.py", "RepositoryUserSecretAuthority.delete_secret", "user_secrets_table"): 1,
        # Private Sessions import copies and attempts, both SQLAlchemy tables.
        ("elspeth/web/sessions/shared_imports.py", "_delete_files_on", "files"): 1,
        ("elspeth/web/sessions/shared_imports.py", "publish_import_on", "attempts"): 1,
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


# The CLI entry is pinned whole: the refusal in a ``try``, one handler for the
# owned error that only echoes it and exits 1, and nothing else. A settings or
# secrets load placed in the handler, after the ``try`` or inside the echoed
# text would otherwise run before the refusal is reported.
UNAVAILABLE_ERROR = "PurgeUnavailableError"


def _is_typer_call(node: ast.expr, attribute: str) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attribute
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "typer"
    )


def _is_error_echo(statement: ast.stmt, error_name: str) -> bool:
    """``typer.echo(f"...{error_name}...", err=True)`` with nothing but text and the caught error in the message."""
    if not (isinstance(statement, ast.Expr) and _is_typer_call(statement.value, "echo")):
        return False
    call = statement.value
    assert isinstance(call, ast.Call)
    if len(call.args) != 1 or not isinstance(call.args[0], ast.JoinedStr):
        return False
    if [(keyword.arg, ast.dump(keyword.value)) for keyword in call.keywords] != [("err", ast.dump(ast.Constant(True)))]:
        return False
    for part in call.args[0].values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            continue
        if (
            isinstance(part, ast.FormattedValue)
            and isinstance(part.value, ast.Name)
            and part.value.id == error_name
            and part.conversion == -1
            and part.format_spec is None
        ):
            continue
        return False
    return True


def _is_exit_one_from(statement: ast.stmt, error_name: str) -> bool:
    """``raise typer.Exit(1) from error_name``."""
    return (
        isinstance(statement, ast.Raise)
        and statement.exc is not None
        and _is_typer_call(statement.exc, "Exit")
        and isinstance(statement.exc, ast.Call)
        and [ast.dump(argument) for argument in statement.exc.args] == [ast.dump(ast.Constant(1))]
        and not statement.exc.keywords
        and isinstance(statement.cause, ast.Name)
        and statement.cause.id == error_name
    )


def cli_entry_is_only_the_refusal_and_its_report(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """The whole body (after any docstring) is ``try: refusal() except PurgeUnavailableError as e: echo(e); raise Exit(1) from e``."""
    body = function.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], ast.Try):
        return False
    attempt = body[0]
    if len(attempt.body) != 1 or not _is_refusal_call(attempt.body[0]) or attempt.orelse or attempt.finalbody:
        return False
    if len(attempt.handlers) != 1:
        return False
    handler = attempt.handlers[0]
    if not (isinstance(handler.type, ast.Name) and handler.type.id == UNAVAILABLE_ERROR and handler.name):
        return False
    return len(handler.body) == 2 and _is_error_echo(handler.body[0], handler.name) and _is_exit_one_from(handler.body[1], handler.name)


def names_bind_only_to_the_availability_module(tree: ast.Module, names: frozenset[str]) -> bool:
    """Each name is imported once from the availability module at module level and bound nowhere else in the module."""
    imported: list[str] = []
    for statement in tree.body:
        if isinstance(statement, ast.ImportFrom) and statement.level == 0 and statement.module == ALLOWED_MODULE:
            imported.extend(alias.name for alias in statement.names if alias.name in names and alias.asname is None)
    if sorted(imported) != sorted(names):
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names:
            return False
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id in names:
            return False
        if isinstance(node, ast.arg) and node.arg in names:
            return False
        if isinstance(node, ast.ExceptHandler) and node.name in names:
            return False
        if isinstance(node, (ast.Global, ast.Nonlocal)) and names.intersection(node.names):
            return False
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        from_availability = isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == ALLOWED_MODULE
        # Any other import binding one of the names, or an alias onto one of them from the availability module.
        bound = (
            {alias.asname for alias in node.names}
            if from_availability
            else {alias.asname or alias.name.split(".")[0] for alias in node.names}
        )
        if names.intersection(bound):
            return False
    return True


ENTRY_NAMES = {
    "elspeth/cli.py": frozenset({REFUSAL, UNAVAILABLE_ERROR}),
    "elspeth/core/retention/purge.py": frozenset({REFUSAL}),
}


def test_the_cli_purge_entry_is_only_the_refusal_and_its_report() -> None:
    functions = _functions(ast.parse((SRC_ROOT / "elspeth/cli.py").read_text(encoding="utf-8")))
    assert "purge" in functions, "positive control: the CLI purge command is found"
    assert cli_entry_is_only_the_refusal_and_its_report(functions["purge"]), (
        "elspeth/cli.py:purge must be exactly `try: refuse_payload_purge()` with one `except PurgeUnavailableError as e:` "
        "handler that only echoes the error and raises typer.Exit(1) from it; nothing else in the command may run before the refusal is reported"
    )


def test_the_refusal_names_bind_only_to_the_availability_module() -> None:
    for module, names in ENTRY_NAMES.items():
        tree = ast.parse((SRC_ROOT / module).read_text(encoding="utf-8"))
        assert names_bind_only_to_the_availability_module(tree, names), (
            f"{module}: {sorted(names)} must be imported once from {ALLOWED_MODULE} and not rebound or shadowed"
        )


_CLI_ENTRY = (
    "def purge():\n"
    '    """Doc."""\n'
    "    try:\n"
    "        refuse_payload_purge()\n"
    "    except PurgeUnavailableError as refusal:\n"
    '        typer.echo(f"Error: {refusal}", err=True)\n'
    "        raise typer.Exit(1) from refusal\n"
)


def _cli_entry_with(old: str, new: str) -> str:
    assert _CLI_ENTRY.count(old) == 1, old
    return _CLI_ENTRY.replace(old, new)


def test_the_cli_entry_check_admits_the_refusal_and_its_report() -> None:
    function = next(iter(_functions(ast.parse(_CLI_ENTRY)).values()))
    assert cli_entry_is_only_the_refusal_and_its_report(function)


@pytest.mark.parametrize(
    "source",
    [
        # the reviewer's mutant: a settings and secrets load inside the handler
        _cli_entry_with(
            '        typer.echo(f"Error: {refusal}", err=True)\n',
            '        with suppress(Exception):\n            _load_settings_with_secrets(Path("settings.yaml"))\n'
            '        typer.echo(f"Error: {refusal}", err=True)\n',
        ),
        _cli_entry_with("        raise typer.Exit(1) from refusal\n", "        pass\n    open_db()\n"),
        _cli_entry_with("        raise typer.Exit(1) from refusal\n", "        return\n"),
        _cli_entry_with('f"Error: {refusal}"', 'f"Error: {load_settings()}"'),
        _cli_entry_with('f"Error: {refusal}"', 'f"Error: {refusal!r}"'),
        _cli_entry_with(", err=True)", ")"),
        _cli_entry_with("typer.Exit(1) from refusal", "typer.Exit(0) from refusal"),
        _cli_entry_with("typer.Exit(1) from refusal", "typer.Exit(1)"),
        _cli_entry_with("except PurgeUnavailableError as refusal", "except Exception as refusal"),
        _cli_entry_with("        raise typer.Exit(1) from refusal\n", "        raise typer.Exit(1) from refusal\n    open_db()\n"),
        _cli_entry_with(
            "        raise typer.Exit(1) from refusal\n",
            "        raise typer.Exit(1) from refusal\n    except OSError as other:\n        load_settings()\n        raise typer.Exit(1) from other\n",
        ),
    ],
)
def test_the_cli_entry_check_refuses_any_work_around_the_report(source: str) -> None:
    function = next(iter(_functions(ast.parse(source)).values()))
    assert not cli_entry_is_only_the_refusal_and_its_report(function)


_BINDING = "from elspeth.core.retention.availability import PurgeUnavailableError, refuse_payload_purge\n"
_BOUND = frozenset({REFUSAL, UNAVAILABLE_ERROR})


def test_the_binding_check_admits_the_availability_import() -> None:
    assert names_bind_only_to_the_availability_module(ast.parse(_BINDING + "\n\ndef purge():\n    refuse_payload_purge()\n"), _BOUND)


@pytest.mark.parametrize(
    "source",
    [
        "from elspeth.core.retention.other import PurgeUnavailableError, refuse_payload_purge\n",
        _BINDING + "\n\ndef refuse_payload_purge():\n    return None\n",
        _BINDING + "refuse_payload_purge = lambda: None\n",
        _BINDING + "from local import refuse_payload_purge\n",
        _BINDING + "import shim as refuse_payload_purge\n",
        _BINDING + "\n\ndef f(refuse_payload_purge):\n    return refuse_payload_purge\n",
        _BINDING + "\n\nclass PurgeUnavailableError(Exception):\n    pass\n",
        "from elspeth.core.retention.availability import PurgeUnavailableError, refuse_payload_purge as refuse_payload_purge\n",
        "from elspeth.core.retention.availability import PurgeUnavailableError\n",
        _BINDING + "\n\ndef g():\n    global refuse_payload_purge\n",
    ],
)
def test_the_binding_check_refuses_a_shadow_or_another_source(source: str) -> None:
    assert not names_bind_only_to_the_availability_module(ast.parse(source), _BOUND)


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


def _checked_delete_sites(tree: ast.Module, module: str) -> Counter[tuple[str, str, str]]:
    expected = Counter(EXPECTED_SITES.get(module.removeprefix("elspeth/"), ()))
    observed = payload_sites(tree)
    assert observed == expected, (
        f"Payload inventory changed in {module}. Review the capability and its operands. "
        f"Added {dict(observed - expected)}, removed {dict(expected - observed)}"
    )
    return delete_sites(tree, module)


def test_the_only_payload_store_delete_is_inside_the_private_purge_body() -> None:
    """Pin the static deletion and payload inventory, without claiming dynamic dispatch coverage."""
    found: Counter[tuple[str, str, str]] = Counter()
    scanned: set[str] = set()
    for parsed in iter_gate_sources(PACKAGE_ROOT):
        scanned.add(parsed.path.relative_to(PACKAGE_ROOT).as_posix())
        found += _checked_delete_sites(parsed.tree, parsed.path.relative_to(SRC_ROOT).as_posix())
    assert len(scanned) > 500, f"the gate scanned only {len(scanned)} modules; it is not measuring the tree"
    assert not EXPECTED_SITES.keys() - scanned, f"Missing payload inventory modules: {EXPECTED_SITES.keys() - scanned}"
    assert found[PAYLOAD_STORE_DELETE] == 1, "positive control: the purge manager's payload-store delete is seen"
    assert found == EXPECTED_DELETE_SITES, (
        "the set of .delete sites in src changed. Added: "
        f"{dict(found - EXPECTED_DELETE_SITES)}; removed: {dict(EXPECTED_DELETE_SITES - found)}. "
        "What to do: if an added site deletes from something other than a payload store (a database table, a "
        "session manager), add its (module, enclosing function, receiver) key to EXPECTED_DELETE_SITES. If it "
        f"deletes from a payload store, do not add it: route the deletion through PurgeManager.{BODY}, which is "
        "reached only after the purge refusal. For a removed or renamed site, update its key."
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


def test_landscape_text_classification() -> None:
    """Check live text-column membership and reference widths, without interpreting nested content."""
    live = {
        f"{table.name}.{column.name}": str(column.type)
        for table in metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, String)
    }
    classified = Counter(f"{table}.{name}" for table, names in OTHER_TEXT.items() for name in names)
    for references in (PARENT_REFERENCES, RECOVERY_AND_MEMBER_DIGESTS, EXPORT_REFERENCES):
        classified.update(references.keys())
        assert {name: live[name] for name in references} == references
    assert classified == Counter(live.keys())
    roles = classify_landscape_fields(metadata, other_text=OTHER_TEXT)
    assert roles.keys() == live.keys()
    assert {key for key, field in roles.items() if field.role is FieldRole.EXPORT} == EXPORT_REFERENCES.keys()
    assert {
        key for key, field in roles.items() if field.role in {FieldRole.COALESCE, FieldRole.SINK_MEMBER}
    } == RECOVERY_AND_MEMBER_DIGESTS.keys()
    assert {key: roles[key].role for key in PARENT_REFERENCES} == {
        "rows.source_data_ref": FieldRole.SOURCE,
        "tokens.token_data_ref": FieldRole.TOKEN,
        "operations.input_data_ref": FieldRole.INPUT,
        "operations.output_data_ref": FieldRole.OUTPUT,
        "calls.request_ref": FieldRole.REQUEST,
        "calls.response_ref": FieldRole.RESPONSE,
        "routing_events.reason_ref": FieldRole.ROUTING,
        "aggregation_result_outputs.token_data_ref": FieldRole.AGGREGATION,
    }


# Each snippet can also be appended verbatim to its named production module
# in a disposable tree for a comparison with the original deletion gate.
_PLANTS = (
    (
        "web/execution/service.py",
        "def claim(db, permit):\n    return stage_for_permit(db, permit=permit)",
        "route",
        "stage_for_permit(db, permit=permit)",
    ),
    (
        "web/execution/service.py",
        "def open_run(binding):\n    return FilesystemPayloadStore.open_existing(binding)",
        "route",
        "FilesystemPayloadStore.open_existing(binding)",
    ),
    ("web/app.py", "def bind(db, root):\n    return provision_share_root(db, root)", "route", "provision_share_root(db, root)"),
    (
        "web/shareable_reviews/service.py",
        "def mint(service, write):\n    write(service.grants.create, snapshot=blob)",
        "grant value",
        "write(service.grants.create, snapshot=blob)",
    ),
    ("core/payload_store.py", "def purge(db, binding):\n    execute_purge_batch(db, binding)", "route", "execute_purge_batch(db, binding)"),
    ("core/payload_store.py", "def purge(db, binding):\n    execute_purge_pass(db, binding)", "route", "execute_purge_pass(db, binding)"),
    ("core/payload_store.py", "def qualify(db):\n    return PurgeQualification(db=db)", "construct", "PurgeQualification(db=db)"),
    ("core/payload_store.py", "def oversee():\n    return LocalSupervisor()", "construct", "LocalSupervisor()"),
    ("core/payload_store.py", "def take(conn):\n    issuance.transfer_on(conn)", "route", "issuance.transfer_on(conn)"),
    (
        "core/payload_store.py",
        "def admit(conn):\n    issuance.confirm_transfer_on(conn)",
        "route",
        "issuance.confirm_transfer_on(conn)",
    ),
    (
        "core/payload_store.py",
        "from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore as View\ndef probe(db, root):\n    return View(db, root)",
        "construct",
        "View(db, root)",
    ),
    ("core/payload_store.py", "def run(issuer, permit):\n    issuer.dispatch(permit)", "route", "issuer.dispatch(permit)"),
    (
        "core/payload_store.py",
        "from elspeth.core.payload_ledger.effects import PayloadIssuer as Issuer\ndef build(scope):\n    return Issuer(scope)",
        "construct",
        "Issuer(scope)",
    ),
    (
        "core/payload_store.py",
        "from elspeth.core.payload_ledger.attempts import claim_on as claim\ndef prepare(conn):\n    claim(conn)",
        "route",
        "claim(conn)",
    ),
    ("core/payload_store.py", "def drop(root, name):\n    (root / name).unlink()", "filesystem", "(root / name).unlink()"),
    (
        "core/payload_store.py",
        "from os import replace as install\ndef publish(source, target):\n    install(source, target)",
        "filesystem",
        "install(source, target)",
    ),
    (
        "web/app.py",
        "from elspeth.core.payload_store import FilesystemPayloadStore as Raw\ndef make(root):\n    return Raw(root)",
        "construct",
        "Raw(root)",
    ),
    (
        "web/readiness.py",
        "def check(directory):\n    (directory / '.another-probe').touch()",
        "filesystem",
        "(directory / '.another-probe').touch()",
    ),
    (
        "web/execution/service.py",
        "def defer(factory, submit):\n    submit(factory.payload_store.store)",
        "store value",
        "submit(factory.payload_store.store)",
    ),
    ("core/payload_store.py", "def create(path):\n    return path.open('xb')", "filesystem", "path.open('xb')"),
    ("core/payload_store.py", "def move(path, other):\n    path.rename(other)", "filesystem", "path.rename(other)"),
    ("core/payload_store.py", "def bind(path, other):\n    path.hardlink_to(other)", "filesystem", "path.hardlink_to(other)"),
    ("core/payload_store.py", "import shutil as files\ndef clear(path):\n    files.rmtree(path)", "filesystem", "files.rmtree(path)"),
    (
        "web/blobs/service.py",
        "def stage(payload_root):\n    return inline_custody_storage_path(payload_root, session_id='a', blob_id='b', filename='c')",
        "argument",
        "inline_custody_storage_path[0] = payload_root",
    ),
)


@pytest.mark.parametrize(("path", "source", "kind", "expression"), _PLANTS)
def test_payload_inventory_plant(path: str, source: str, kind: str, expression: str) -> None:
    """Compare both source checks on an added site, without executing the planted operation."""
    module = f"elspeth/{path}"
    text = (PACKAGE_ROOT / path).read_text(encoding="utf-8")
    original = ast.parse(text)
    planted = ast.parse(f"{text}\n{source}\n")
    assert delete_sites(planted, module) == _checked_delete_sites(original, module)
    additions = payload_sites(planted) - payload_sites(original)
    assert (kind, expression) in {(role, value) for _, role, value in additions}
    with pytest.raises(AssertionError, match="Payload inventory changed"):
        _checked_delete_sites(planted, module)


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        ("web/readiness.py", '".readiness-probe-"', '".another-probe-"'),
        ("core/payload_store.py", "os.unlink(path.name, dir_fd=dir_fd)", "os.unlink(path.name)"),
        ("core/payload_ledger/effects.py", "os.unlink(key, dir_fd=shard_fd)", "os.unlink(key, dir_fd=root_fd)"),
        ("core/payload_ledger/effects.py", "os.unlink(name, dir_fd=shard_fd)", "os.unlink(key, dir_fd=shard_fd)"),
        (
            "core/payload_ledger/effects.py",
            "self._confirm_active(self._scope, permit, for_dispatch=True)",
            "self._confirm_active(self._scope, permit, for_dispatch=False)",
        ),
        ("core/payload_ledger/files.py", "src_dir_fd=shard_fd, dst_dir_fd=shard_fd", "src_dir_fd=shard_fd, dst_dir_fd=root_fd"),
        ("web/app.py", "provision_share_root(db, parent)", "provision_share_root(db, other)"),
        ("web/app.py", "grants=share_grants,", "grants=other.share_grants,"),
        ("web/execution/service.py", "FilesystemPayloadStore.open_existing(binding)", "FilesystemPayloadStore.open_existing(other)"),
        ("web/shareable_reviews/service.py", "snapshot=snapshot.canonical_bytes,", "snapshot=other.canonical_bytes,"),
        ("plugins/transforms/llm/transform.py", "execute = self._execute_parallel if", "execute = self._execute_sequential if"),
        ("plugins/transforms/llm/transform.py", '"payload_store": payload_store,', '"other_store": payload_store,'),
        ("plugins/transforms/llm/transform.py", 'work["payload_store"],', 'other["payload_store"],'),
        (
            "core/payload_ledger/provisioning.py",
            "_publish_file(root_fd, _provisioning_temp_name(identity), LOCK_NAME, identity.lock_bytes())",
            "_publish_file(root_fd, _provisioning_temp_name(identity), IDENTITY_RECORD_NAME, identity.lock_bytes())",
        ),
        ("core/payload_ledger/provisioning.py", "flags = os.O_NOFOLLOW | os.O_NONBLOCK", "flags = os.O_NONBLOCK"),
        ("core/payload_ledger/provisioning.py", "linked_lock=record if has_lock else None", "linked_lock=None"),
        ("web/blobs/replacement.py", "os.unlink(path.name, dir_fd=directory_fd.session_fd)", "os.unlink(path.name, dir_fd=root_fd)"),
    ],
)
def test_payload_operand_change(path: str, before: str, after: str) -> None:
    """Require a change in operands to register even at constant site count, without resolving actual paths."""
    text = (PACKAGE_ROOT / path).read_text(encoding="utf-8")
    assert text.count(before) == 1
    original = ast.parse(text)
    changed = ast.parse(text.replace(before, after))
    module = f"elspeth/{path}"
    assert delete_sites(changed, module) == _checked_delete_sites(original, module)
    assert payload_sites(original).total() == payload_sites(changed).total()
    with pytest.raises(AssertionError, match="Payload inventory changed"):
        _checked_delete_sites(changed, module)


@pytest.mark.parametrize(
    ("path", "scope", "kind", "expression"),
    [
        ("core/payload_store.py", "FilesystemPayloadStore.delete", "filesystem", "os.unlink(path.name, dir_fd=dir_fd)"),
        ("core/payload_ledger/effects.py", "PayloadIssuer.dispatch", "filesystem", "os.unlink(key, dir_fd=shard_fd)"),
        ("core/payload_ledger/effects.py", "cleanup_temp", "filesystem", "os.unlink(name, dir_fd=shard_fd)"),
        ("web/readiness.py", "_probe_directory", "filesystem", "tempfile.mkstemp(prefix='.readiness-probe-', dir=directory)"),
        (
            "web/shareable_reviews/service.py",
            "ShareableReviewService.mark_ready_for_review",
            "grant value",
            "run_sync_in_worker(self.grants.create, grant_id=str(event_id), scope=scope, expires_at=expires_at, "
            "snapshot=snapshot.canonical_bytes, files=tuple((frozen.content for frozen in frozen_files)))",
        ),
        ("web/blobs/service.py", "_unlink_custody_file", "filesystem", "os.unlink(path.name, dir_fd=directory_fd)"),
        (
            "web/blobs/replacement.py",
            "BlobReplacementCoordinator._remove",
            "filesystem",
            "os.unlink(path.name, dir_fd=directory_fd.session_fd)",
        ),
        (
            "web/execution/outputs.py",
            "load_run_outputs_from_db",
            "route",
            "_classify_storage_kind(fs_paths, data_dir, payload_root=payload_root)",
        ),
    ],
)
def test_payload_inventory_control(path: str, scope: str, kind: str, expression: str) -> None:
    """Require a specific live expression to be seen and admitted, without asserting runtime authority."""
    tree = ast.parse((PACKAGE_ROOT / path).read_text(encoding="utf-8"))
    assert payload_sites(tree)[scope, kind, expression] == 1
    assert _checked_delete_sites(tree, f"elspeth/{path}") == delete_sites(tree, f"elspeth/{path}")


@pytest.mark.parametrize(
    ("module", "method"),
    [
        ("blob_csv_expand", "retrieve_bounded"),
        ("blob_json_expand", "retrieve_bounded"),
        ("blob_text_expand", "retrieve_bounded"),
        ("aws/textract_inline_analysis", "store"),
        ("blob_fetch", "store"),
        ("pdf_rasterize", "store"),
        ("web_scrape", "store"),
    ],
)
def test_payload_probe_control(module: str, method: str) -> None:
    """Check the in-memory store methods and their direct effects, without running the surrounding probes."""
    path = f"plugins/transforms/{module}.py"
    tree = ast.parse((PACKAGE_ROOT / path).read_text(encoding="utf-8"))
    sites = payload_sites(tree)
    owners = [scope for scope, kind, value in sites.elements() if kind == "fake" and value.startswith(f"def {method}(")]
    assert len(owners) == 1
    assert not [key for key in sites if key[0].startswith(f"{owners[0]}.") and key[1].startswith("filesystem")]
    assert _checked_delete_sites(tree, f"elspeth/{path}") == delete_sites(tree, f"elspeth/{path}")


# -- fact 3: the private body is reached only from purge_payloads, after the refusal --


def body_references(tree: ast.AST, module: str) -> Counter[tuple[str, str]]:
    """Every reference to the private body in ``tree`` (attribute, name, import alias or exact name string), by enclosing function."""
    references: Counter[tuple[str, str]] = Counter()

    def visit(node: ast.AST, qualname: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{qualname}{child.name}.")
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, f"{qualname}{child.name}.")
                continue
            enclosing = qualname.rstrip(".") or "<module>"
            if (
                (isinstance(child, ast.Attribute) and child.attr == BODY)
                or (isinstance(child, ast.Name) and child.id == BODY)
                or (isinstance(child, ast.Constant) and child.value == BODY)
                or (isinstance(child, ast.alias) and child.name.rsplit(".", 1)[-1] == BODY)
            ):
                references[(module, enclosing)] += 1
            visit(child, qualname)

    visit(tree, "")
    return references


def entry_is_refusal_then_body(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the body (after any docstring) is exactly the refusal, then ``return self._purge_payloads_body(...)``."""
    body = function.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    if len(body) != 2 or not _is_refusal_call(body[0]):
        return False
    call = body[1].value if isinstance(body[1], ast.Return) else None
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == BODY
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "self"
    )


def test_the_private_body_is_reached_only_from_purge_payloads_after_the_refusal() -> None:
    found: Counter[tuple[str, str]] = Counter()
    for parsed in iter_gate_sources(PACKAGE_ROOT):
        found += body_references(parsed.tree, str(parsed.path.relative_to(SRC_ROOT)))
    assert found == Counter({("elspeth/core/retention/purge.py", "PurgeManager.purge_payloads"): 1}), (
        f"the private purge body must be reached only from PurgeManager.purge_payloads; references found: {dict(found)}"
    )
    purge_module = SRC_ROOT / "elspeth/core/retention/purge.py"
    functions = _functions(ast.parse(purge_module.read_text(encoding="utf-8")))
    assert f"PurgeManager.{BODY}" in functions, "positive control: the private body exists"
    assert entry_is_refusal_then_body(functions["PurgeManager.purge_payloads"])


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("class M:\n    def sweep(self, refs):\n        return self._purge_payloads_body(refs)\n", ("m.py", "M.sweep")),
        ("def f(m, refs):\n    body = m._purge_payloads_body\n    return body(refs)\n", ("m.py", "f")),
        ("def f(m, refs):\n    return getattr(m, '_purge_payloads_body')(refs)\n", ("m.py", "f")),
        ("from elspeth.core.retention.purge import _purge_payloads_body\n", ("m.py", "<module>")),
    ],
)
def test_the_body_scan_sees_each_reference_form(source: str, expected: tuple[str, str]) -> None:
    assert body_references(ast.parse(source), "m.py")[expected] >= 1


@pytest.mark.parametrize(
    ("source", "admitted"),
    [
        (
            'def purge_payloads(self, refs):\n    """Doc."""\n    refuse_payload_purge()\n    return self._purge_payloads_body(refs)\n',
            True,
        ),
        (
            "def purge_payloads(self, refs):\n    result = self._purge_payloads_body(refs)\n    refuse_payload_purge()\n    return result\n",
            False,
        ),
        ("def purge_payloads(self, refs):\n    return self._purge_payloads_body(refs)\n", False),
        ("def purge_payloads(self, refs):\n    refuse_payload_purge()\n    log()\n    return self._purge_payloads_body(refs)\n", False),
        ("def purge_payloads(self, refs):\n    refuse_payload_purge()\n    return other._purge_payloads_body(refs)\n", False),
    ],
)
def test_the_entry_shape_check_admits_only_refusal_then_body(source: str, admitted: bool) -> None:
    function = next(iter(_functions(ast.parse(source)).values()))
    assert entry_is_refusal_then_body(function) is admitted


# -- fact 4: no production module outside retention reaches the purge manager --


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
