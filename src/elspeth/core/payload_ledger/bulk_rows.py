"""Insert and check thousands of ledger rows with few statements.

While a payload transaction is open, others that write payloads wait for it.
A replay takes over every payload of its source run in one such transaction.
So the rows are packed into documents before it opens, and the database
unpacks each document in one ``INSERT ... SELECT``. Every constraint and
trigger of the table still sees each row. The insert itself stays with the
owner of the table, who also compares the number of new rows.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import batched
from typing import Any

from sqlalchemy import ColumnElement, Dialect, Select, String, Table, Text, bindparam, cast, column, func, literal, select
from sqlalchemy.dialects.postgresql import JSONB

# One statement inserts, counts or releases at most this many rows.
ROWS_PER_STATEMENT = 5_000


@dataclass(frozen=True, slots=True)
class DigestRange:
    """How many payloads a selection has up to one digest, from the range before it."""

    last: str
    members: int


@dataclass(frozen=True, slots=True)
class SharedValue:
    """A column with one value for all rows of an insert."""

    name: str
    value: str | int


@dataclass(frozen=True, slots=True)
class PackedRows:
    """Rows of one table: the values that all of them share, and documents with the values that differ."""

    shared: tuple[SharedValue, ...]
    names: tuple[str, ...]
    documents: tuple[str, ...]
    count: int

    @property
    def columns(self) -> list[str]:
        return [*(value.name for value in self.shared), *self.names]


def pack_rows(shared: tuple[SharedValue, ...], names: tuple[str, ...], rows: Iterable[tuple[str | int | bool, ...]]) -> PackedRows:
    """Pack ``rows``, each a tuple of the values for ``names``. No transaction is needed."""
    documents: list[str] = []
    count = 0
    for page in batched(rows, ROWS_PER_STATEMENT, strict=False):
        documents.append(json.dumps(page, separators=(",", ":")))
        count += len(page)
    return PackedRows(shared, names, tuple(documents), count)


def unpack(dialect: Dialect, table: Table, packed: PackedRows) -> Iterator[Select[Any]]:
    """Give each document as a SELECT of the rows in it, with the columns ``packed.columns`` of ``table``."""
    shared = [literal(value.value, table.c[value.name].type) for value in packed.shared]
    for text in packed.documents:
        document = bindparam("document", text, type_=Text())
        values: list[ColumnElement[Any]]
        if dialect.name == "postgresql":
            entry = func.jsonb_array_elements(cast(document, JSONB)).table_valued(column("value", JSONB))
            # A cast to VARCHAR(n) would cut a longer text off. The column itself refuses it.
            kinds = [Text() if isinstance(table.c[name].type, String) else table.c[name].type for name in packed.names]
            values = [cast(entry.c.value.op("->>")(literal(i)), kind) for i, kind in enumerate(kinds)]
        else:
            entry = func.json_each(document).table_valued(column("value", Text))
            values = [func.json_extract(entry.c.value, f"$[{i}]") for i in range(len(packed.names))]
        yield select(*shared, *values)
