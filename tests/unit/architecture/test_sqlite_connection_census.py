"""Census of SQLite connection opens, engine construction and FULL listeners."""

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

_NATIVE = {
    "sqlite3.connect": "sqlite3.connect",
    "sqlite3.dbapi2.connect": "sqlite3.connect",
    "_sqlite3.connect": "sqlite3.connect",
    "sqlcipher3.connect": "sqlcipher3.connect",
    "sqlcipher3.dbapi2.connect": "sqlcipher3.connect",
}
_FACTORIES = {
    **_NATIVE,
    "sqlalchemy.create_engine": "create_engine",
    "sqlalchemy.engine.create_engine": "create_engine",
    "sqlalchemy.engine.create.create_engine": "create_engine",
    "sqlalchemy.engine_from_config": "engine_from_config",
    "sqlalchemy.engine.engine_from_config": "engine_from_config",
    "sqlalchemy.engine.create.engine_from_config": "engine_from_config",
    "sqlalchemy.ext.asyncio.create_async_engine": "create_async_engine",
    "sqlalchemy.ext.asyncio.engine.create_async_engine": "create_async_engine",
}
_LISTENER_APIS = {"sqlalchemy.event.listen", "sqlalchemy.event.listens_for"}
_CAPTURE_LOCAL_AUTH = ("web/_aws_ecs_acceptance/capture.py", "verify_local_auth", "sqlite3.connect", 1)
_LANDSCAPE_ADMISSION = ("core/landscape/database.py", "LandscapeDB.admit_existing_sqlite_store", "create_engine", 1)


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


def _bindings(tree: ast.Module, package: str) -> dict[str, str]:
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


def _read_only_uri(uri: str, *, engine_url: bool) -> bool:
    path, _, query = uri.partition("?")
    options = parse_qs(query, keep_blank_values=True)
    if "{}" in query or options.get("mode") != ["ro"]:
        return False
    if engine_url:
        scheme, _, path = path.partition(":///")
        if scheme.partition("+")[0] != "sqlite" or options.get("uri") != ["true"]:
            return False
    return path.startswith("file:")


def _capture_local_auth_uri(database: ast.expr, owner: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.expr:
    """Resolve verify_local_auth's URI only from its single preceding assignment."""
    if not isinstance(database, ast.Name) or database.id != "uri":
        return database
    writes = [
        node
        for node in ast.walk(owner)
        if isinstance(node, ast.Name) and node.id == database.id and isinstance(node.ctx, (ast.Store, ast.Del))
    ]
    if len(writes) == 1:
        for statement in owner.body:
            if isinstance(statement, ast.Assign) and statement.targets == writes and statement.lineno < database.lineno:
                return statement.value
    return database


def _landscape_read_only_url(database: ast.expr, helper: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Check the SQLite URL returns of Landscape's admission helper."""
    if not isinstance(database, ast.Call) or _dotted(database.func) != "cls._sqlite_read_only_url":
        return False
    non_sqlite_returns = {
        statement.body[0]
        for statement in helper.body
        if isinstance(statement, ast.If)
        and ast.unparse(statement.test) == "not parsed.drivername.startswith('sqlite')"
        and len(statement.body) == 1
        and isinstance(statement.body[0], ast.Return)
        and isinstance(statement.body[0].value, ast.Name)
        and statement.body[0].value.id == "url"
    }
    sqlite_returns = [node for node in ast.walk(helper) if isinstance(node, ast.Return) and node not in non_sqlite_returns]
    return bool(sqlite_returns) and all(
        isinstance(node.value, ast.JoinedStr)
        and isinstance(node.value.values[0], ast.FormattedValue)
        and _dotted(node.value.values[0].value) == "parsed.drivername"
        and _read_only_uri("sqlite" + _literal_uri(node.value).removeprefix("{}"), engine_url=True)
        for node in sqlite_returns
    )


def _is_read_only(call: ast.Call, key: SiteKey, functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef]) -> bool:
    factory = key[2]
    if factory.endswith("(creator)"):
        return False  # The creator determines how the connection is opened.
    if factory in _NATIVE.values():
        database = call.args[0] if call.args else _keyword(call, "database")
        uri = _keyword(call, "uri")
        if database is None or not isinstance(uri, ast.Constant) or uri.value is not True:
            return False
        if key == _CAPTURE_LOCAL_AUTH:
            database = _capture_local_auth_uri(database, functions[key[1]])
        return _read_only_uri(_literal_uri(database), engine_url=False)
    if factory in {"create_engine", "create_async_engine"}:
        database = call.args[0] if call.args else _keyword(call, "url")
        if database is None or any(arg.arg in {None, "connect_args"} for arg in call.keywords):
            return False
        if key == _LANDSCAPE_ADMISSION:
            helper = functions.get("LandscapeDB._sqlite_read_only_url")
            if helper is not None and _landscape_read_only_url(database, helper):
                return True
        return _read_only_uri(_literal_uri(database), engine_url=True)
    return False


def _sets_full_sync(callback: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "PRAGMA synchronous=FULL"
        for node in ast.walk(callback)
    )


class _ConnectionSites(ast.NodeVisitor):
    def __init__(self, path: str, tree: ast.Module) -> None:
        module = ("elspeth." + path.removesuffix(".py").replace("/", ".")).removesuffix(".__init__")
        package = module if Path(path).name == "__init__.py" else module.rpartition(".")[0]
        self.bindings = _bindings(tree, package)
        self.scope: list[str] = []
        self.calls: list[tuple[str, str, ast.Call]] = []
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.scope.append(node.name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.functions[".".join(self.scope)] = node
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = _visit_scope
    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope

    def visit_Assign(self, node: ast.Assign) -> None:
        # Track direct aliases and the injected factory with a constructor fallback.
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
        qualified = _resolve(name, self.bindings)
        factory = _FACTORIES.get(qualified)
        if _keyword(node, "creator") is not None:
            factory = f"{factory or name}(creator)"
        elif (
            qualified in _LISTENER_APIS
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "connect"
        ):
            factory = qualified
        if factory is not None:
            self.calls.append((".".join(self.scope) or "<module>", factory, node))
        self.generic_visit(node)

    def full_sync_listener_owner(self, scope: str, api: str, call: ast.Call) -> str | None:
        if api == "sqlalchemy.event.listens_for":
            callback = self.functions.get(scope)
            if callback is not None and call in callback.decorator_list and _sets_full_sync(callback):
                return scope.rpartition(".")[0] or "<module>"
        elif len(call.args) >= 3:
            name = _dotted(call.args[2])
            callback = self.functions.get(f"{scope}.{name}") or self.functions.get(name)
            if callback is not None and _sets_full_sync(callback):
                return scope
        return None


def scan_connections(path: str, tree: ast.Module) -> list[Site]:
    visitor = _ConnectionSites(path, tree)
    visitor.visit(tree)
    ordinals: Counter[tuple[str, str]] = Counter()
    sites = []
    for scope, factory, call in sorted(visitor.calls, key=lambda item: (item[2].lineno, item[2].col_offset)):
        if factory in _LISTENER_APIS:
            owner = visitor.full_sync_listener_owner(scope, factory, call)
            if owner is None:
                continue
            scope, factory = owner, "FULL connect listener"
        ordinals[scope, factory] += 1
        key = (path, scope, factory, ordinals[scope, factory])
        sites.append(Site(key, call.lineno, _is_read_only(call, key, visitor.functions)))
    return sites


_LANDSCAPE_FULL: tuple[Access, str] = ("WRITABLE-FULL", "LandscapeDB._configure_sqlite writable listener and invariant probe")
_SESSION_FULL: tuple[Access, str] = ("WRITABLE-FULL", "create_session_engine writable listener and startup readback")
_BARE_FULL: tuple[Access, str] = ("WRITABLE-FULL", "install_sqlite_full_sync installs a SQLite-only connect listener")

# Wrapper consumers inherit the owner's settings. Session store admission, for
# example, selects the sessions factory's mode=ro and query_only arm.
_PINNED: dict[SiteKey, tuple[Access, str]] = {
    ("cli.py", "health", "create_engine", 1): _BARE_FULL,
    ("core/landscape/database.py", "LandscapeDB._setup_engine", "create_engine", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB._configure_sqlite", "FULL connect listener", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB._create_sqlcipher_engine._creator", "sqlcipher3.connect", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB._create_sqlcipher_engine", "create_engine(creator)", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB.in_memory", "create_engine", 1): _LANDSCAPE_FULL,
    _LANDSCAPE_ADMISSION: ("READ-ONLY", "LandscapeDB._sqlite_read_only_url sets mode=ro and uri=true for SQLite"),
    ("core/landscape/database.py", "LandscapeDB.from_url", "create_engine", 1): _LANDSCAPE_FULL,
    ("core/rate_limit/limiter.py", "RateLimiter.__init__", "sqlite3.connect", 1): (
        "WRITABLE-FULL",
        "Direct PRAGMA on the bucket connection",
    ),
    ("core/sqlite.py", "install_sqlite_full_sync", "FULL connect listener", 1): _BARE_FULL,
    ("plugins/sinks/database_sink.py", "DatabaseSink._ensure_engine_and_metadata_initialized", "create_engine", 1): _BARE_FULL,
    _CAPTURE_LOCAL_AUTH: ("READ-ONLY", "verify_local_auth assigns a mode=ro URI and passes uri=True"),
    ("web/auth/local.py", "_connect_owner_only_database", "sqlite3.connect", 1): ("READ-ONLY", "Literal mode=ro and uri=True"),
    ("web/auth/local.py", "_connect_owner_only_database", "sqlite3.connect", 2): (
        "WRITABLE-FULL",
        "_connect_owner_only_database applies a direct PRAGMA on its writable arm",
    ),
    ("web/auth/local_schema.py", "admit_local_auth_schema", "sqlite3.connect", 1): (
        "WRITABLE-FULL",
        "Direct PRAGMA on the reference catalogue connection",
    ),
    ("web/azure_container_apps_acceptance.py", "_engine", "create_engine", 1): _BARE_FULL,
    ("web/doctor.py", "_build_engine", "create_engine", 1): _BARE_FULL,
    ("web/external_state_startup.py", "validate_only_schema_or_raise", "create_engine", 1): (
        "NOT-SQLITE",
        "_create_app enforces the external PostgreSQL contract before constructing these engines",
    ),
    ("web/readiness.py", "_owned_database_check", "create_engine", 1): _BARE_FULL,
    ("web/sessions/engine.py", "create_session_engine", "create_engine", 1): _SESSION_FULL,
    ("web/sessions/engine.py", "create_session_engine", "FULL connect listener", 1): _SESSION_FULL,
}


def _assert_census(sites: list[Site], pinned: dict[SiteKey, tuple[Access, str]]) -> None:
    actual = {site.key: site for site in sites}
    added = {key: actual[key].line for key in actual.keys() - pinned.keys()}
    removed = pinned.keys() - actual.keys()
    assert not added and not removed, f"Unclassified connection sites: {added}; missing sites: {sorted(removed)}"
    for site in sites:
        access, evidence = pinned[site.key]
        assert evidence
        assert site.read_only == (access == "READ-ONLY"), (
            f"Read-only classification mismatch at {site.key} line {site.line}: pinned {access}, scanner proved read-only={site.read_only}"
        )


def test_sqlite_connection_sites_are_classified() -> None:
    sites = [site for source in iter_gate_sources(_SRC) for site in scan_connections(source.path.relative_to(_SRC).as_posix(), source.tree)]
    _assert_census(sites, _PINNED)


@pytest.mark.parametrize(
    ("source", "factory"),
    [
        pytest.param("import sqlite3\nsqlite3.connect('plain.db')", "sqlite3.connect", id="sqlite"),
        pytest.param("from sqlite3 import dbapi2 as db\ndb.connect('plain.db')", "sqlite3.connect", id="sqlite-dbapi2"),
        pytest.param("from sqlalchemy.engine import create_engine as build\nbuild('sqlite://')", "create_engine", id="aliased-engine"),
        pytest.param("build('sqlite://', creator=open_db)", "build(creator)", id="creator"),
    ],
)
def test_unlisted_writable_connection_fails_census(source: str, factory: str) -> None:
    with pytest.raises(AssertionError, match="Unclassified connection sites") as excinfo:
        _assert_census(scan_connections("plant.py", ast.parse(source)), {})
    assert factory in str(excinfo.value)


def test_read_only_uri_is_classified() -> None:
    tree = ast.parse("from sqlite3 import connect as open_db\nopen_db('file:fixture.db?mode=ro', uri=True)")
    key = ("plant.py", "<module>", "sqlite3.connect", 1)
    sites = scan_connections("plant.py", tree)
    assert sites == [Site(key, 2, read_only=True)]
    _assert_census(sites, {key: ("READ-ONLY", "mode=ro and uri=True on line 2")})
    with pytest.raises(AssertionError, match="pinned WRITABLE-FULL, scanner proved read-only=True"):
        _assert_census(sites, {key: _BARE_FULL})


def test_writable_uri_fails_read_only_pin() -> None:
    key = ("plant.py", "<module>", "sqlite3.connect", 1)
    read_only = "import sqlite3\nsqlite3.connect('file:fixture.db?mode=ro', uri=True)"
    pins: dict[SiteKey, tuple[Access, str]] = {key: ("READ-ONLY", "mode=ro and uri=True")}
    _assert_census(scan_connections("plant.py", ast.parse(read_only)), pins)
    with pytest.raises(AssertionError, match="pinned READ-ONLY, scanner proved read-only=False"):
        _assert_census(scan_connections("plant.py", ast.parse(read_only.replace("mode=ro", "mode=rw"))), pins)


def test_capture_read_only_pin_requires_one_read_only_uri_assignment() -> None:
    source = 'import sqlite3\ndef verify_local_auth():\n    uri = f"file:{path}?mode=ro"\n    sqlite3.connect(uri, uri=True)'
    path = _CAPTURE_LOCAL_AUTH[0]
    pins = {_CAPTURE_LOCAL_AUTH: _PINNED[_CAPTURE_LOCAL_AUTH]}
    _assert_census(scan_connections(path, ast.parse(source)), pins)
    variants = (
        source.replace("mode=ro", "mode=rw"),
        source.replace("    sqlite3.connect", '    uri = "file:other.db"\n    sqlite3.connect'),
        source.replace("uri=True", "uri=False"),
    )
    for writable in variants:
        with pytest.raises(AssertionError, match="pinned READ-ONLY, scanner proved read-only=False"):
            _assert_census(scan_connections(path, ast.parse(writable)), pins)


def test_unrelated_connect_is_not_a_connection_site() -> None:
    tree = ast.parse("from signals import signal\nsignal.connect(callback)")
    assert scan_connections("plant.py", tree) == []


def test_wrapper_calls_are_not_connection_sites() -> None:
    tree = ast.parse(
        "from elspeth.core.landscape import LandscapeDB\n"
        "from elspeth.web.sessions.engine import create_session_engine\n"
        "LandscapeDB.from_url(url, read_only=True)\n"
        "create_session_engine(url)\n"
    )
    assert scan_connections("plant.py", tree) == []
