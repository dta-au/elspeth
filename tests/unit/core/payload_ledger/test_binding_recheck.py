"""SQLite payload binding recheck and ownership of its write marker."""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from tests.helpers.tree_gate import iter_gate_sources
from tests.unit.core.payload_ledger.provisioning_cases import BindingRecheckCases


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


class TestSQLitePayloadBindingRecheck(BindingRecheckCases):
    """Apply the binding recheck cases under SQLite."""


def _write_intent_setters(tree: ast.Module) -> list[ast.Call]:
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


def _ordered_write_marker(tree: ast.Module) -> ast.Call | None:
    """On a fresh connection, require the marker as the first action and begin as the next."""
    writers = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "begin_write"]
    if len(writers) != 1:
        return None
    writer = writers[0]
    body = writer.body[1:] if ast.get_docstring(writer) is not None else writer.body
    match body:
        case [
            ast.With(
                items=[*_, ast.withitem(context_expr=connect, optional_vars=ast.Name(id="conn"))],
                body=[ast.Expr(value=ast.Call() as setter), ast.With(items=[ast.withitem(context_expr=begin)]), *_],
            )
        ]:
            if (
                ast.compare(connect, ast.parse("engine.connect()", mode="eval").body)
                and ast.compare(setter, ast.parse("conn.execution_options(**{WRITE_INTENT_OPTION: True})", mode="eval").body)
                and ast.compare(begin, ast.parse("conn.begin()", mode="eval").body)
            ):
                return setter
    return None


def _valid_write_intent(tree: ast.Module, *, database: bool) -> bool:
    setters = _write_intent_setters(tree)
    if not database:
        return not setters
    marker = _ordered_write_marker(tree)
    return marker is not None and setters == [marker]


def test_begin_write_alone_sets_write_intent_before_begin() -> None:
    source = Path(__file__).resolve().parents[4] / "src" / "elspeth"
    database = source / "core/landscape/database.py"
    saw_database = False
    for unit in iter_gate_sources(source):
        saw_database |= unit.path == database
        assert _valid_write_intent(unit.tree, database=unit.path == database), unit.path
    assert saw_database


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
    tree = ast.parse(
        "def begin_write(engine):\n"
        "    with engine.connect() as conn:\n"
        "        conn.execution_options(**{WRITE_INTENT_OPTION: True})\n"
        "        with conn.begin():\n"
        "            yield conn\n"
    )
    assert _valid_write_intent(tree, database=True)
    extra = ast.parse(statement)
    assert not _valid_write_intent(extra, database=False)
    tree.body.extend(extra.body)
    assert not _valid_write_intent(tree, database=True)


@pytest.mark.parametrize(
    ("setter", "begin"),
    [
        pytest.param("conn.execution_options(**{WRITE_INTENT_OPTION: False})", "conn.begin()", id="false-marker"),
        pytest.param("conn.execution_options(**{WRITE_INTENT_OPTION: True})", "engine.begin()", id="other-transaction"),
    ],
)
def test_write_intent_scan_requires_exact_marker_and_transaction(setter: str, begin: str) -> None:
    tree = ast.parse(
        f"""\
def begin_write(engine):
    with engine.connect() as conn:
        {setter}
        with {begin}:
            yield conn
"""
    )
    assert len(_write_intent_setters(tree)) == 1
    assert not _valid_write_intent(tree, database=True)


def test_write_intent_scan_rejects_marker_after_begin() -> None:
    tree = ast.parse(
        "def begin_write(engine):\n"
        "    with engine.connect() as conn:\n"
        "        with conn.begin():\n"
        "            conn.execution_options(**{WRITE_INTENT_OPTION: True})\n"
        "            yield conn\n"
    )
    assert not _valid_write_intent(tree, database=True)
