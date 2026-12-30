"""SQLite payload binding recheck and ownership of its write marker."""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.landscape.journal_payloads import JOURNAL_CALLS, JournalBinding, PreparedJournalCall
from tests.helpers.tree_gate import iter_gate_sources
from tests.unit.core.payload_ledger.provisioning_cases import BindingRecheckCases


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


class TestSQLitePayloadBindingRecheck(BindingRecheckCases):
    """Apply the binding recheck cases under SQLite."""


def _write_intent_setters(tree: ast.AST) -> list[ast.Call]:
    """Recognize explicit option keywords and unpacked marker dictionaries."""
    names = {"WRITE_INTENT_OPTION"}
    names.update(
        node.asname for node in ast.walk(tree) if isinstance(node, ast.alias) and node.name == "WRITE_INTENT_OPTION" and node.asname
    )

    def may_set_marker(kw: ast.keyword) -> bool:
        if kw.arg not in (None, "execution_options"):
            return kw.arg == WRITE_INTENT_OPTION
        if not isinstance(kw.value, ast.Dict):
            return True  # An opaque **mapping needs review.
        for key in kw.value.keys:
            if key is None or (isinstance(key, ast.Name) and key.id in names):
                return True
            if isinstance(key, ast.Attribute) and key.attr == "WRITE_INTENT_OPTION":
                return True
            if isinstance(key, ast.Constant) and key.value == WRITE_INTENT_OPTION:
                return True
        return False

    return [
        call
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and (
            (isinstance(call.func, ast.Attribute) and call.func.attr in {"execution_options", "update_execution_options"})
            or any(kw.arg == "execution_options" for kw in call.keywords)
        )
        and any(map(may_set_marker, call.keywords))
    ]


_BEGIN_WRITE = """\
def begin_write(engine, *, sqlite_busy_timeout_ms=None):
    started = monotonic()
    told = False
    held = HeldLockWait(engine, "the SQLite write lock of the Landscape database")
    request_ms: Callable[[], int] | None = None
    if held.asks_once and engine.dialect.name == "sqlite":
        request_ms = _held_lock_request_ms
        if sqlite_busy_timeout_ms is not None:
            sqlite_busy_timeout_ms = partial(_shorter_request_ms, sqlite_busy_timeout_ms)
    while True:
        with held.asking(), _maybe_serialize_shared_connection(engine), engine.connect() as conn:
            conn.execution_options(**{WRITE_INTENT_OPTION: True})
            if sqlite_busy_timeout_ms is not None:
                with _begin_sqlite_write(conn, sqlite_busy_timeout_ms), held.writing():
                    yield conn
                return
            refusals = _sqlite_begin_refusals(conn)
            try:
                with nullcontext() if request_ms is None else sqlite_busy_timeout(conn, request_ms):
                    transaction = conn.begin()
            except refusals as exc:
                if _sqlite_write_lock_busy(exc) and monotonic() - started < WINDOW:
                    continue
                raise
            with transaction, held.writing():
                yield conn
            return
"""


def _only_asks_again_or_raises(refused: list[ast.stmt]) -> bool:
    """A refused begin may decide and log. It cannot yield, touch a connection or fall through to the yield."""
    nodes = [node for statement in refused for node in ast.walk(statement)]
    return (
        isinstance(refused[-1], ast.Raise)
        and all(isinstance(node, ast.If | ast.Assign | ast.Expr | ast.Continue | ast.Raise) for node in nodes if isinstance(node, ast.stmt))
        and not any(isinstance(node, ast.Yield | ast.YieldFrom) for node in nodes)
        and {node.id for node in nodes if isinstance(node, ast.Name)}.isdisjoint({"engine", "conn", "transaction", "WRITE_INTENT_OPTION"})
    )


def _ordered_write_marker(tree: ast.Module) -> ast.Call | None:
    """Require the exact begin_write body. Only the handler of a refused begin is free, within its own rule."""
    writers = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "begin_write"]
    if len(writers) != 1:
        return None
    writer = writers[0]
    body = writer.body[1:] if ast.get_docstring(writer) is not None else writer.body
    expected = ast.parse(_BEGIN_WRITE).body[0]
    assert isinstance(expected, ast.FunctionDef)
    handlers = [node for node in ast.walk(writer) if isinstance(node, ast.ExceptHandler)]
    [expected_handler] = [node for node in ast.walk(expected) if isinstance(node, ast.ExceptHandler)]
    if len(handlers) != 1 or not _only_asks_again_or_raises(handlers[0].body):
        return None
    expected_handler.body = handlers[0].body
    if not ast.compare(ast.Module(body, []), ast.Module(expected.body, [])):
        return None
    return _write_intent_setters(writer)[0]


_RESERVED_TRANSACTION = """\
@contextmanager
def _reserved_transaction(engine: Engine, reserved: Connection, *, writing: bool) -> Iterator[Connection]:
    _require_idle(engine, reserved)
    options = reserved.get_execution_options()
    previous = WRITE_INTENT_OPTION in options and options[WRITE_INTENT_OPTION] is True
    reserved.execution_options(**{WRITE_INTENT_OPTION: writing})
    try:
        with reserved.begin():
            yield reserved
    finally:
        if not reserved.closed and not reserved.invalidated:
            if _driver_busy(reserved):
                rollback_failed_commit(reserved)
            reserved.execution_options(**{WRITE_INTENT_OPTION: previous, _OPTION: _IDLE})
            _require_idle(engine, reserved)
"""


def _journal_binding_has_one_known_key(tree: ast.Module) -> bool:
    methods = [
        method
        for owner in tree.body
        if isinstance(owner, ast.ClassDef) and owner.name == "PreparedJournalCall"
        for method in owner.body
        if isinstance(method, ast.FunctionDef) and method.name == "bind"
    ]
    if len(methods) != 1:
        return False
    method = methods[0]
    body = method.body[1:] if ast.get_docstring(method) is not None else method.body
    match body:
        case [ast.Return(value=ast.Dict(keys=[ast.Name(id="JOURNAL_CALLS")]))]:
            return JOURNAL_CALLS == "elspeth_journal_calls" and JOURNAL_CALLS != WRITE_INTENT_OPTION
    return False


def _only_statement_journal_options(tree: ast.Module, setters: list[ast.Call]) -> bool:
    """Insert, reference update and settlement each bind only that statement's call."""
    binding = ast.parse("journal_call.bind(call_id) if journal_call is not None else {}", mode="eval").body
    owners = {
        "_insert_allocated_call": binding,
        "_update_call_refs_on": binding,
        "_settle_on": ast.parse("journal.bind(call.call_id) if journal is not None else {}", mode="eval").body,
    }
    seen: set[str] = set()
    for repo in tree.body:
        if not isinstance(repo, ast.ClassDef) or repo.name != "CallAuditRepository":
            continue
        for method in repo.body:
            if not isinstance(method, ast.FunctionDef) or method.name not in owners:
                continue
            for call in setters:
                if call not in ast.walk(method):
                    continue
                if (
                    not ast.compare(call.func, ast.parse("conn.execute", mode="eval").body)
                    or len(call.keywords) != 1
                    or call.keywords[0].arg != "execution_options"
                    or not ast.compare(call.keywords[0].value, owners[method.name])
                ):
                    return False
                seen.add(method.name)
    return seen == owners.keys() and len(setters) == len(owners)


def _valid_write_intent(tree: ast.Module, *, database: bool, durability: bool = False, journal_calls: bool = False) -> bool:
    setters = _write_intent_setters(tree)
    if journal_calls:
        return _only_statement_journal_options(tree, setters)
    if durability:
        # The dedicated reserved handle never checks out another connection.
        # Both the write and its fresh readback must leave this handle idle.
        owners = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_reserved_transaction"]
        return (
            len(owners) == 1
            and ast.compare(owners[0], ast.parse(_RESERVED_TRANSACTION).body[0])
            and setters == _write_intent_setters(owners[0])
        )
    if not database:
        return not setters
    marker = _ordered_write_marker(tree)
    return marker is not None and setters == [marker]


def test_begin_write_alone_sets_write_intent_before_begin() -> None:
    """Fresh connections go through begin_write. The reserved seat has an exact separate lifetime."""
    source = Path(__file__).resolve().parents[4] / "src" / "elspeth"
    database = source / "core/landscape/database.py"
    durability = source / "core/payload_ledger/durability.py"
    journal_calls = source / "core/landscape/execution/calls.py"
    journal_binding = source / "core/landscape/journal_payloads.py"
    required = {database, durability, journal_calls, journal_binding}
    for unit in iter_gate_sources(source):
        required.discard(unit.path)
        if unit.path == journal_binding:
            assert _journal_binding_has_one_known_key(unit.tree)
        assert _valid_write_intent(
            unit.tree, database=unit.path == database, durability=unit.path == durability, journal_calls=unit.path == journal_calls
        ), unit.path
    assert not required


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("_require_idle(engine, reserved)", "pass"),
        ("WRITE_INTENT_OPTION: writing", "WRITE_INTENT_OPTION: True"),
        ("reserved.begin()", "engine.begin()"),
        ("rollback_failed_commit(reserved)", "pass"),
        ("WRITE_INTENT_OPTION: previous", "WRITE_INTENT_OPTION: False"),
        ("yield reserved", "yield other"),
    ],
)
def test_reserved_write_intent_requires_the_exact_lifetime(before: str, after: str) -> None:
    original = ast.parse(_RESERVED_TRANSACTION)
    assert _valid_write_intent(original, database=False, durability=True)
    assert not _valid_write_intent(original, database=False)
    changed = ast.parse(_RESERVED_TRANSACTION.replace(before, after))
    assert not _valid_write_intent(changed, database=False, durability=True)
    extra = ast.parse(_RESERVED_TRANSACTION + "\nother.execution_options(**{WRITE_INTENT_OPTION: True})")
    assert not _valid_write_intent(extra, database=False, durability=True)


def test_only_exact_journal_options_are_statement_local(ledger_db: LandscapeDB) -> None:
    prepared = PreparedJournalCall(owner=object(), request=None, response=None)
    assert JOURNAL_CALLS != WRITE_INTENT_OPTION
    assert prepared.bind("call") == {JOURNAL_CALLS: (JournalBinding("call", prepared),)}
    with ledger_db.connection() as conn:
        assert conn.execute(select(1), execution_options=prepared.bind("call")).scalar_one() == 1
        assert WRITE_INTENT_OPTION not in conn.get_execution_options()
        assert JOURNAL_CALLS not in conn.get_execution_options()

    source = """\
class CallAuditRepository:
    def _insert_allocated_call(self):
        conn.execute(stmt, execution_options=journal_call.bind(call_id) if journal_call is not None else {})
    def _update_call_refs_on(self):
        conn.execute(stmt, execution_options=journal_call.bind(call_id) if journal_call is not None else {})
    def _settle_on(self):
        conn.execute(stmt, execution_options=journal.bind(call.call_id) if journal is not None else {})
"""
    assert _valid_write_intent(ast.parse(source), database=False, journal_calls=True)
    assert not _valid_write_intent(ast.parse(source), database=False)
    for changed in (
        source.replace("journal_call.bind(call_id)", "opaque", 1),
        source.replace("journal.bind(call.call_id)", "journal.bind(other.call_id)"),
        source.replace("journal.bind(call.call_id)", "{WRITE_INTENT_OPTION: True}"),
        source.replace("{}", "{WRITE_INTENT_OPTION: True}", 1),
        source.replace("conn.execute", "conn.execution_options", 1),
        source.replace("_insert_allocated_call", "_other"),
        source + "\nconn.execution_options(**options)",
    ):
        assert not _valid_write_intent(ast.parse(changed), database=False, journal_calls=True)


def test_journal_binding_cannot_supply_an_opaque_or_additional_option() -> None:
    source = "class PreparedJournalCall:\n    def bind(self, call_id):\n        return {JOURNAL_CALLS: (self,)}"
    assert _journal_binding_has_one_known_key(ast.parse(source))
    for changed in (
        source.replace("JOURNAL_CALLS", "WRITE_INTENT_OPTION"),
        source.replace("{JOURNAL_CALLS:", "{WRITE_INTENT_OPTION: True, JOURNAL_CALLS:"),
        source.replace("{JOURNAL_CALLS: (self,)}", "other_options"),
        source.replace("return", "if call_id: return"),
    ):
        assert not _journal_binding_has_one_known_key(ast.parse(changed))


@pytest.mark.parametrize(
    "statement",
    [
        "conn.execution_options(**{WRITE_INTENT_OPTION: True})",
        "conn.execution_options(elspeth_write_intent=True)",
        "engine.update_execution_options(**{'elspeth_write_intent': True})",
        "create_engine(url, execution_options={database.WRITE_INTENT_OPTION: True})",
        pytest.param(
            "from elspeth.core.landscape.database import WRITE_INTENT_OPTION as marker\nconn.execution_options(**{marker: True})",
            id="imported-alias",
        ),
        pytest.param("conn.execution_options(**options)", id="opaque-mapping"),
        pytest.param("conn.execution_options(**{**options})", id="nested-unpacking"),
    ],
)
def test_write_intent_scan_rejects_another_setter(statement: str) -> None:
    tree = ast.parse(_BEGIN_WRITE)
    assert _valid_write_intent(tree, database=True)
    extra = ast.parse(statement)
    assert not _valid_write_intent(extra, database=False)
    tree.body.extend(extra.body)
    assert not _valid_write_intent(tree, database=True)


_MARKER = "            conn.execution_options(**{WRITE_INTENT_OPTION: True})\n"
_CHECKOUT = "        with held.asking(), _maybe_serialize_shared_connection(engine), engine.connect() as conn:\n"
_OWN_BUDGET = "                with _begin_sqlite_write(conn, sqlite_busy_timeout_ms), held.writing():\n"
_PLAIN_BEGIN = "                transaction = conn.begin()\n"
_ASK_AGAIN = "                    continue\n"
_GIVE_UP = "                raise\n"
_ENTER = "            with transaction, held.writing():\n                yield conn\n"


@pytest.mark.parametrize(
    "edits",
    [
        pytest.param({"WRITE_INTENT_OPTION: True": "WRITE_INTENT_OPTION: False"}, id="false-marker"),
        pytest.param({"conn.begin()": "engine.begin()"}, id="other-transaction"),
        pytest.param({"_begin_sqlite_write(conn,": "_begin_sqlite_write(other,"}, id="other-timeout-connection"),
        pytest.param({_MARKER: "", _OWN_BUDGET: _OWN_BUDGET + "        " + _MARKER}, id="after-own-budget-begin"),
        pytest.param({_MARKER: "", _PLAIN_BEGIN: _PLAIN_BEGIN + "    " + _MARKER}, id="after-plain-begin"),
        pytest.param(
            {_MARKER: "", _ENTER: _ENTER.replace("                yield", "    " + _MARKER + "                yield")}, id="after-enter"
        ),
        pytest.param(
            {"    while True:\n" + _CHECKOUT + _MARKER: _CHECKOUT[4:] + _MARKER[4:] + "        while True:\n"}, id="only-before-loop"
        ),
        pytest.param({_MARKER: "            if not told:\n    " + _MARKER}, id="only-in-first-pass"),
        pytest.param({_MARKER: "", _OWN_BUDGET: "    " + _MARKER + _OWN_BUDGET}, id="dropped-on-plain-path"),
        pytest.param({_MARKER: "", _PLAIN_BEGIN: "    " + _MARKER + _PLAIN_BEGIN}, id="dropped-on-own-budget-path"),
        pytest.param({_MARKER: _MARKER * 2}, id="second-setter"),
        pytest.param({_ASK_AGAIN: "        " + _MARKER + _ASK_AGAIN}, id="second-setter-after-refusal"),
        pytest.param(
            {_ASK_AGAIN: "                    other.execution_options(**options)\n" + _ASK_AGAIN}, id="opaque-setter-after-refusal"
        ),
        pytest.param({_ASK_AGAIN: "                    conn.begin()\n" + _ASK_AGAIN}, id="begin-after-refusal"),
        pytest.param({_ASK_AGAIN: "                    with fresh() as other: pass\n" + _ASK_AGAIN}, id="checkout-after-refusal"),
        pytest.param({_ASK_AGAIN: "                    yield other\n"}, id="yield-after-refusal"),
        pytest.param({_GIVE_UP: ""}, id="refusal-falls-through"),
        pytest.param({_ENTER: "            yield conn\n"}, id="yield-without-plain-transaction"),
        pytest.param({_OWN_BUDGET: "                if True:\n"}, id="yield-without-own-budget-transaction"),
        pytest.param({_MARKER: _MARKER + "            yield conn\n"}, id="yield-before-begin"),
    ],
)
def test_write_intent_scan_requires_the_exact_loop(edits: dict[str, str]) -> None:
    source = _BEGIN_WRITE
    for before, after in edits.items():
        assert source.count(before) == 1
        source = source.replace(before, after)
    assert not _valid_write_intent(ast.parse(source), database=True)
