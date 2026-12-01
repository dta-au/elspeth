"""No code reads the database clock except the two clock authorities.

SQLite's ``CURRENT_TIMESTAMP`` truncates to the whole second. A value read
from it and then used as a time (an elapsed-time anchor, a lease comparison,
an audit stamp) can sit up to a second away from the work it describes; a
live run showed an audited call that appeared to start before its own node.
The fix is one authority per database: ``web/coordination/database_clock.py``
for the sessions database and ``core/landscape/database_clock.py`` for the
Landscape. Everything else asks them.

This gate fails on any ``CURRENT_TIMESTAMP`` spelling in ``src/elspeth``
outside those two modules, found by AST (never by regex over prose):

* a string constant containing ``CURRENT_TIMESTAMP`` (SQL text handed to
  ``exec_driver_sql``, ``text`` or ``literal_column``, f-string parts
  included), excluding docstrings;
* an attribute access ``<anything>.current_timestamp`` (``func`` and
  ``sa.func`` alike);
* an ``import`` of the name ``current_timestamp``;
* ``func.now`` / ``sa.func.now`` (SQLite renders it as ``CURRENT_TIMESTAMP``;
  only an attribute ``now`` on a name or attribute called ``func``, never
  ``datetime.now``);
* SQLite's other whole-second reads of the current time: a string constant
  holding ``datetime('now')`` / ``date('now')`` / ``time('now')`` /
  ``julianday('now')`` / ``unixepoch(`` / ``strftime(...'now')`` without a
  ``%f`` fraction, and the same as a ``func.<fn>("now")`` call.

The scanner is controlled in both directions below: every spelling it must
catch is caught, and prose or an unrelated identifier that merely shares the
name is not.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3]
_SOURCE_ROOT = _ROOT / "src" / "elspeth"

_AUTHORITY_MODULES = frozenset(
    {
        "web/coordination/database_clock.py",
        "core/landscape/database_clock.py",
    }
)


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """Ids of the string constants that are docstrings (prose, not SQL)."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


_WHOLE_SECOND_NOW_FUNCTIONS = frozenset({"datetime", "date", "time", "julianday", "unixepoch", "strftime"})
_NOW_CALL_TEXT = re.compile(r"\b(?:datetime|date|time|julianday|unixepoch)\s*\(\s*(?:'now'|\"now\")", re.IGNORECASE)
_STRFTIME_NOW_TEXT = re.compile(r"\bstrftime\s*\(", re.IGNORECASE)


def _is_func_now(node: ast.Attribute) -> bool:
    receiver = node.value
    return node.attr == "now" and (
        (isinstance(receiver, ast.Name) and receiver.id == "func") or (isinstance(receiver, ast.Attribute) and receiver.attr == "func")
    )


def _whole_second_now_text(text: str) -> bool:
    """SQL text that reads SQLite's current time at whole-second precision."""
    if "CURRENT_TIMESTAMP" in text.upper() or "UNIXEPOCH(" in text.upper().replace(" ", ""):
        return True
    if _NOW_CALL_TEXT.search(text):
        return True
    return bool(_STRFTIME_NOW_TEXT.search(text) and "'now'" in text.lower() and "%f" not in text)


def _is_whole_second_now_call(node: ast.Call) -> bool:
    function = node.func
    if not isinstance(function, ast.Attribute) or function.attr not in _WHOLE_SECOND_NOW_FUNCTIONS:
        return False
    strings = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
    if not any(value.lower() == "now" for value in strings):
        return False
    if function.attr == "strftime":
        return not any("%f" in value for value in strings)
    return True


def clock_reads(tree: ast.AST) -> list[tuple[int, str]]:
    """Every ``CURRENT_TIMESTAMP`` spelling in one parsed module, as ``(line, kind)``."""
    docstrings = _docstring_nodes(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            if _whole_second_now_text(node.value):
                found.append((node.lineno, "sql-text"))
        elif isinstance(node, ast.Attribute) and (node.attr.lower() == "current_timestamp" or _is_func_now(node)):
            found.append((node.lineno, "attribute"))
        elif isinstance(node, ast.Call) and _is_whole_second_now_call(node):
            found.append((node.lineno, "now-call"))
        elif isinstance(node, (ast.ImportFrom, ast.Import)):
            for alias in node.names:
                if alias.name.rsplit(".", 1)[-1].lower() == "current_timestamp":
                    found.append((node.lineno, "import"))
    return sorted(found)


def _tree_clock_reads() -> dict[str, list[tuple[int, str]]]:
    result: dict[str, list[tuple[int, str]]] = {}
    for parsed in iter_gate_sources(_SOURCE_ROOT):
        relative = parsed.path.relative_to(_SOURCE_ROOT).as_posix()
        reads = clock_reads(parsed.tree)
        if reads:
            result[relative] = reads
    return result


def test_only_the_clock_authorities_read_current_timestamp() -> None:
    offenders = {path: reads for path, reads in _tree_clock_reads().items() if path not in _AUTHORITY_MODULES}
    assert offenders == {}, (
        "SQLite CURRENT_TIMESTAMP is whole-second. Read the clock through "
        "elspeth.web.coordination.database_clock (sessions database) or "
        "elspeth.core.landscape.database_clock (Landscape)."
    )


def test_the_authority_modules_exist() -> None:
    """The exclusion list names real files, so it cannot silently exempt nothing."""
    for relative in _AUTHORITY_MODULES:
        assert (_SOURCE_ROOT / relative).is_file(), relative


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ('conn.exec_driver_sql("SELECT CURRENT_TIMESTAMP").scalar_one()', "sql-text"),
        ('conn.exec_driver_sql("select current_timestamp")', "sql-text"),
        ('text("UPDATE t SET at = CURRENT_TIMESTAMP")', "sql-text"),
        ('literal_column("CURRENT_TIMESTAMP")', "sql-text"),
        ('x = {"sqlite": "SELECT CURRENT_TIMESTAMP"}', "sql-text"),
        ('f"SELECT CURRENT_TIMESTAMP, {col}"', "sql-text"),
        ("func.current_timestamp()", "attribute"),
        ("sa.func.current_timestamp()", "attribute"),
        ("sqlalchemy.func.current_timestamp()", "attribute"),
        ("from sqlalchemy import current_timestamp", "import"),
        ("from sqlalchemy.sql.functions import current_timestamp as ct", "import"),
        ('func.datetime("now")', "now-call"),
        ('sa.func.strftime("%s", "now")', "now-call"),
        ('func.julianday("now")', "now-call"),
        ("func.now()", "attribute"),
        ("sa.func.now()", "attribute"),
        ("sqlalchemy.func.now()", "attribute"),
        ("conn.exec_driver_sql(\"SELECT datetime('now')\")", "sql-text"),
        ("conn.exec_driver_sql(\"SELECT strftime('%s', 'now')\")", "sql-text"),
        ('conn.exec_driver_sql("SELECT unixepoch()")', "sql-text"),
        ("conn.exec_driver_sql(\"SELECT julianday('now')\")", "sql-text"),
    ],
)
def test_scanner_catches_every_known_spelling(source: str, kind: str) -> None:
    """Positive control: a scanner that matches nothing would also report a clean tree."""
    assert [found_kind for _line, found_kind in clock_reads(ast.parse(source))] == [kind]


@pytest.mark.parametrize(
    "source",
    [
        '"""A docstring may explain why CURRENT_TIMESTAMP is whole-second."""',
        'def f():\n    """CURRENT_TIMESTAMP truncates."""\n',
        "# CURRENT_TIMESTAMP in a comment\nx = 1",
        "def leak(current_timestamp=None):\n    return g(current_timestamp)",
        "conn.exec_driver_sql(\"SELECT strftime('%Y-%m-%d %H:%M:%f', 'now')\")",
        'conn.exec_driver_sql("SELECT clock_timestamp()")',
        "func.strftime('%Y-%m-%d %H:%M:%f', 'now')",
        "datetime.now(UTC)",
        "clock.now()",
        "self.now",
        "func.datetime(column, '+5 seconds')",
    ],
)
def test_scanner_ignores_prose_and_unrelated_names(source: str) -> None:
    """Negative control: only real clock reads count, so the gate is not a prose grep."""
    assert clock_reads(ast.parse(source)) == []


def test_scanner_sees_the_real_authority_modules_as_a_live_positive() -> None:
    """The live tree is not trivially clean: the authorities themselves use the spelling.

    The Landscape module keeps ``CURRENT_TIMESTAMP`` for its PostgreSQL
    transaction-time reader and the sessions module for non-SQLite insert
    defaults, so the whole-tree scan must report them before the exclusion.
    """
    reads = _tree_clock_reads()
    assert set(reads) & _AUTHORITY_MODULES, "the scanner found nothing in the files it excludes; it may be matching nothing"
