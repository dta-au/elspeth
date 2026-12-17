"""Census of the factories that can open writable SQLite connections."""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs

import pytest
from tests.helpers.tree_gate import iter_gate_sources

_SRC = Path(__file__).resolve().parents[3] / "src" / "elspeth"
Access = Literal["WRITABLE-FULL", "READ-ONLY", "NOT-SQLITE"]
SiteKey = tuple[str, str, str, int]

_FACTORIES = {
    "sqlite3.connect": "sqlite3.connect",
    "sqlcipher3.connect": "sqlcipher3.connect",
    "sqlalchemy.create_engine": "create_engine",
    "sqlalchemy.engine.create_engine": "create_engine",
    "sqlalchemy.engine.create.create_engine": "create_engine",
    "sqlalchemy.ext.asyncio.create_async_engine": "create_async_engine",
    "elspeth.web.sessions.engine.create_session_engine": "create_session_engine",
    "elspeth.web.coordination.upkeep_engine.create_lease_upkeep_engine": "create_lease_upkeep_engine",
    "elspeth.web.landscape_access.open_landscape_db": "open_landscape_db",
    "elspeth.web.auth.local._connect_owner_only_database": "_connect_owner_only_database",
    "elspeth.cli._composer_session_engine": "_composer_session_engine",
    "elspeth.web.app._create_lease_upkeep_engine": "_create_lease_upkeep_engine",
    "elspeth.web.azure_container_apps_acceptance._engine": "_engine",
    "elspeth.web.doctor._build_engine": "_build_engine",
    "elspeth.mcp.analyzer.LandscapeAnalyzer": "LandscapeAnalyzer",
    **{
        f"{owner}.LandscapeDB{suffix}": f"LandscapeDB{suffix}"
        for owner in ("elspeth.core.landscape.database", "elspeth.core.landscape", "elspeth.web.sessions.routes._helpers")
        for suffix in ("", ".from_url", ".in_memory", "._create_sqlcipher_engine", ".admit_existing_sqlite_store")
    },
}

_LOCAL_FACTORIES = {
    "core/landscape/database.py": {
        f"{receiver}.{method}": _FACTORIES[f"elspeth.core.landscape.database.LandscapeDB.{method}"]
        for receiver in ("self", "cls")
        for method in ("_create_sqlcipher_engine", "admit_existing_sqlite_store")
    },
    "web/auth/local.py": {"self._get_conn": "_get_conn", "self._connect": "_connect"},
}
_NATIVE = {"sqlite3.connect", "sqlcipher3.connect"}


@dataclass(frozen=True)
class Site:
    key: SiteKey
    line: int
    read_only: bool


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return ""


def _bindings(tree: ast.Module, module: str, package: str) -> dict[str, str]:
    bindings = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bindings[alias.asname] = alias.name
        elif isinstance(node, ast.ImportFrom):
            name = node.module or ""
            owner = resolve_name("." * node.level + name, package) if node.level else name
            for alias in node.names:
                bindings[alias.asname or alias.name] = f"{owner}.{alias.name}"
    # Constructor functions referenced from their defining module need no import.
    for qualified in _FACTORIES:
        if qualified.rpartition(".")[0] == module:
            name = qualified.rpartition(".")[2]
            bindings[name] = qualified
    return bindings


def _resolve(name: str, bindings: dict[str, str]) -> str:
    head, dot, tail = name.partition(".")
    return bindings.get(head, head) + dot + tail


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((arg.value for arg in call.keywords if arg.arg == name), None)


def _literal_uri(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_literal_uri(part) for part in node.values)
    return "{}"


def _is_read_only(call: ast.Call, factory: str) -> bool:
    flag = _keyword(call, "read_only")
    if isinstance(flag, ast.Constant) and flag.value is True:
        return True
    database = call.args[0] if call.args else _keyword(call, "database")
    if factory in _NATIVE and database is not None:
        uri = _keyword(call, "uri")
        path, _, query = _literal_uri(database).partition("?")
        return isinstance(uri, ast.Constant) and uri.value is True and path.startswith("file:") and parse_qs(query).get("mode") == ["ro"]
    return False


class _ConnectionSites(ast.NodeVisitor):
    def __init__(self, path: str, tree: ast.Module) -> None:
        self.path = path
        module = ("elspeth." + path.removesuffix(".py").replace("/", ".")).removesuffix(".__init__")
        package = module if Path(path).name == "__init__.py" else module.rpartition(".")[0]
        self.bindings = _bindings(tree, module, package)
        self.scope: list[str] = []
        self.calls: list[tuple[str, str, ast.Call]] = []

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = _visit_scope
    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope

    def visit_Assign(self, node: ast.Assign) -> None:
        # Track direct aliases and the injected/default external-state engine factory.
        value = node.value
        choices = value.values if isinstance(value, ast.BoolOp) else (value,)
        factories = {_resolve(_dotted(choice), self.bindings) for choice in choices} & _FACTORIES.keys()
        if len(factories) == 1:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.bindings[target.id] = next(iter(factories))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _dotted(node.func)
        factory = _FACTORIES.get(_resolve(name, self.bindings)) or _LOCAL_FACTORIES.get(self.path, {}).get(name)
        if _keyword(node, "creator") is not None:
            factory = f"{factory or name}(creator)"
        if factory is not None:
            self.calls.append((".".join(self.scope) or "<module>", factory, node))
        self.generic_visit(node)


def scan_connections(path: str, tree: ast.Module) -> list[Site]:
    visitor = _ConnectionSites(path, tree)
    visitor.visit(tree)
    ordinals: Counter[tuple[str, str]] = Counter()
    sites = []
    for scope, factory, call in sorted(visitor.calls, key=lambda item: (item[2].lineno, item[2].col_offset)):
        ordinals[scope, factory] += 1
        sites.append(Site((path, scope, factory, ordinals[scope, factory]), call.lineno, _is_read_only(call, factory)))
    return sites


_LANDSCAPE_FULL: tuple[Access, str] = ("WRITABLE-FULL", "LandscapeDB._configure_sqlite writable listener and invariant probe")
_LANDSCAPE_RO: tuple[Access, str] = ("READ-ONLY", "read_only=True selects mode=ro and query_only in LandscapeDB.from_url")
_LANDSCAPE_CIPHER_RO: tuple[Access, str] = ("READ-ONLY", "read_only=True selects mode=ro in _create_sqlcipher_engine")
_LANDSCAPE_ADMISSION_RO: tuple[Access, str] = ("READ-ONLY", "admit_existing_sqlite_store uses _sqlite_read_only_url or SQLCipher mode=ro")
_SESSION_FULL: tuple[Access, str] = ("WRITABLE-FULL", "create_session_engine writable listener and startup readback")
_SESSION_RO: tuple[Access, str] = ("READ-ONLY", "create_session_engine uses mode=ro and enforces query_only on read_only=True")
_LOCAL_AUTH_FULL: tuple[Access, str] = ("WRITABLE-FULL", "_connect_owner_only_database applies a direct PRAGMA on its writable arm")
_LOCAL_AUTH_RO: tuple[Access, str] = ("READ-ONLY", "_connect_owner_only_database uses mode=ro and uri=True on read_only=True")
_BARE_FULL: tuple[Access, str] = ("WRITABLE-FULL", "install_sqlite_full_sync installs a SQLite-only connect listener")
_DOCTOR_FULL: tuple[Access, str] = ("WRITABLE-FULL", "_build_engine uses the sessions listener or install_sqlite_full_sync")
_EXTERNAL_PG: tuple[Access, str] = ("NOT-SQLITE", "_create_app enforces the external PostgreSQL contract before constructing these engines")

# Each row pins an opening site and records its SQLite access mechanism.
_PINNED: dict[SiteKey, tuple[Access, str]] = {
    # cli.py
    ("cli.py", "_admit_cli_nonlive_run", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    ("cli.py", "_admit_raw_cli_nonlive_run", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    ("cli.py", "_refuse_cli_nonlive_resume", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    ("cli.py", "explain", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("cli.py", "_execute_pipeline_with_instances", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("cli.py", "_bootstrap_and_run_impl", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("cli.py", "_composer_session_engine", "create_session_engine", 1): _SESSION_FULL,
    ("cli.py", "_deferred_identity_retirer.retire", "_composer_session_engine", 1): _SESSION_FULL,
    ("cli.py", "composer_users_remove", "_composer_session_engine", 1): _SESSION_FULL,
    ("cli.py", "composer_users_bootstrap_admin", "_composer_session_engine", 1): _SESSION_FULL,
    ("cli.py", "_emit_interrupted_resume_guidance_from_url", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("cli.py", "resume", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("cli.py", "export_resume", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("cli.py", "abandon", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("cli.py", "join", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("cli.py", "join", "LandscapeDB.from_url", 2): _LANDSCAPE_FULL,
    ("cli.py", "health", "create_engine", 1): _BARE_FULL,
    # core/landscape/database.py
    ("core/landscape/database.py", "LandscapeDB._setup_engine", "LandscapeDB._create_sqlcipher_engine", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB._setup_engine", "create_engine", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB._create_sqlcipher_engine._creator", "sqlcipher3.connect", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB._create_sqlcipher_engine", "create_engine(creator)", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB.in_memory", "create_engine", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB._admit_sqlite_target", "LandscapeDB._create_sqlcipher_engine", 1): _LANDSCAPE_CIPHER_RO,
    (
        "core/landscape/database.py",
        "LandscapeDB._admit_sqlite_target",
        "LandscapeDB.admit_existing_sqlite_store",
        1,
    ): _LANDSCAPE_ADMISSION_RO,
    (
        "core/landscape/database.py",
        "LandscapeDB.admit_existing_sqlite_store",
        "LandscapeDB._create_sqlcipher_engine",
        1,
    ): _LANDSCAPE_CIPHER_RO,
    ("core/landscape/database.py", "LandscapeDB.admit_existing_sqlite_store", "create_engine", 1): _LANDSCAPE_ADMISSION_RO,
    ("core/landscape/database.py", "LandscapeDB.from_url", "LandscapeDB._create_sqlcipher_engine", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB.from_url", "create_engine", 1): _LANDSCAPE_FULL,
    # core/rate_limit/limiter.py
    ("core/rate_limit/limiter.py", "RateLimiter.__init__", "sqlite3.connect", 1): (
        "WRITABLE-FULL",
        "Direct PRAGMA on the bucket connection",
    ),
    # mcp/analyzer.py
    ("mcp/analyzer.py", "LandscapeAnalyzer.__init__", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # mcp/query_worker.py
    ("mcp/query_worker.py", "_run_query", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # mcp/server.py
    ("mcp/server.py", "_create_analyzer_or_startup_failure", "LandscapeAnalyzer", 1): (
        "READ-ONLY",
        "LandscapeAnalyzer.__init__ passes read_only=True to LandscapeDB.from_url",
    ),
    # plugins/sinks/database_sink.py
    ("plugins/sinks/database_sink.py", "DatabaseSink._ensure_engine_and_metadata_initialized", "create_engine", 1): _BARE_FULL,
    # web/_aws_ecs_acceptance/bedrock.py
    ("web/_aws_ecs_acceptance/bedrock.py", "run_bedrock_guardrails_live", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    # web/_aws_ecs_acceptance/capture.py
    ("web/_aws_ecs_acceptance/capture.py", "verify_local_auth", "sqlite3.connect", 1): (
        "READ-ONLY",
        "verify_local_auth builds a mode=ro URI and passes uri=True",
    ),
    ("web/_aws_ecs_acceptance/capture.py", "verify_payloads", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # web/_aws_ecs_acceptance/operator_telemetry.py
    ("web/_aws_ecs_acceptance/operator_telemetry.py", "_read_landscape_terminal_status", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    ("web/_aws_ecs_acceptance/operator_telemetry.py", "_read_landscape_started_at", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    ("web/_aws_ecs_acceptance/operator_telemetry.py", "_read_postgres_max_connections", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # web/app.py
    ("web/app.py", "_create_lease_upkeep_engine", "create_lease_upkeep_engine", 1): _SESSION_FULL,
    ("web/app.py", "_finalize_orphaned_landscape_runs", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("web/app.py", "_create_app", "create_session_engine", 1): _EXTERNAL_PG,
    ("web/app.py", "_create_app", "_create_lease_upkeep_engine", 1): _EXTERNAL_PG,
    ("web/app.py", "_create_app", "open_landscape_db", 1): _LANDSCAPE_FULL,
    ("web/app.py", "_create_app", "create_session_engine", 2): _SESSION_FULL,
    ("web/app.py", "_create_app", "_create_lease_upkeep_engine", 2): _SESSION_FULL,
    # web/auth/audit.py
    ("web/auth/audit.py", "AuthAuditRecorder.start", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    # web/auth/local.py
    ("web/auth/local.py", "_connect_owner_only_database", "sqlite3.connect", 1): _LOCAL_AUTH_RO,
    ("web/auth/local.py", "_connect_owner_only_database", "sqlite3.connect", 2): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "validate_existing_local_auth_store", "_connect_owner_only_database", 1): _LOCAL_AUTH_RO,
    ("web/auth/local.py", "LocalAuthProvider.__init__", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._get_conn", "_connect_owner_only_database", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._connect", "_get_conn", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._ensure_schema", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.create_user", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.register_open_user_with_audit", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.register_open_user_with_audit", "_connect", 2): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._compensate_open_registration", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.delete_user", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.delete_user.credential_exists", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.delete_user.delete_credential", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.list_users", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.read_user", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.set_password", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.create_email_verification_token", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._restore_retryable_verification_or_raise", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.register_email_verified_user", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.publish_pending_email_verifications", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.publish_pending_email_verifications", "_connect", 2): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.verify_email_and_issue_token", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider.verify_email_and_issue_token", "_connect", 2): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._login_sync", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._issue_token", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._credential_is_current", "_connect", 1): _LOCAL_AUTH_FULL,
    ("web/auth/local.py", "LocalAuthProvider._query_user", "_connect", 1): _LOCAL_AUTH_FULL,
    # web/auth/local_schema.py
    ("web/auth/local_schema.py", "admit_local_auth_schema", "sqlite3.connect", 1): (
        "WRITABLE-FULL",
        "Direct PRAGMA on the reference catalogue connection",
    ),
    # web/azure_container_apps_acceptance.py
    ("web/azure_container_apps_acceptance.py", "_engine", "create_engine", 1): _BARE_FULL,
    ("web/azure_container_apps_acceptance.py", "_partition", "_engine", 1): _BARE_FULL,
    ("web/azure_container_apps_acceptance.py", "_partition", "_engine", 2): _BARE_FULL,
    ("web/azure_container_apps_acceptance.py", "_observer", "_engine", 1): _BARE_FULL,
    ("web/azure_container_apps_acceptance.py", "_observer", "_engine", 2): _BARE_FULL,
    # web/azure_container_apps_observations.py
    ("web/azure_container_apps_observations.py", "main", "_engine", 1): _BARE_FULL,
    # web/composer/tutorial_service.py
    ("web/composer/tutorial_service.py", "_project_live_tutorial_output", "open_landscape_db", 1): _LANDSCAPE_FULL,
    # web/coordination/upkeep_engine.py
    ("web/coordination/upkeep_engine.py", "create_lease_upkeep_engine", "create_session_engine", 1): _SESSION_FULL,
    ("web/coordination/upkeep_engine.py", "create_lease_upkeep_engine", "create_session_engine", 2): (
        "NOT-SQLITE",
        "Its sole connect_timeout_seconds caller is the external PostgreSQL arm of _create_app",
    ),
    # web/doctor.py
    ("web/doctor.py", "_build_engine", "create_session_engine", 1): _SESSION_FULL,
    ("web/doctor.py", "_build_engine", "create_engine", 1): _BARE_FULL,
    ("web/doctor.py", "_inspect_database", "_build_engine", 1): _DOCTOR_FULL,
    ("web/doctor.py", "_initialize_database", "_build_engine", 1): _DOCTOR_FULL,
    # web/execution/accounting.py
    ("web/execution/accounting.py", "load_run_accounting_for_settings", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # web/execution/diagnostics.py
    ("web/execution/diagnostics.py", "load_run_diagnostics_for_settings", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # web/execution/discard_summary.py
    ("web/execution/discard_summary.py", "load_discard_summaries_for_settings", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # web/execution/outputs.py
    ("web/execution/outputs.py", "load_run_outputs_for_settings", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # web/execution/recovery.py
    ("web/execution/recovery.py", "interruption_entry_point", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("web/execution/recovery.py", "observe_run", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("web/execution/recovery.py", "RunRecoveryCoordinator._settle_recovery.abandon", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    ("web/execution/recovery.py", "RunRecoveryCoordinator._reconcile_resumable_terminal", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    # web/execution/service.py
    (
        "web/execution/service.py",
        "ExecutionServiceImpl._settle_admission_refusal.reconcile_landscape",
        "open_landscape_db",
        1,
    ): _LANDSCAPE_FULL,
    (
        "web/execution/service.py",
        "ExecutionServiceImpl._materialize_durable_cancellation.materialize",
        "open_landscape_db",
        1,
    ): _LANDSCAPE_FULL,
    ("web/execution/service.py", "ExecutionServiceImpl._run_pipeline", "open_landscape_db", 1): _LANDSCAPE_FULL,
    ("web/execution/service.py", "ExecutionServiceImpl._run_pipeline", "open_landscape_db", 2): _LANDSCAPE_FULL,
    # web/external_state_startup.py
    ("web/external_state_startup.py", "validate_only_schema_or_raise", "create_engine", 1): _EXTERNAL_PG,
    # web/landscape_access.py
    ("web/landscape_access.py", "open_landscape_db", "LandscapeDB.from_url", 1): _LANDSCAPE_FULL,
    # web/local_store_admission.py
    ("web/local_store_admission.py", "admit_local_stores", "create_session_engine", 1): _LANDSCAPE_RO,
    ("web/local_store_admission.py", "admit_local_stores", "LandscapeDB.admit_existing_sqlite_store", 1): _LANDSCAPE_ADMISSION_RO,
    # web/readiness.py
    ("web/readiness.py", "_owned_database_check", "create_session_engine", 1): _SESSION_FULL,
    ("web/readiness.py", "_owned_database_check", "create_engine", 1): _BARE_FULL,
    # web/sessions/engine.py
    ("web/sessions/engine.py", "create_session_engine", "create_session_engine", 1): _SESSION_RO,
    ("web/sessions/engine.py", "create_session_engine", "create_engine", 1): _SESSION_FULL,
    # web/sessions/routes/runs.py
    ("web/sessions/routes/runs.py", "register_run_routes.get_run_audit_story._load_story", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
    # web/sessions/routes/workflow/audit_view.py
    ("web/sessions/routes/workflow/audit_view.py", "_read_landscape_half", "LandscapeDB.from_url", 1): _LANDSCAPE_RO,
}


def _assert_census(sites: list[Site], pinned: dict[SiteKey, tuple[Access, str]]) -> None:
    actual = {site.key: site for site in sites}
    added = {key: actual[key].line for key in actual.keys() - pinned.keys()}
    removed = pinned.keys() - actual.keys()
    assert not added and not removed, f"Unclassified connection sites: {added}; missing sites: {sorted(removed)}"
    for site in sites:
        access, evidence = pinned[site.key]
        assert evidence
        if site.read_only:
            assert access == "READ-ONLY", (site.key, site.line, access)


def test_sqlite_connection_sites_are_classified() -> None:
    sites = [site for source in iter_gate_sources(_SRC) for site in scan_connections(source.path.relative_to(_SRC).as_posix(), source.tree)]
    _assert_census(sites, _PINNED)


def test_unlisted_writable_connection_fails_census() -> None:
    tree = ast.parse("import sqlite3\nsqlite3.connect('plain.db')")
    with pytest.raises(AssertionError, match=r"Unclassified connection sites.*sqlite3\.connect"):
        _assert_census(scan_connections("plant.py", tree), {})


def test_read_only_uri_is_classified() -> None:
    tree = ast.parse("from sqlite3 import connect as open_db\nopen_db('file:fixture.db?mode=ro', uri=True)")
    key = ("plant.py", "<module>", "sqlite3.connect", 1)
    sites = scan_connections("plant.py", tree)
    assert sites == [Site(key, 2, read_only=True)]
    _assert_census(sites, {key: ("READ-ONLY", "mode=ro and uri=True on line 2")})


def test_unrelated_connect_is_not_a_connection_site() -> None:
    tree = ast.parse("from signals import signal\nsignal.connect(callback)")
    assert scan_connections("plant.py", tree) == []
