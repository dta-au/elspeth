"""Plan the statements of a real run under many index creation orders, and name those that lose their narrow key.

Without statistics SQLite picks one of two equally good indexes by their
creation order. A statement is reported when one order finds its rows by a key
that names a few rows, and another order reads a whole run (or the whole
store) for the same condition. A list condition is planned with several
lengths, because a longer list alone can turn the choice.
"""

from __future__ import annotations

import re
import sqlite3
import traceback
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import permutations
from pathlib import Path
from typing import Any

from sqlalchemy import MetaData, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

import elspeth

_PRODUCT = str(Path(elspeth.__file__).parent)
# A whole run, owner, node or worker shares a value of these columns. A lookup by them alone grows with the run.
_SHARED = frozenset(
    {"run_id", "namespace", "kind", "owner_kind", "owner_id", "purpose", "generation"}
    | {"node_id", "source_node_id", "sink_node_id", "from_node_id", "transform_id"}
    | {"status", "state", "role", "event_type", "outcome", "path", "completed", "closer_name", "lease_owner", "attempt", "step_index"}
)
_LISTS = re.compile(r"\bIN \((?P<values>(?:\?, )*\?)\)|\(VALUES (?P<rows>(?:\((?:\?, )*\?\), )*\((?:\?, )*\?\))\)")
_LENGTHS = (1, 2, 3, 100)


@dataclass(frozen=True, slots=True)
class Statement:
    """One statement as the product issued it, with the place that issued it."""

    sql: str
    parameters: tuple[Any, ...]
    site: str


@dataclass(frozen=True, slots=True)
class LostKey:
    """A statement that keeps its narrow key in one order or list length, and loses it in another."""

    site: str
    sql: str
    narrow: tuple[str, ...]
    wide: tuple[str, ...]
    order: tuple[str, ...]


@contextmanager
def recorded_statements() -> Iterator[dict[str, Statement]]:
    """Collect each distinct SQLite statement that product code issues on any engine of this process."""
    found: dict[str, Statement] = {}

    def record(conn: Any, _cursor: Any, sql: str, parameters: Any, _context: Any, many: bool) -> None:
        looks_up = sql.startswith(("SELECT", "UPDATE", "DELETE", "WITH")) or (sql.startswith("INSERT") and "SELECT" in sql)
        if conn.dialect.name == "sqlite" and looks_up and sql not in found:
            site = next((f"{f.f_code.co_filename}:{f.f_code.co_name}" for f, _ in traceback.walk_stack(None) if _is_product(f)), None)
            if site is not None:
                values = parameters[0] if many else parameters
                found[sql] = Statement(sql, tuple(values), site.removeprefix(f"{_PRODUCT}/"))

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield found
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def _is_product(frame: Any) -> bool:
    return bool(frame.f_code.co_filename.startswith(_PRODUCT))


def _with_list_length(statement: Statement, length: int) -> tuple[str, tuple[Any, ...]]:
    """Give every bound list of the statement ``length`` items, repeating its own values."""
    sql = ""
    values: list[Any] = []
    end = taken = 0
    for match in _LISTS.finditer(statement.sql):
        group = "values" if match["values"] is not None else "rows"
        start, stop = match.span(group)
        lead = statement.sql[end:start]
        values += statement.parameters[taken : taken + lead.count("?")]
        taken += lead.count("?")
        item = "?" if group == "values" else match[group][: match[group].index(")") + 1]
        width = item.count("?")
        count = match[group].count("?")
        own = statement.parameters[taken : taken + count]
        taken += count
        values += (own * length)[: width * length]
        sql += lead + ", ".join([item] * length)
        end = stop
    return sql + statement.sql[end:], (*values, *statement.parameters[taken:])


def _orders(names: Sequence[str]) -> Iterable[tuple[str, ...]]:
    """Every order of up to four indexes. Beyond that, each index and each pair first and last, in both directions."""
    if len(names) <= 4:
        return permutations(names)
    orders: dict[tuple[str, ...], None] = {}
    for base in (list(names), list(names)[::-1]):
        for first in base:
            for second in base:
                chosen = [first] if first == second else [first, second]
                rest = [name for name in base if name not in chosen]
                orders[(*chosen, *rest)] = orders[(*rest, *chosen)] = None
    return orders


def _reads_by_shared_key(plan: Sequence[str]) -> int:
    """Count the lookups that no narrow column bounds."""
    count = 0
    for step in plan:
        if step.startswith("SCAN"):
            count += re.search(r"CONSTANT|SUBQUERY|subquery|VALUES", step) is None
        elif step.startswith("SEARCH"):
            columns = set(re.findall(r"(\w+)=\?", step))
            count += columns <= _SHARED
    return count


def lost_keys(metadata: MetaData, statements: Iterable[Statement]) -> list[LostKey]:
    """Plan every statement in every order of the indexes of each table it reads."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    metadata.create_all(engine)
    lost: dict[tuple[str, str], LostKey] = {}
    with closing(engine.raw_connection()) as pooled:
        raw = pooled.driver_connection
        assert isinstance(raw, sqlite3.Connection)
        # A plan needs the name of a function that the product defines for one read. It never calls it.
        raw.create_function("elspeth_transform_reason", 1, str)
        forms = {
            statement: list(dict.fromkeys([(statement.sql, statement.parameters), *(_with_list_length(statement, n) for n in _LENGTHS)]))
            for statement in statements
        }
        plans: dict[Statement, dict[tuple[str, ...], tuple[str, ...]]] = {statement: {} for statement in forms}
        for table in metadata.tables.values():
            read = [statement for statement in forms if re.search(rf"\b{table.name}\b", statement.sql)]
            ddl = dict(
                raw.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL", (table.name,))
            )
            for order in _orders(sorted(ddl)) if read else ():
                for name in order:
                    raw.execute(f'DROP INDEX "{name}"')
                for name in order:
                    raw.execute(ddl[name])
                for statement in read:
                    for sql, parameters in forms[statement]:
                        plan = tuple(row[3] for row in raw.execute(f"EXPLAIN QUERY PLAN {sql}", parameters))
                        plans[statement].setdefault(plan, order)
            for name in sorted(ddl):
                raw.execute(f'DROP INDEX "{name}"')
                raw.execute(ddl[name])
        for statement, orders in plans.items():
            if not orders:
                continue
            narrow, wide = min(orders, key=_reads_by_shared_key), max(orders, key=_reads_by_shared_key)
            if _reads_by_shared_key(narrow) != _reads_by_shared_key(wide):
                lost.setdefault((statement.site, narrow[0]), LostKey(statement.site, statement.sql, narrow, wide, orders[wide]))
    return list(lost.values())
