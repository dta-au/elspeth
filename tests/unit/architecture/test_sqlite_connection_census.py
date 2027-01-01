"""Census of SQLite connection opens, engine construction and FULL listeners.

Recognises direct calls, import aliases, simple assignments (including annotated
aliases), the injected factory fallback, explicit creators and connect listeners.
Indirect calls through partial, getattr or re-exports are outside this syntactic
scan. Behavioural readbacks verify connection state.
"""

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
    "sqlite3.Connection": "sqlite3.Connection",
    "sqlite3.dbapi2.Connection": "sqlite3.Connection",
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
_LOCAL_AUTH_READ_ONLY = ("web/auth/local.py", "_connect_owner_only_database", "sqlite3.connect", 1)
_LANDSCAPE_ADMISSION = ("core/landscape/database.py", "LandscapeDB.sqlite_inspection_engine", "create_engine", 1)
_SINK_CHECK: SiteKey = ("plugins/sinks/database_sink.py", "DatabaseSink.check_fresh_target", "create_engine", 1)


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


def _single_assignment(
    owner: ast.FunctionDef | ast.AsyncFunctionDef, name: str, before: int, *, body: list[ast.stmt] | None = None
) -> ast.expr | None:
    """Find an assignment before use with no other writes in the owner."""
    writes = [
        node for node in ast.walk(owner) if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del))
    ]
    if len(writes) == 1:
        for statement in owner.body if body is None else body:
            if isinstance(statement, ast.Assign) and statement.targets == writes and statement.lineno < before:
                return statement.value
    return None


def _pinned_read_only_uri(node: ast.expr | None, *expressions: str, engine_url: bool = False) -> bool:
    if not isinstance(node, ast.JoinedStr):
        return False
    formatted = [part for part in node.values if isinstance(part, ast.FormattedValue)]
    if any(part.conversion != -1 or part.format_spec is not None for part in formatted):
        return False
    if tuple(ast.unparse(part.value) for part in formatted) != expressions:
        return False
    template = _literal_uri(node)
    if "#" in template or template.count("?") != 1:
        return False
    if engine_url:
        if not template.startswith("{}:///file:"):
            return False
        template = "sqlite" + template.removeprefix("{}")
    return _read_only_uri(template, engine_url=engine_url)


def _capture_local_auth_uri(database: ast.expr, owner: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Check verify_local_auth's single preceding URI assignment."""
    if not isinstance(database, ast.Name) or database.id != "uri":
        return False
    template = _single_assignment(owner, "uri", database.lineno)
    return _pinned_read_only_uri(template, "quote(str(auth_db.resolve()), safe='/')")


def _local_auth_read_only_uri(database: ast.expr, owner: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Pin the descriptor path and both the live and idle inspection options."""
    descriptor_scope = next(
        (
            statement
            for statement in owner.body
            if isinstance(statement, ast.Try) and any(database in ast.walk(child) for child in statement.body)
        ),
        None,
    )
    if descriptor_scope is None:
        return False
    path = _single_assignment(owner, "connection_path", database.lineno, body=descriptor_scope.body)
    if path is None or ast.unparse(path) != "str(descriptor_root / str(descriptor))":
        return False
    for branch in descriptor_scope.body:
        if not isinstance(branch, ast.If) or ast.unparse(branch.test) != "read_only":
            continue
        if not any(database in ast.walk(statement) for statement in branch.body):
            continue
        query = _single_assignment(owner, "query", database.lineno, body=branch.body)
        expected = ast.parse('"mode=ro&immutable=1" if static_sqlite_read(path) else "mode=ro"', mode="eval").body
        uri = ast.parse('f"file:{connection_path}?{query}"', mode="eval").body
        return query is not None and ast.compare(query, expected) and ast.compare(database, uri)
    return False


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
    if not sqlite_returns:
        return False
    first_return = min(node.lineno for node in sqlite_returns)
    parsed = _single_assignment(helper, "parsed", first_return)
    path = _single_assignment(helper, "uri_path", first_return)
    return (
        parsed is not None
        and ast.unparse(parsed) == "parse_database_url(url)"
        and path is not None
        and ast.unparse(path) == "quote(str(db_path), safe='/:')"
        and all(_pinned_read_only_uri(node.value, "parsed.drivername", "uri_path", engine_url=True) for node in sqlite_returns)
    )


def _sink_check_is_read_only(owner: ast.FunctionDef | ast.AsyncFunctionDef, helper: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """The check's only SQLite step installs the helper, and the helper opens each connection with one of two read-only modes.

    This names a changed step early. That nothing is written is proved by tests/integration/cli/test_database_append_targets.py.
    """
    guarded = [
        ast.unparse(statement)
        for node in ast.walk(owner)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "engine.dialect.name == 'sqlite'" and not node.orelse
        for statement in node.body
    ]
    assigned: dict[str, list[str]] = {}
    for node in ast.walk(helper):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                assigned.setdefault(ast.unparse(target), []).append(ast.unparse(node.value))
    return (
        guarded == ["event.listen(engine, 'do_connect', partial(self._read_only_sqlite, locked))"]
        and assigned.get("mode") == ["'mode=ro' if locked or Path(f'{path}-wal').exists() else 'mode=ro&immutable=1'"]
        and assigned.get("params") == ["[part for part in parameters if unquote(part.partition('=')[0]) not in ('mode', 'immutable')]"]
        and assigned.get("args[0]") == ["path.as_uri() + '?' + '&'.join([mode, *params])"]
        and assigned.get("options['uri']") == ["True"]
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
            return _capture_local_auth_uri(database, functions[key[1]])
        if key == _LOCAL_AUTH_READ_ONLY:
            return _local_auth_read_only_uri(database, functions[key[1]])
        return _read_only_uri(_literal_uri(database), engine_url=False)
    if factory in {"create_engine", "create_async_engine"}:
        database = call.args[0] if call.args else _keyword(call, "url")
        if database is None or any(arg.arg in {None, "connect_args"} for arg in call.keywords):
            return False
        if key == _SINK_CHECK:
            return _sink_check_is_read_only(functions[key[1]], functions["DatabaseSink._read_only_sqlite"])
        if key == _LANDSCAPE_ADMISSION:
            helper = functions.get("LandscapeDB._sqlite_read_only_url")
            return (
                helper is not None
                and isinstance(database, ast.Call)
                and _dotted(database.func) == "parse_database_url"
                and len(database.args) == 1
                and not database.keywords
                and _landscape_read_only_url(database.args[0], helper)
            )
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

    def _record_factory_aliases(self, targets: list[ast.expr], value: ast.expr) -> None:
        # Track direct aliases and the injected factory with a constructor fallback.
        choices = value.values if isinstance(value, ast.BoolOp) else (value,)
        factories = {_resolve(_dotted(choice), self.bindings) for choice in choices} & _FACTORIES.keys()
        if len(factories) == 1:
            for target in targets:
                if isinstance(target, ast.Name):
                    self.bindings[target.id] = next(iter(factories))

    def visit_Assign(self, node: ast.Assign) -> None:
        self._record_factory_aliases(node.targets, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._record_factory_aliases([node.target], node.value)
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
    ("core/landscape/database.py", "LandscapeDB._create_sqlcipher_engine._open", "sqlcipher3.connect", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB._create_sqlcipher_engine", "create_engine(creator)", 1): _LANDSCAPE_FULL,
    ("core/landscape/database.py", "LandscapeDB.in_memory", "create_engine", 1): _LANDSCAPE_FULL,
    _LANDSCAPE_ADMISSION: ("READ-ONLY", "LandscapeDB._sqlite_read_only_url quotes the path and sets mode=ro and uri=true"),
    ("core/landscape/database.py", "LandscapeDB.checked_existing_or_empty", "create_engine", 1): (
        "NOT-SQLITE",
        "Only the PostgreSQL branch creates an engine directly. SQLite uses sqlite_inspection_engine.",
    ),
    ("core/landscape/database.py", "LandscapeDB.from_url", "create_engine", 1): _LANDSCAPE_FULL,
    ("core/landscape/held_locks.py", "_ServerWatch.__init__", "create_engine", 1): (
        "NOT-SQLITE",
        "Only a run whose sessions have a name in the server is watched, and name_sessions names those of PostgreSQL only.",
    ),
    ("core/payload_ledger/activation.py", "_require_fresh_database", "create_engine", 1): (
        "NOT-SQLITE",
        "Only PostgreSQL locations reach create_engine. SQLite enrollment checks absence of the file and its sidecars.",
    ),
    ("core/rate_limit/limiter.py", "RateLimiter.__init__", "sqlite3.connect", 1): (
        "WRITABLE-FULL",
        "Direct PRAGMA on the bucket connection",
    ),
    ("core/sqlite.py", "install_sqlite_full_sync", "FULL connect listener", 1): _BARE_FULL,
    ("plugins/sinks/database_sink.py", "DatabaseSink._ensure_engine_and_metadata_initialized", "create_engine", 1): _BARE_FULL,
    _SINK_CHECK: ("READ-ONLY", "_read_only_sqlite sets mode=ro and uri=True on each connection of this engine"),
    _CAPTURE_LOCAL_AUTH: ("READ-ONLY", "verify_local_auth quotes the resolved path, sets mode=ro and passes uri=True"),
    _LOCAL_AUTH_READ_ONLY: ("READ-ONLY", "Descriptor-derived path with mode=ro and uri=True"),
    ("web/auth/local.py", "_connect_owner_only_database", "sqlite3.connect", 2): (
        "WRITABLE-FULL",
        "_connect_owner_only_database applies a direct PRAGMA on its writable arm",
    ),
    ("web/auth/local_schema.py", "admit_local_auth_schema", "sqlite3.connect", 1): (
        "WRITABLE-FULL",
        "Direct PRAGMA on the reference catalogue connection",
    ),
    ("web/_azure_container_apps_acceptance/controller.py", "create_postgres_engine", "create_engine", 1): (
        "NOT-SQLITE",
        "the acceptance controller refuses non-PostgreSQL URLs before create_engine",
    ),
    ("web/doctor.py", "_build_engine", "create_engine", 1): _BARE_FULL,
    ("web/execution/audit_waits.py", "AuditWaits.__init__", "create_engine", 1): (
        "NOT-SQLITE",
        "Only a PostgreSQL URL creates an engine. For SQLite the waits of this process are known without a connection.",
    ),
    ("web/external_state_startup.py", "validate_only_schema_or_raise", "create_engine", 1): (
        "NOT-SQLITE",
        "_create_app enforces the external PostgreSQL contract before constructing these engines",
    ),
    ("web/readiness.py", "_owned_database_check", "create_engine", 1): (
        "NOT-SQLITE",
        "SQLite Landscape uses sqlite_inspection_engine and Sessions uses create_session_engine",
    ),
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


@pytest.mark.parametrize("driver", ["sqlite", "sqlite+pysqlite"])
def test_activation_freshness_check_never_opens_sqlite(tmp_path: Path, driver: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.payload_ledger import activation

    def unexpected_engine(*args: object, **kwargs: object) -> None:
        pytest.fail("SQLite freshness checks must not construct an engine")

    monkeypatch.setattr(activation, "create_engine", unexpected_engine)
    path = tmp_path / "target.db"
    url = f"{driver}:///{path}"
    activation._require_fresh_database(url)
    assert not path.exists()
    path.touch()
    with pytest.raises(activation.ActivationError):
        activation._require_fresh_database(url)


@pytest.mark.parametrize(
    ("source", "factory"),
    [
        pytest.param("import sqlite3\nsqlite3.connect('plain.db')", "sqlite3.connect", id="sqlite"),
        pytest.param("from sqlite3 import dbapi2 as db\ndb.connect('plain.db')", "sqlite3.connect", id="sqlite-dbapi2"),
        pytest.param("import sqlite3\nsqlite3.Connection('plain.db')", "sqlite3.Connection", id="sqlite-connection"),
        pytest.param("import sqlite3\nsqlite3.dbapi2.Connection('plain.db')", "sqlite3.Connection", id="sqlite-dbapi2-connection"),
        pytest.param("from sqlalchemy.engine import create_engine as build\nbuild('sqlite://')", "create_engine", id="aliased-engine"),
        pytest.param(
            "from collections.abc import Callable\nfrom sqlalchemy import Engine, create_engine\n"
            "build: Callable[..., Engine] = create_engine\nbuild('sqlite://')",
            "create_engine",
            id="annotated-engine-alias",
        ),
        pytest.param("build('sqlite://', creator=open_db)", "build(creator)", id="creator"),
    ],
)
def test_unlisted_writable_connection_fails_census(source: str, factory: str) -> None:
    with pytest.raises(AssertionError, match="Unclassified connection sites") as excinfo:
        _assert_census(scan_connections("plant.py", ast.parse(source)), {})
    assert factory in str(excinfo.value)


@pytest.mark.parametrize(
    ("path", "owner"),
    [
        ("core/payload_ledger/durability.py", "_confirm"),
        ("core/payload_ledger/arbitration.py", "_transaction"),
        ("core/landscape/journal.py", "LandscapeJournal.prepare_call"),
    ],
)
def test_owner_and_confirmation_do_not_open_an_independent_sqlite_database(path: str, owner: str) -> None:
    tree = ast.parse((_SRC / path).read_text())
    body = tree.body
    for part in owner.split("."):
        [definition] = [node for node in body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == part]
        body = definition.body
    assert not scan_connections(path, tree)
    tree.body.append(ast.Import(names=[ast.alias(name="sqlite3")]))
    body.extend(ast.parse("sqlite3.connect('extra.db')").body)
    [extra] = scan_connections(path, tree)
    assert extra.key == (path, owner, "sqlite3.connect", 1)
    with pytest.raises(AssertionError, match="Unclassified connection sites"):
        _assert_census([extra], {})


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
    quoted_path = "quote(str(auth_db.resolve()), safe='/')"
    source = (
        "import sqlite3\nfrom urllib.parse import quote\n"
        "def verify_local_auth(auth_db):\n"
        f'    uri = f"file:{{{quoted_path}}}?mode=ro"\n'
        "    sqlite3.connect(uri, uri=True)"
    )
    path = _CAPTURE_LOCAL_AUTH[0]
    pins = {_CAPTURE_LOCAL_AUTH: _PINNED[_CAPTURE_LOCAL_AUTH]}
    _assert_census(scan_connections(path, ast.parse(source)), pins)
    variants = (
        source.replace("mode=ro", "mode=rw"),
        source.replace("    sqlite3.connect", '    uri = "file:other.db"\n    sqlite3.connect'),
        source.replace("uri=True", "uri=False"),
        source.replace(quoted_path, "auth_db.resolve()"),
        source.replace("?mode=ro", "#fragment?mode=ro"),
        source.replace("?mode=ro", "?mode=ro&tag=a?b"),
    )
    for writable in variants:
        with pytest.raises(AssertionError, match="pinned READ-ONLY, scanner proved read-only=False"):
            _assert_census(scan_connections(path, ast.parse(writable)), pins)


def test_local_auth_read_only_pin_requires_descriptor_path() -> None:
    descriptor_path = "str(descriptor_root / str(descriptor))"
    query = 'query = "mode=ro&immutable=1" if static_sqlite_read(path) else "mode=ro"'
    connect = 'return sqlite3.connect(f"file:{connection_path}?{query}", uri=True)'
    source = (
        "import sqlite3\n"
        "def _connect_owner_only_database(path, descriptor_root, descriptor, read_only):\n"
        "    try:\n"
        f"        connection_path = {descriptor_path}\n"
        "        if read_only:\n"
        f"            {query}\n"
        f"            {connect}\n"
        "    finally:\n"
        "        pass\n"
    )
    path = _LOCAL_AUTH_READ_ONLY[0]
    pins = {_LOCAL_AUTH_READ_ONLY: _PINNED[_LOCAL_AUTH_READ_ONLY]}
    _assert_census(scan_connections(path, ast.parse(source)), pins)
    earlier_try = source.replace("    try:", "    try:\n        pass\n    finally:\n        pass\n    try:")
    _assert_census(scan_connections(path, ast.parse(earlier_try)), pins)

    variants = (
        source.replace(descriptor_path, "str(path)"),
        source.replace("{connection_path}", "{path}"),
        source.replace("?{query}", "#fragment?{query}"),
        source.replace("?{query}", "?{query}&tag=a?b"),
        source.replace("mode=ro&immutable=1", "mode=rw&immutable=1"),
        source.replace('else "mode=ro"', 'else "mode=rw"'),
        source.replace("static_sqlite_read(path)", "other(path)"),
        source.replace(query, query + '\n            query = "mode=rw"'),
        source.replace("if read_only:", "if not read_only:"),
        source.replace("{query}", "{options}"),
        source.replace("    try:", "    connection_path = str(path)\n    try:"),
        source.replace(f"            {connect}\n", "") + f"    connection_path = str(path)\n    {connect}\n",
    )
    for variant in variants:
        with pytest.raises(AssertionError, match="pinned READ-ONLY, scanner proved read-only=False"):
            _assert_census(scan_connections(path, ast.parse(variant)), pins)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"mode=ro" if locked', '"mode=rw" if locked'),
        ('not in ("mode", "immutable")', 'not in ("immutable",)'),
        ('event.listen(engine, "do_connect", partial(self._read_only_sqlite, locked))', "pass"),
        ('options["uri"] = True', 'options["uri"] = False'),
        ("[mode, *params]", "[*params]"),
    ],
)
def test_sink_check_pin_requires_the_read_only_listener(old: str, new: str) -> None:
    path = "plugins/sinks/database_sink.py"
    source = (_SRC / path).read_text(encoding="utf-8")
    assert source.count(old) == 1

    def read_only(text: str) -> bool:
        return next(site.read_only for site in scan_connections(path, ast.parse(text)) if site.key == _SINK_CHECK)

    assert read_only(source)
    assert not read_only(source.replace(old, new))


def test_landscape_read_only_pin_requires_quoted_path_in_both_returns() -> None:
    quoted_path = "quote(str(db_path), safe='/:')"
    source = (
        "from sqlalchemy import create_engine\n"
        "from elspeth.contracts.database_url import parse_database_url\n"
        "from urllib.parse import quote\n"
        "class LandscapeDB:\n"
        "    def _sqlite_read_only_url(url, db_path, immutable):\n"
        "        parsed = parse_database_url(url)\n"
        '        if not parsed.drivername.startswith("sqlite"):\n'
        "            return url\n"
        f"        uri_path = {quoted_path}\n"
        "        if immutable:\n"
        '            return f"{parsed.drivername}:///file:{uri_path}?mode=ro&immutable=1&uri=true"\n'
        '        return f"{parsed.drivername}:///file:{uri_path}?mode=ro&uri=true"\n'
        "    def sqlite_inspection_engine(cls, url):\n"
        "        return create_engine(parse_database_url(cls._sqlite_read_only_url(url)))\n"
    )
    path = _LANDSCAPE_ADMISSION[0]
    pins = {_LANDSCAPE_ADMISSION: _PINNED[_LANDSCAPE_ADMISSION]}
    _assert_census(scan_connections(path, ast.parse(source)), pins)

    variants = (
        source.replace(quoted_path, "str(db_path)"),
        source.replace("parse_database_url(url)", "parse_database_url('sqlite:///alternate.db')"),
        source.replace("parse_database_url(cls._sqlite_read_only_url(url))", "cls._sqlite_read_only_url(url)"),
        source.replace("parse_database_url(cls.", "other_parser(cls."),
        source.replace("{uri_path}?mode=ro&immutable", "{db_path}?mode=ro&immutable"),
        source.replace("{uri_path}?mode=ro&uri=true", "{db_path}?mode=ro&uri=true"),
        source.replace("?mode=ro&immutable", "#fragment?mode=ro&immutable"),
        source.replace("?mode=ro&uri=true", "?mode=ro&uri=true&tag=a?b"),
    )
    for variant in variants:
        with pytest.raises(AssertionError, match="pinned READ-ONLY, scanner proved read-only=False"):
            _assert_census(scan_connections(path, ast.parse(variant)), pins)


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
