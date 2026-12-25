"""Pin the managed purge path from CLI to ledger and inventory deletion sites across production.

The runtime tests exercise deployment state and data effects. This source gate checks
the authority, ordering and operands at each transition, including unused references.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import String

from elspeth.core.landscape.schema import metadata
from elspeth.core.payload_ledger.semantics import FieldRole, classify_landscape_fields
from tests.helpers.tree_gate import iter_gate_sources
from tests.unit.architecture.payload_purge_inventory import payload_sites
from tests.unit.architecture.payload_purge_sites import (
    EXPECTED_SITES,
    EXPORT_REFERENCES,
    OTHER_TEXT,
    PARENT_REFERENCES,
    RECOVERY_AND_MEMBER_DIGESTS,
)

SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
PACKAGE_ROOT = SRC_ROOT / "elspeth"
CLI = PACKAGE_ROOT / "cli.py"
MANAGER = PACKAGE_ROOT / "core/retention/purge.py"
LEFTOVER_MANAGER = PACKAGE_ROOT / "core/retention/leftovers.py"
RETENTION_PACKAGE = "elspeth.core.retention"

# Production deletes payloads through ledger effects. No direct store.delete is admitted.
EXPECTED_DELETE_SITES: Counter[tuple[str, str, str]] = Counter(
    {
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


# Keep the authority inventory separate from .delete. It also catches a bound
# method passed as a callback, imports under a different name and literal lookups.
type Reference = tuple[str, str, str]
_MANAGER_IMPORT = "from elspeth.core.retention.purge import PurgeManager"
_ENTRY_NAMES = frozenset({"PurgeManager", "purge_payloads", "preview_purge", "execute_purge_pass", "execute_purge_batch"})
_EXPECTED_REFERENCES = Counter(
    {
        ("core/retention/purge.py", "<module>", "define PurgeManager"): 1,
        ("core/retention/purge.py", "PurgeManager", "define purge_payloads"): 1,
        ("core/payload_ledger/executor.py", "<module>", "define execute_purge_pass"): 1,
        ("core/payload_ledger/executor.py", "<module>", "define execute_purge_batch"): 1,
        ("core/payload_ledger/discovery.py", "<module>", "define preview_purge"): 1,
        ("cli.py", "purge", _MANAGER_IMPORT): 1,
        ("cli.py", "purge", "PurgeManager"): 1,
        ("cli.py", "purge", "manager.purge_payloads"): 1,
        ("cli.py", "reconcile_payloads", "from elspeth.core.retention.leftovers import LeftoverManager"): 1,
        ("cli.py", "reconcile_payloads", "from elspeth.core.retention.report import leftover_removal_line"): 1,
        ("core/retention/leftovers.py", "<module>", "from elspeth.core.retention.purge import PurgeManager"): 1,
        ("core/retention/leftovers.py", "<module>", "from elspeth.core.retention.purge import _POLICY"): 1,
        ("core/retention/leftovers.py", "LeftoverManager", "PurgeManager"): 1,
        ("cli_purge.py", "<module>", "from elspeth.core.retention.report import leftover_summary"): 1,
        ("cli_purge.py", "<module>", "from elspeth.core.retention.report import purge_summary"): 1,
        ("core/retention/purge.py", "<module>", "from elspeth.core.payload_ledger.discovery import preview_purge"): 1,
        ("core/retention/purge.py", "<module>", "from elspeth.core.payload_ledger.executor import execute_purge_pass"): 1,
        ("core/retention/purge.py", "PurgeManager.preview", "preview_purge"): 1,
        ("core/retention/purge.py", "PurgeManager.purge_payloads", "execute_purge_pass"): 1,
    }
)


def _retention(name: str) -> bool:
    return name == RETENTION_PACKAGE or name.startswith(f"{RETENTION_PACKAGE}.")


def purge_references(tree: ast.AST, path: Path) -> Counter[Reference]:
    """Resolve relative imports against the containing package, including imports of retention itself."""
    module = path.relative_to(PACKAGE_ROOT).as_posix()
    package = path.relative_to(SRC_ROOT).parent.parts
    found: Counter[Reference] = Counter()

    def visit(node: ast.AST, scope: str) -> None:
        def record(value: str) -> None:
            found[module, scope or "<module>", value] += 1

        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in _ENTRY_NAMES:
                record(f"define {node.name}")
            scope = f"{scope}.{node.name}" if scope else node.name
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for bound in _ENTRY_NAMES.intersection(node.names):
                record(f"outer binding {bound}")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            base = ""
            if isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parent = package[: len(package) - node.level + 1]
                    base = ".".join((*parent, base)) if base else ".".join(parent)
            for alias in node.names:
                name = f"{base}.{alias.name}" if base else alias.name
                if _retention(name) or alias.name.rsplit(".", 1)[-1] in _ENTRY_NAMES or alias.asname in _ENTRY_NAMES:
                    record(f"from {base} import {ast.unparse(alias)}" if base else f"import {ast.unparse(alias)}")
        elif isinstance(node, ast.Name) and node.id in _ENTRY_NAMES:
            record(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in _ENTRY_NAMES:
            record(ast.unparse(node))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and (_retention(node.value) or node.value in _ENTRY_NAMES):
            record(repr(node.value))
        elif isinstance(node, ast.arg) and node.arg in _ENTRY_NAMES:
            record(f"parameter {node.arg}")
        elif isinstance(node, ast.ExceptHandler) and node.name in _ENTRY_NAMES:
            record(f"exception {node.name}")
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, "")
    return found


@pytest.mark.parametrize(
    "source",
    [
        "from ..retention.purge import PurgeManager as Manager",
        "from ..retention import purge",
        "from elspeth.core import retention",
        "import elspeth.core.retention.purge as retention",
        "importlib.import_module('elspeth.core.retention.purge')",
        "def f(m): return m.purge_payloads",
        "def f(m): return getattr(m, 'purge_payloads')",
        "def f(m): return getattr(m, 'execute_purge_pass')",
        "def f(): return executor.execute_purge_batch",
        "from ..payload_ledger.executor import execute_purge_pass as sweep",
        "def f(): return execute_purge_pass",
        "def f(PurgeManager): pass",
        "def f(): global execute_purge_pass",
        "class PurgeManager: pass",
        "def execute_purge_pass(): pass",
        "PurgeManager = substitute",
        "import shim as PurgeManager",
    ],
)
def test_new_purge_route_is_visible(source: str) -> None:
    path = PACKAGE_ROOT / "core/landscape/database.py"
    assert purge_references(ast.parse(source), path) - _EXPECTED_REFERENCES


def test_unrelated_retention_names_are_ignored() -> None:
    assert not purge_references(ast.parse("from elspeth.core import retention_policy\nx = 'elspeth.core.retention_extra'"), CLI)


def _function(owner: ast.Module | ast.ClassDef, name: str) -> ast.FunctionDef:
    matches = [node for node in owner.body if isinstance(node, ast.FunctionDef) and node.name == name]
    assert len(matches) == 1, name
    return matches[0]


def _body(function: ast.FunctionDef) -> list[ast.stmt]:
    return function.body[1:] if ast.get_docstring(function) is not None else function.body


def _single(statements: list[ast.stmt]) -> str:
    assert len(statements) == 1
    return ast.unparse(statements[0])


def _with(statement: ast.stmt, context: str) -> list[ast.stmt]:
    assert isinstance(statement, ast.With)
    assert [ast.unparse(item) for item in statement.items] == [context]
    return statement.body


def _guard(statement: ast.stmt, condition: str) -> None:
    assert isinstance(statement, ast.If)
    assert ast.unparse(statement.test) == condition
    assert not statement.orelse and len(statement.body) == 1 and isinstance(statement.body[0], ast.Raise)


def _check_manager(tree: ast.Module) -> None:
    """Both operations must use the verified binding and DB cutoff inside the launch lease."""
    managers = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PurgeManager"]
    assert len(managers) == 1
    manager = managers[0]
    constructor = _body(_function(manager, "__init__"))
    assert len(constructor) == 3
    _guard(constructor[0], "not isinstance(db, LandscapeDB) or not isinstance(payload_store, FilesystemPayloadStore)")
    assert [ast.unparse(statement) for statement in constructor[1:]] == ["self._db = db", "self._root = payload_store.base_path"]
    admission = _body(_function(manager, "_admit"))
    _guard(admission[0], "not isinstance(active, ActiveDeployment) or type(retention_days) is not int or retention_days < 1")
    assert ast.unparse(admission[1]) == "require_no_active_transaction(self._db.engine)"
    lease = admission[2:]
    assert [ast.unparse(statement) for statement in lease[:4]] == [
        "active.require_payload_root(self._root)",
        "active.require_open_database(self._db)",
        "binding = require_ready_payload_root(self._db, self._root)",
        "active.require_binding(binding)",
    ]
    assert len(lease) == 7
    clock = _with(lease[4], "self._db.read_only_connection() as conn")
    assert _single(clock) == "now = read_landscape_decision_time(conn)"
    calculation = lease[5]
    assert isinstance(calculation, ast.Try) and not calculation.orelse and not calculation.finalbody
    assert _single(calculation.body) == "cutoff = now - timedelta(days=retention_days)"
    assert ast.unparse(lease[6]) == "return (binding, cutoff)"

    preview_body = _body(_function(manager, "preview"))
    _guard(preview_body[0], "type(active) is not ActiveDeployment")
    assert [ast.unparse(stmt) for stmt in preview_body[1:]] == [
        "active.require_inspection()",
        "binding, cutoff = self._admit(active, retention_days)",
        "return preview_purge(self._db, binding, cutoff=cutoff, cursor=PurgeCursor(), limit=_POLICY.page_size)",
    ]

    purge = _body(_function(manager, "purge_payloads"))
    assert len(purge) == 3
    _guard(purge[0], "type(actor_id) is not str or not 1 <= len(actor_id) <= 128 or '\\x00' in actor_id")
    _guard(purge[1], "not isinstance(target, ActivationTarget)")
    launched = _with(purge[2], "target.launch() as active")
    assert [ast.unparse(stmt) for stmt in launched[:2]] == [
        "binding, cutoff = self._admit(active, retention_days)",
        "activation_id = active.activation_id",
    ]
    execution = launched[2:]
    assert len(execution) == 4
    assert ast.unparse(execution[0]) == "mount = effects.observe_mount(binding)"
    _guard(
        execution[1],
        "supervisor is not None and (type(supervisor) is not LocalSupervisor or "
        "not supervisor.matches(binding=binding, activation_id=activation_id, mount=mount))",
    )
    assert ast.unparse(execution[2]) == (
        "qualification = PurgeQualification(db=self._db, binding=binding, storage=effects.StorageProfile.LOCAL, "
        "mount=mount, activation_id=activation_id, supervisor=supervisor)"
    )
    assert ast.unparse(execution[3]) == (
        "return execute_purge_pass(self._db, binding, cutoff=cutoff, actor_id=actor_id, policy=_POLICY, "
        "qualification=qualification, max_batches=10, stop=stop)"
    )


def test_manager_admits_preview_and_qualified_execution() -> None:
    _check_manager(ast.parse(MANAGER.read_text(encoding="utf-8")))


def _check_leftovers(tree: ast.Module) -> None:
    """Reporting needs the inspection lease. Removal needs the launch lease and a qualification for this root."""
    managers = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    assert len(managers) == 1 and [ast.unparse(base) for base in managers[0].bases] == ["PurgeManager"]
    manager = managers[0]
    assert [node.name for node in manager.body if isinstance(node, ast.FunctionDef)] == ["report_leftovers", "remove_leftovers"]

    report = _body(_function(manager, "report_leftovers"))
    assert len(report) == 4
    _guard(report[0], "type(active) is not ActiveDeployment")
    assert [ast.unparse(statement) for statement in report[1:3]] == ["active.require_inspection()", "binding, _ = self._admit(active, 1)"]
    listed = _with(report[3], "LeftoverSweep(self._db, binding, min_age_seconds=min_age_seconds, policy=_POLICY, stop=stop) as sweep")
    assert _single(listed) == "return run_sweep(sweep, observe)"

    remove = _body(_function(manager, "remove_leftovers"))
    assert len(remove) == 2
    _guard(remove[0], "not isinstance(target, ActivationTarget)")
    launched = _with(remove[1], "target.launch() as active")
    assert len(launched) == 7
    assert ast.unparse(launched[0]) == "binding, _ = self._admit(active, 1)"
    # A full pass with no qualification changes nothing. The caller confirms its counts before any removal.
    counted = _with(launched[1], "LeftoverSweep(self._db, binding, min_age_seconds=min_age_seconds, policy=_POLICY, stop=stop) as survey")
    assert _single(counted) == "found = run_sweep(survey, _unobserved)"
    assert ast.unparse(launched[2]) == "if not found.complete:\n    return found"
    # Files later than every run on record stop the removal before the question, unless the caller states the database is current.
    assert ast.unparse(launched[3]) == "if found.later and (not database_is_current):\n    found.refused = True\n    return found"
    assert ast.unparse(launched[4]) == "confirm(found)"
    assert ast.unparse(launched[5]) == (
        "qualification = PurgeQualification(db=self._db, binding=binding, storage=effects.StorageProfile.LOCAL, "
        "mount=effects.observe_mount(binding), activation_id=active.activation_id)"
    )
    removed = _with(
        launched[6],
        "LeftoverSweep(self._db, binding, min_age_seconds=min_age_seconds, policy=_POLICY, actor_id=actor_id, "
        "qualification=qualification, database_is_current=database_is_current, stop=stop) as sweep",
    )
    assert _single(removed) == "return run_sweep(sweep, observe)"


def test_leftover_manager_uses_the_purge_admission() -> None:
    _check_leftovers(ast.parse(LEFTOVER_MANAGER.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("class LeftoverManager(PurgeManager):", "class LeftoverManager:"),
        ("        active.require_inspection()\n", "        pass\n"),
        ("        binding, _ = self._admit(active, 1)\n        with", "        binding = other\n        with"),
        ("            binding, _ = self._admit(active, 1)\n", "            binding = other\n"),
        ("with target.launch() as active:", "with other.launch() as active:"),
        ("mount=effects.observe_mount(binding),", "mount=None,"),
        ("storage=effects.StorageProfile.LOCAL,", "storage=other,"),
        ("activation_id=active.activation_id,", "activation_id=other,"),
        ("                qualification=qualification,\n", ""),
        ("            confirm(found)\n", ""),
        ("            if not found.complete:\n                return found\n", ""),
        ("            if found.later and not database_is_current:\n", "            if found.later and not other:\n"),
        ("                found.refused = True\n                return found\n", "                found.refused = True\n"),
        ("                database_is_current=database_is_current,\n", ""),
        ("policy=_POLICY, stop=stop) as survey:", "policy=_POLICY, stop=stop, qualification=other) as survey:"),
        ("    def remove_leftovers(", "    def _admit(self, active, days):\n        return other\n\n    def remove_leftovers("),
    ],
)
def test_leftover_manager_rejects_changed_admission(before: str, after: str) -> None:
    source = LEFTOVER_MANAGER.read_text(encoding="utf-8")
    assert source.count(before) == 1, before
    _check_leftovers(ast.parse(source))
    with pytest.raises(AssertionError):
        _check_leftovers(ast.parse(source.replace(before, after)))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("self._db = db", "self._db = other"),
        ("retention_days < 1", "retention_days < 0"),
        ("target.launch()", "other.launch()"),
        ("active.require_payload_root(self._root)", "pass"),
        ("active.require_open_database(self._db)", "active.require_open_database(other)"),
        ("active.require_binding(binding)", "pass"),
        ("now = read_landscape_decision_time(conn)", "now = datetime.now()"),
        ("return binding, cutoff", "return other, cutoff"),
        ("active.require_inspection()", "pass"),
        ("activation_id = active.activation_id", "activation_id = other.activation_id"),
        ("effects.observe_mount(binding)", "effects.observe_mount(other)"),
        ("not supervisor.matches", "supervisor.matches"),
        ("storage=effects.StorageProfile.LOCAL", "storage=other"),
        ("qualification=qualification", "qualification=None"),
    ],
)
def test_manager_rejects_changed_admission_or_dispatch(before: str, after: str) -> None:
    source = MANAGER.read_text(encoding="utf-8")
    assert source.count(before) == 1
    _check_manager(ast.parse(source))
    with pytest.raises(AssertionError):
        _check_manager(ast.parse(source.replace(before, after)))


def _check_cli_options(entry: ast.FunctionDef) -> None:
    """Only the settings file selects the stores. Execution must be an explicit choice."""
    assert [ast.unparse(item) for item in entry.decorator_list] == ["app.command(cls=ElspethCommand)"]
    args = entry.args
    assert not args.posonlyargs and not args.kwonlyargs and not args.vararg and not args.kwarg
    assert [param.arg for param in args.args] == ["ctx", "settings", "retention_days", "dry_run", "yes"]
    expected = {"--settings": "...", "--retention-days": "None", "--dry-run": "False", "--yes": "False"}
    assert len(args.defaults) == len(expected)
    for param, default in zip(args.args[1:], args.defaults, strict=True):
        flag = "--" + param.arg.replace("_", "-")
        assert isinstance(default, ast.Call) and ast.unparse(default.func) == "typer.Option"
        assert len(default.args) == 2 and ast.unparse(default.args[0]) == expected[flag]
        assert isinstance(default.args[1], ast.Constant) and default.args[1].value == flag
        if flag == "--retention-days":
            assert "min=1" in [ast.unparse(keyword) for keyword in default.keywords]


def _check_cli(entry: ast.FunctionDef) -> None:
    """Pin the launch lease through database teardown, including preview and error exits."""
    _check_cli_options(entry)
    body = _body(entry)
    assert {ast.unparse(item) for item in body[:-4]} == {
        "import sqlite3",
        "from sqlalchemy.exc import SQLAlchemyError",
        "from elspeth.cli_helpers import resolve_audit_passphrase",
        "from elspeth.cli_purge import report_preview, report_purge, stop_after_disposition",
        "from elspeth.contracts.payload_store import IntegrityError as PayloadFolderError",
        "from elspeth.core.landscape import LandscapeDB",
        "from elspeth.core.payload_store import FilesystemPayloadStore",
        _MANAGER_IMPORT,
        "from elspeth.managed import activation_target",
    }
    assert ast.unparse(body[-4]) == "options = ctx.find_root().obj"
    _guard(body[-3], "type(options) is not _LaunchOptions or not options.managed")
    _guard(body[-2], "yes and dry_run")
    attempt = body[-1]
    assert isinstance(attempt, ast.Try) and not attempt.finalbody and not attempt.orelse
    assert attempt.handlers and all(isinstance(handler.body[-1], ast.Raise) for handler in attempt.handlers)
    assert len(attempt.body) == 2 and ast.unparse(attempt.body[0]) == "target = activation_target()"
    lease = _with(attempt.body[1], "target.launch(inspect_only=dry_run) as active")
    assert len(lease) == 10
    assert ast.unparse(lease[0]) == "config = load_settings(settings)"
    assert ast.unparse(lease[1]) == "store = config.payload_store"
    _guard(lease[2], "store.shared or store.backend != 'filesystem'")
    assert [ast.unparse(stmt) for stmt in lease[3:7]] == [
        "days = store.retention_days if retention_days is None else retention_days",
        "active.require_payload_root(store.base_path.expanduser())",
        "url = config.landscape.url",
        "active.require_landscape(url)",
    ]
    setup = lease[8]
    assert isinstance(setup, ast.Try) and not setup.orelse and not setup.finalbody
    assert len(setup.handlers) == 1 and isinstance(setup.handlers[0].body[-1], ast.Raise)
    assert len(setup.body) == 3
    assert [ast.unparse(stmt) for stmt in setup.body[:2]] == [
        "passphrase = resolve_audit_passphrase(config.landscape)",
        "active.verify_existing(landscape_url=url, passphrase=passphrase)",
    ]
    web = setup.body[2]
    assert isinstance(web, ast.If) and ast.unparse(web.test) == "active.has_web_stores" and not web.orelse
    assert [ast.unparse(stmt) for stmt in web.body] == [
        "from elspeth.web.managed_launch import admit_managed_web",
        "admit_managed_web(active)",
    ]
    prompt = lease[7]
    assert isinstance(prompt, ast.If) and ast.unparse(prompt.test) == "not (dry_run or yes)" and not prompt.orelse
    assert len(prompt.body) == 1 and isinstance(prompt.body[0], ast.Expr)
    confirm = prompt.body[0].value
    assert isinstance(confirm, ast.Call) and ast.unparse(confirm.func) == "typer.confirm"
    assert [ast.unparse(keyword) for keyword in confirm.keywords] == ["default=False", "abort=True"]

    database = _with(
        lease[9],
        "LandscapeDB.from_url(url, passphrase=passphrase, create_tables=False, read_only=True) if dry_run "
        "else _open_writable_landscape(config, db_url=url, passphrase=passphrase, create_tables=False) as db",
    )
    assert len(database) == 4
    assert ast.unparse(database[0]) == "binding = ready_binding(db, store)"
    assert ast.unparse(database[1]) == "manager = PurgeManager(db, FilesystemPayloadStore.open_existing(binding))"
    preview = database[2]
    assert isinstance(preview, ast.If) and ast.unparse(preview.test) == "dry_run" and not preview.orelse
    assert [ast.unparse(stmt) for stmt in preview.body] == [
        "report_preview(manager.preview(active=active, retention_days=days))",
        "return",
    ]
    execute = _with(database[3], "stop_after_disposition() as stop")
    assert len(execute) == 3
    assert ast.unparse(execute[0]) == (
        "result = manager.purge_payloads(target=target, retention_days=days, actor_id='purge-' + generate_id(), stop=stop)"
    )
    assert ast.unparse(execute[1]) == "report_purge(binding.root_id, result)"
    _guard(execute[2], "result.exit_code")
    assert isinstance(execute[2], ast.If) and _single(execute[2].body) == "raise typer.Exit(result.exit_code)"


def _check_landscape_writer(writer: ast.FunctionDef) -> None:
    """The writer must open the verified target with the selected backup and recovery policy."""
    body = _body(writer)
    assert len(body) == 3 and ast.unparse(body[0]) == "from elspeth.core.landscape import LandscapeDB"
    warning = body[1]
    assert isinstance(warning, ast.If) and not warning.orelse
    assert ast.unparse(warning.test) == "passphrase is not None and config.landscape.dump_to_jsonl"
    assert [ast.unparse(stmt) for stmt in warning.body] == [
        "import structlog",
        "structlog.get_logger().warning('JSONL journal is not encrypted', "
        "hint='The JSONL change journal is written in plaintext even when the audit database is encrypted with SQLCipher.')",
    ]
    assert ast.unparse(body[2]) == (
        "return LandscapeDB.from_url(db_url, passphrase=passphrase, create_tables=create_tables, "
        "dump_to_jsonl=config.landscape.dump_to_jsonl, dump_to_jsonl_path=config.landscape.dump_to_jsonl_path, "
        "dump_to_jsonl_fail_on_error=config.landscape.dump_to_jsonl_fail_on_error, "
        "dump_to_jsonl_include_payloads=config.landscape.dump_to_jsonl_include_payloads, "
        "dump_to_jsonl_payload_base_path=str(config.payload_store.base_path) if config.landscape.dump_to_jsonl_payload_base_path is None "
        "else config.landscape.dump_to_jsonl_payload_base_path)"
    )


def test_cli_reaches_the_enrolled_manager() -> None:
    tree = ast.parse(CLI.read_text(encoding="utf-8"))
    _check_cli(_function(tree, "purge"))
    _check_landscape_writer(_function(tree, "_open_writable_landscape"))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("LandscapeDB.from_url(db_url,", "LandscapeDB.from_url(other.url,"),
        ("create_tables=create_tables", "create_tables=True"),
        ("dump_to_jsonl=config.landscape.dump_to_jsonl", "dump_to_jsonl=False"),
        ("config.landscape.dump_to_jsonl_path", "None"),
        ("config.landscape.dump_to_jsonl_fail_on_error", "False"),
    ],
)
def test_cli_rejects_changed_writer(before: str, after: str) -> None:
    writer = _function(ast.parse(CLI.read_text(encoding="utf-8")), "_open_writable_landscape")
    _check_landscape_writer(writer)
    source = ast.unparse(writer)
    assert source.count(before) == 1
    changed = _function(ast.parse(source.replace(before, after)), "_open_writable_landscape")
    with pytest.raises(AssertionError):
        _check_landscape_writer(changed)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("..., '--settings'", "None, '--settings'"),
        ("'--retention-days', min=1", "'--retention-days', min=0"),
        ("False, '--yes'", "True, '--yes'"),
        ("'--settings'", "'--database'"),
        ("not options.managed", "options.managed"),
        ("yes and dry_run", "yes and not dry_run"),
        ("target.launch(inspect_only=dry_run)", "other.launch(inspect_only=dry_run)"),
        ("inspect_only=dry_run", "inspect_only=False"),
        ("active.require_landscape(url)", "pass"),
        ("manager.preview(active=active", "manager.preview(active=other"),
        ("store.shared or", "store.shared and"),
        ("active.require_payload_root(store.base_path.expanduser())", "pass"),
        ("active.verify_existing(landscape_url=url, passphrase=passphrase)", "pass"),
        ("admit_managed_web(active)", "pass"),
        ("not (dry_run or yes)", "not dry_run and yes"),
        ("abort=True", "abort=False"),
        ("create_tables=False, read_only=True", "create_tables=True, read_only=True"),
        ("read_only=True", "read_only=False"),
        ("if dry_run else _open_writable_landscape", "if not dry_run else _open_writable_landscape"),
        ("_open_writable_landscape(config,", "_open_writable_landscape(other,"),
        ("db_url=url,", "db_url=other.url,"),
        ("create_tables=False) as db", "create_tables=True) as db"),
        ("ready_binding(db, store)", "ready_binding(other, store)"),
        ("open_existing(binding)", "open_existing(other)"),
        ("return", "pass"),
        ("manager.purge_payloads(target=target", "manager.purge_payloads(target=other"),
        ("typer.Exit(result.exit_code)", "typer.Exit(0)"),
    ],
)
def test_cli_rejects_changed_controls(before: str, after: str) -> None:
    entry = _function(ast.parse(CLI.read_text(encoding="utf-8")), "purge")
    _check_cli(entry)
    source = ast.unparse(entry)
    assert source.count(before) == 1
    changed = _function(ast.parse(source.replace(before, after)), "purge")
    with pytest.raises(AssertionError):
        _check_cli(changed)


def test_cli_keeps_confirmation_and_preview_flags_distinct() -> None:
    entry = _function(ast.parse(CLI.read_text(encoding="utf-8")), "purge")
    _check_cli_options(entry)
    dry_run, yes = entry.args.defaults[-2:]
    assert isinstance(dry_run, ast.Call) and isinstance(yes, ast.Call)
    dry_run.args[1], yes.args[1] = yes.args[1], dry_run.args[1]
    with pytest.raises(AssertionError):
        _check_cli_options(entry)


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


def test_only_the_managed_command_reaches_the_purge_manager_and_only_the_manager_executes() -> None:
    references: Counter[Reference] = Counter()
    for parsed in iter_gate_sources(PACKAGE_ROOT):
        references.update(purge_references(parsed.tree, parsed.path))
    assert references == _EXPECTED_REFERENCES, (
        f"Review purge authority changes. Added {dict(references - _EXPECTED_REFERENCES)}, "
        f"removed {dict(_EXPECTED_REFERENCES - references)}"
    )


def test_ledger_effects_replace_all_direct_store_deletes() -> None:
    """Pin the static deletion and payload inventory, without claiming dynamic dispatch coverage."""
    found: Counter[tuple[str, str, str]] = Counter()
    scanned: set[str] = set()
    for parsed in iter_gate_sources(PACKAGE_ROOT):
        scanned.add(parsed.path.relative_to(PACKAGE_ROOT).as_posix())
        found += _checked_delete_sites(parsed.tree, parsed.path.relative_to(SRC_ROOT).as_posix())
    assert len(scanned) > 500, f"the gate scanned only {len(scanned)} modules; it is not measuring the tree"
    assert not EXPECTED_SITES.keys() - scanned, f"Missing payload inventory modules: {EXPECTED_SITES.keys() - scanned}"
    assert found == EXPECTED_DELETE_SITES, (
        "Review changes to .delete sites. Payload removal belongs to the ledger. "
        f"Added {dict(found - EXPECTED_DELETE_SITES)}, removed {dict(EXPECTED_DELETE_SITES - found)}"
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
        (
            "core/landscape/data_flow/tokens.py",
            "for_claim(store, member_token=member_token, work_item=work_item)\n                if work_item is not None",
            "for_claim(store, member_token=member_token, work_item=other)\n                if work_item is not None",
        ),
        ("core/payload_ledger/effects.py", "os.unlink(key, dir_fd=shard_fd)", "os.unlink(key, dir_fd=root_fd)"),
        ("core/payload_ledger/effects.py", "os.unlink(name, dir_fd=shard_fd)", "os.unlink(key, dir_fd=shard_fd)"),
        ("core/payload_ledger/effects.py", "os.unlink(expected.name, dir_fd=shard_fd)", "os.unlink(expected.name, dir_fd=root_fd)"),
        (
            "core/payload_ledger/effects.py",
            "self._confirm_active(self._scope, permit, for_dispatch=True)",
            "self._confirm_active(self._scope, permit, for_dispatch=False)",
        ),
        ("core/payload_ledger/files.py", "src_dir_fd=shard_fd, dst_dir_fd=shard_fd", "src_dir_fd=shard_fd, dst_dir_fd=root_fd"),
        ("web/app.py", "provision_share_root(db, parent)", "provision_share_root(db, other)"),
        ("web/app.py", "grants=share_grants,", "grants=other.share_grants,"),
        ("cli.py", "if run_requires_payload_binding(db, run_id) else None", "if run_requires_payload_binding(db, other_id) else None"),
        (
            "cli.py",
            "ready_binding(db, settings_config.payload_store) if run_requires_payload_binding",
            "ready_binding(db, other.payload_store) if run_requires_payload_binding",
        ),
        (
            "web/execution/service.py",
            "return require_ready_payload_root(db, self._settings.get_payload_store_path())",
            "return require_ready_payload_root(other, self._settings.get_payload_store_path())",
        ),
        (
            "web/execution/service.py",
            "return require_ready_payload_root(db, self._settings.get_payload_store_path())",
            "return require_ready_payload_root(db, other.get_payload_store_path())",
        ),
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
        (
            "core/landscape/data_flow/tokens.py",
            "RowTokenRepository.expand_token",
            "route",
            "for_claim(store, member_token=member_token, work_item=work_item)",
        ),
        ("core/payload_ledger/effects.py", "PayloadIssuer.dispatch", "filesystem", "os.unlink(key, dir_fd=shard_fd)"),
        ("core/payload_ledger/effects.py", "cleanup_temp", "filesystem", "os.unlink(name, dir_fd=shard_fd)"),
        ("core/payload_ledger/effects.py", "cleanup_orphan_temp", "filesystem", "os.unlink(expected.name, dir_fd=shard_fd)"),
        ("web/readiness.py", "_probe_directory", "filesystem", "tempfile.mkstemp(prefix='.readiness-probe-', dir=directory)"),
        ("cli.py", "abandon", "argument", "ready_binding[1] = settings_config.payload_store"),
        (
            "web/execution/service.py",
            "ExecutionServiceImpl.recovery_payload_binding",
            "route",
            "require_ready_payload_root(db, self._settings.get_payload_store_path())",
        ),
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
