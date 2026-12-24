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
* ``.now`` on ``func`` or on SQLAlchemy's functions module under any alias
  (SQLite renders it as ``CURRENT_TIMESTAMP``), and an import of ``now`` or
  ``current_timestamp`` from a ``sqlalchemy`` module; never ``datetime.now``;
* SQLite's other whole-second reads of the current time, in SQL text and as
  ``func.<fn>(...)`` calls: ``datetime()`` / ``date()`` / ``time()`` /
  ``julianday()`` / ``unixepoch()`` with no argument or with ``now`` (either
  quote style), and ``strftime`` whose FORMAT argument has no ``%f`` while its
  time-value is ``now`` or omitted.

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


_NOW_FUNCTIONS = frozenset({"datetime", "date", "time", "julianday", "unixepoch"})
_FUNC_MODULE_NAMES = frozenset({"func", "functions", "expression"})
_CLOCK_NAMES = frozenset({"now", "current_timestamp"})
# ``datetime()`` / ``date('now')`` / ``unixepoch("now")``: SQLite reads the
# current time when the time-value is omitted or is ``now``, in either quote
# style. ``unixepoch(created_at)`` converts a stored value and is not a read.
_NOW_CALL_TEXT = re.compile(r"\b(?:datetime|date|time|julianday|unixepoch)\s*\(\s*(?:\)|'now'|\"now\")", re.IGNORECASE)
_STRFTIME_OPEN = re.compile(r"\bstrftime\s*\(", re.IGNORECASE)


def _read_argument(text: str, start: int) -> tuple[str, bool, int]:
    """One SQL call argument from ``start``: ``(text, is_quoted_literal, index after it)``."""
    while start < len(text) and text[start].isspace():
        start += 1
    if start < len(text) and text[start] in "'\"":
        end = text.find(text[start], start + 1)
        end = len(text) if end == -1 else end + 1
        literal = text[start + 1 : end - 1]
        return literal, True, end
    end = start
    while end < len(text) and text[end] not in ",)":
        end += 1
    return text[start:end].strip(), False, end


def _strftime_reads_now_without_fraction(text: str) -> bool:
    """Any ``strftime(`` whose time-value is ``now`` or omitted and whose FORMAT is not a literal holding ``%f``.

    A format that is not a quoted literal (a bound placeholder, a column) cannot
    be shown to carry a fraction, so it fails safe and is flagged.
    """
    for opening in _STRFTIME_OPEN.finditer(text):
        fmt, quoted, index = _read_argument(text, opening.end())
        reads_now = True
        if index < len(text) and text[index] == ",":
            time_value, _, _ = _read_argument(text, index + 1)
            reads_now = time_value.lower() == "now"
        if reads_now and not (quoted and "%f" in fmt):
            return True
    return False


def _whole_second_now_text(text: str) -> bool:
    """SQL text that reads SQLite's current time at whole-second precision."""
    if "CURRENT_TIMESTAMP" in text.upper():
        return True
    return bool(_NOW_CALL_TEXT.search(text)) or _strftime_reads_now_without_fraction(text)


def _func_receivers(tree: ast.AST) -> frozenset[str]:
    """Names that denote ``sqlalchemy.func`` or its functions module in this file, aliases included."""
    names = {"func"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sqlalchemy"):
            names.update((alias.asname or alias.name) for alias in node.names if alias.name in _FUNC_MODULE_NAMES)
        elif isinstance(node, ast.Import):
            names.update(
                alias.asname
                for alias in node.names
                if alias.asname and alias.name.startswith("sqlalchemy") and alias.name.rsplit(".", 1)[-1] in _FUNC_MODULE_NAMES
            )
    return frozenset(names)


def _is_func_receiver(expression: ast.expr, receivers: frozenset[str]) -> bool:
    if isinstance(expression, ast.Name):
        return expression.id in receivers
    return isinstance(expression, ast.Attribute) and expression.attr in _FUNC_MODULE_NAMES


def _is_whole_second_now_call(node: ast.Call, receivers: frozenset[str]) -> bool:
    """``func.datetime()`` / ``func.date("now")`` / ``func.strftime("%s")`` and friends."""
    function = node.func
    if not isinstance(function, ast.Attribute) or not _is_func_receiver(function.value, receivers):
        return False
    strings = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
    if function.attr in _NOW_FUNCTIONS:
        return not node.args or any(value.lower() == "now" for value in strings)
    if function.attr == "strftime" and node.args:
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)) or "%f" in first.value:
            return False
        return len(node.args) == 1 or (isinstance(node.args[1], ast.Constant) and str(node.args[1].value).lower() == "now")
    return False


def clock_reads(tree: ast.AST) -> list[tuple[int, str]]:
    """Every whole-second SQLite clock spelling in one parsed module, as ``(line, kind)``."""
    docstrings = _docstring_nodes(tree)
    receivers = _func_receivers(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            if _whole_second_now_text(node.value):
                found.append((node.lineno, "sql-text"))
        elif isinstance(node, ast.Attribute):
            if node.attr.lower() == "current_timestamp" or (node.attr == "now" and _is_func_receiver(node.value, receivers)):
                found.append((node.lineno, "attribute"))
        elif isinstance(node, ast.Call) and _is_whole_second_now_call(node, receivers):
            found.append((node.lineno, "now-call"))
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").startswith("sqlalchemy"):
                for alias in node.names:
                    if alias.name.lower() in _CLOCK_NAMES:
                        found.append((node.lineno, "import"))
        elif isinstance(node, ast.Import):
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
    ("source", "kinds"),
    [
        ('conn.exec_driver_sql("SELECT CURRENT_TIMESTAMP").scalar_one()', ["sql-text"]),
        ('conn.exec_driver_sql("select current_timestamp")', ["sql-text"]),
        ('text("UPDATE t SET at = CURRENT_TIMESTAMP")', ["sql-text"]),
        ('literal_column("CURRENT_TIMESTAMP")', ["sql-text"]),
        ('x = {"sqlite": "SELECT CURRENT_TIMESTAMP"}', ["sql-text"]),
        ('f"SELECT CURRENT_TIMESTAMP, {col}"', ["sql-text"]),
        ("func.current_timestamp()", ["attribute"]),
        ("sa.func.current_timestamp()", ["attribute"]),
        ("sqlalchemy.func.current_timestamp()", ["attribute"]),
        ("from sqlalchemy import current_timestamp", ["import"]),
        ("from sqlalchemy.sql.functions import current_timestamp as ct", ["import"]),
        ("from sqlalchemy.sql.functions import now", ["import"]),
        ("from sqlalchemy.sql.expression import now as n", ["import"]),
        ("func.now()", ["attribute"]),
        ("sa.func.now()", ["attribute"]),
        ("sqlalchemy.func.now()", ["attribute"]),
        ("from sqlalchemy import func as sa_func\nsa_func.now()", ["attribute"]),
        ("import sqlalchemy.sql.functions as fn\nfn.now()", ["attribute"]),
        ("from sqlalchemy.sql import functions\nfunctions.now()", ["attribute"]),
        ("sqlalchemy.sql.functions.now()", ["attribute"]),
        ("from sqlalchemy.sql import functions as F\nF.current_timestamp()", ["attribute"]),
        ('func.datetime("now")', ["now-call"]),
        ("func.datetime()", ["now-call"]),
        ("sa.func.date()", ["now-call"]),
        ("from sqlalchemy import func as f2\nf2.julianday()", ["now-call"]),
        ('sa.func.strftime("%s", "now")', ["now-call"]),
        ('func.strftime("%s")', ["now-call"]),
        ('func.julianday("now")', ["now-call"]),
        ("conn.exec_driver_sql(\"SELECT datetime('now')\")", ["sql-text"]),
        ("conn.exec_driver_sql('SELECT datetime(\"now\")')", ["sql-text"]),
        ('conn.exec_driver_sql("SELECT datetime()")', ["sql-text"]),
        ('conn.exec_driver_sql("SELECT date(), time(), julianday()")', ["sql-text"]),
        ("conn.exec_driver_sql(\"SELECT strftime('%s', 'now')\")", ["sql-text"]),
        ('conn.exec_driver_sql(\'SELECT strftime("%Y-%m-%d %H:%M:%S", "now")\')', ["sql-text"]),
        ("conn.exec_driver_sql(\"SELECT strftime('%s')\")", ["sql-text"]),
        ("conn.exec_driver_sql(\"SELECT strftime('%Y-%m-%d %H:%M:%f', 'now'), strftime('%s', 'now')\")", ["sql-text"]),
        ('conn.exec_driver_sql("SELECT unixepoch()")', ["sql-text"]),
        ("conn.exec_driver_sql(\"SELECT unixepoch('now')\")", ["sql-text"]),
        ("conn.exec_driver_sql(\"SELECT strftime(?, 'now')\")", ["sql-text"]),
        ('conn.exec_driver_sql("SELECT strftime(:fmt, \\"now\\")")', ["sql-text"]),
        ("conn.exec_driver_sql(\"SELECT strftime(fmt_column, 'now') FROM t\")", ["sql-text"]),
        ('conn.exec_driver_sql("SELECT strftime(?)")', ["sql-text"]),
        ("conn.exec_driver_sql(\"SELECT julianday('now')\")", ["sql-text"]),
    ],
)
def test_scanner_catches_every_known_spelling(source: str, kinds: list[str]) -> None:
    """Positive control: a scanner that matches nothing would also report a clean tree."""
    assert [found_kind for _line, found_kind in clock_reads(ast.parse(source))] == kinds


@pytest.mark.parametrize(
    "source",
    [
        '"""A docstring may explain why CURRENT_TIMESTAMP is whole-second."""',
        'def f():\n    """CURRENT_TIMESTAMP truncates."""\n',
        "# CURRENT_TIMESTAMP in a comment\nx = 1",
        "def leak(current_timestamp=None):\n    return g(current_timestamp)",
        "conn.exec_driver_sql(\"SELECT strftime('%Y-%m-%d %H:%M:%f', 'now')\")",
        "conn.exec_driver_sql(\"SELECT strftime('%Y', created_at)\")",
        'conn.exec_driver_sql("SELECT clock_timestamp()")',
        "func.strftime('%Y-%m-%d %H:%M:%f', 'now')",
        "func.strftime('%Y', column)",
        "datetime.now(UTC)",
        "clock.now()",
        "self.now",
        "moment.date()\nmoment.time()\nmoment.datetime()",
        "func.datetime(column, '+5 seconds')",
        "func.date(column)",
        'conn.exec_driver_sql("SELECT unixepoch(created_at) FROM t")',
        'conn.exec_driver_sql("SELECT strftime(?, created_at) FROM t")',
        "conn.exec_driver_sql(\"SELECT strftime('%Y-%m-%d %H:%M:%f', 'now')\")",
        "from datetime import datetime\ndatetime.now()",
        "from sqlalchemy import func\nfunc.coalesce(a, b)",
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
