"""Write statements so that SQLite finds the narrow index whatever order the indexes have.

Without statistics SQLite rates two indexes as equal when a statement fixes as
many of their columns, and then takes one by creation order. One of them may
hold a handful of rows and the other the whole run. PostgreSQL chooses by its
statistics, so both forms here change the text for SQLite alone.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from sqlalchemy import BinaryExpression, ColumnElement, MetaData, tuple_
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.operators import and_
from sqlalchemy.util import OrderedSet


def fix_index_order(metadata: MetaData) -> None:
    """Order the indexes of every table by name. Call it after the last index is declared.

    SQLAlchemy keeps ``Table.indexes`` in a set that is ordered by memory
    address, and creates them in that order. The plans of two stores of one
    release would differ by chance.
    """
    for table in metadata.tables.values():
        table.indexes = OrderedSet(sorted(table.indexes, key=lambda index: str(index.name)))


def checked_only(condition: ColumnElement[bool]) -> ColumnElement[bool]:
    """Let SQLite test ``condition`` on the rows that the rest of the statement finds, and use no index for it.

    Put it around a condition that a whole run shares, beside a key that names
    a few rows. Other databases get the plain condition.
    """
    test = condition.is_(True)
    return _Checked(test.left, test.right, test.operator, type_=test.type, negate=test.negate)


def rows_in(columns: Sequence[ColumnElement[Any]], rows: Collection[tuple[Any, ...]]) -> ColumnElement[bool]:
    """``(first, second, ...) IN (rows)`` that every SQLite version can look up in an index.

    SQLite 3.40 cannot seek by a bare list of two or more rows. It then finds
    the rows by the other conditions, which can mean the whole run. It can
    seek by a SELECT of the same list.
    """
    test = tuple_(*columns).in_(rows)
    return BinaryExpression(test.left, _RowList(test.right), test.operator, type_=test.type)


class _Checked(BinaryExpression[bool]):
    """``condition IS 1`` for SQLite, and ``condition`` for every other database."""

    inherit_cache = True


@compiles(_Checked)
def _checked(element: _Checked, compiler: SQLCompiler, **kw: Any) -> str:
    condition = element.left.element if isinstance(element.left, Grouping) else element.left
    return compiler.process(condition.self_group(against=and_), **kw)


@compiles(_Checked, "sqlite")
def _checked_sqlite(element: _Checked, compiler: SQLCompiler, **kw: Any) -> str:
    return compiler.process(BinaryExpression(element.left, element.right, element.operator), **kw)


class _RowList(Grouping[Any]):
    """The bound list on the right of :func:`rows_in`."""

    inherit_cache = True


@compiles(_RowList)
def _row_list(element: _RowList, compiler: SQLCompiler, **kw: Any) -> str:
    return compiler.process(element.element, **kw)


@compiles(_RowList, "sqlite")
def _row_list_sqlite(element: _RowList, compiler: SQLCompiler, **kw: Any) -> str:
    return f"(SELECT * FROM {compiler.process(element.element, **kw)})"
