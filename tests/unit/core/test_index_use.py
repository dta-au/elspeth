"""One creation order for the indexes of a table, and statements that do not depend on it.

SQLite and PostgreSQL break ties between equally good indexes by their creation
order, so the order is part of what a store does.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import Column, Connection, Engine, Index, Integer, MetaData, String, Table, create_engine, select, tuple_
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.pool import StaticPool

from elspeth.core.index_use import checked_only, fix_index_order, rows_in
from elspeth.core.landscape.database import create_additive_indexes
from elspeth.core.landscape.schema import metadata as landscape_metadata
from elspeth.web.sessions.models import metadata as session_metadata

STORES = [pytest.param(landscape_metadata, id="landscape"), pytest.param(session_metadata, id="session")]


def _memory() -> Engine:
    return create_engine("sqlite://", poolclass=StaticPool)


def _created(conn: Connection) -> dict[str, list[str]]:
    """Name the explicit indexes of each table in creation order."""
    created: dict[str, list[str]] = {}
    for table, name in conn.exec_driver_sql(
        "SELECT tbl_name, name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY rowid"
    ):
        created.setdefault(table, []).append(name)
    return created


def _in_name_order(metadata: MetaData) -> dict[str, list[str]]:
    return {name: sorted(str(index.name) for index in table.indexes) for name, table in metadata.tables.items() if table.indexes}


@pytest.mark.parametrize("metadata", STORES)
def test_a_new_store_creates_the_indexes_of_a_table_in_name_order(metadata: MetaData) -> None:
    engine = _memory()
    metadata.create_all(engine)
    with engine.connect() as conn:
        created = _created(conn)

    assert max(len(names) for names in created.values()) > 5, "no table is left whose order could differ"
    assert created == _in_name_order(metadata)


def test_missing_indexes_are_added_in_name_order() -> None:
    engine = _memory()
    landscape_metadata.create_all(engine)
    added = ["ix_token_lineage_frames_group_kind", "ix_token_lineage_frames_group_member_token"]
    with engine.begin() as conn:
        for name in added:
            conn.exec_driver_sql(f"DROP INDEX {name}")
        create_additive_indexes(conn)
        assert _created(conn)["token_lineage_frames"] == added


WORK = Table("work", MetaData(), Column("run", String), Column("token", String), Column("part", Integer))
ROWS = [("a", 1), ("b", 2), ("c", 3)]


@pytest.fixture
def work() -> Engine:
    engine = _memory()
    with engine.begin() as conn:
        WORK.create(conn)
        conn.execute(WORK.insert(), [{"run": "r", "token": token, "part": part} for token, part in (*ROWS, ("a", 2), ("d", 4))])
    return engine


def _plan(conn: Connection, statement: Any) -> str:
    compiled = statement.compile(conn, compile_kwargs={"render_postcompile": True})
    parameters = tuple(compiled.params[name] for name in compiled.positiontup)
    return " ".join(row.detail for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {compiled}", parameters))


@pytest.mark.parametrize("order", [("by_run", "by_token"), ("by_token", "by_run")], ids="-".join)
def test_a_checked_condition_leaves_the_narrow_index_in_either_order(work: Engine, order: tuple[str, str]) -> None:
    columns = {"by_run": "run", "by_token": "token"}
    with work.begin() as conn:
        for name in order:
            conn.exec_driver_sql(f"CREATE INDEX {name} ON work ({columns[name]})")
        statement = select(WORK.c.part).where(checked_only(WORK.c.run == "r"), WORK.c.token == "a").order_by(WORK.c.part)

        assert "by_token (token=?)" in _plan(conn, statement)
        assert conn.scalars(statement).all() == [1, 2]
        assert conn.scalars(select(WORK.c.part).where(checked_only(WORK.c.run == "other"), WORK.c.token == "a")).all() == []


@pytest.mark.parametrize("count", [1, 2, 3])
def test_a_list_of_rows_is_looked_up_in_the_index_of_its_columns(work: Engine, count: int) -> None:
    with work.begin() as conn:
        conn.exec_driver_sql("CREATE INDEX by_run ON work (run)")
        conn.exec_driver_sql("CREATE INDEX by_row ON work (token, part)")
        statement = select(WORK.c.token, WORK.c.part).where(
            checked_only(WORK.c.run == "r"), rows_in((WORK.c.token, WORK.c.part), ROWS[:count])
        )

        # An older SQLite seeks by the text column and tests the number.
        assert "USING INDEX by_row (token=?" in _plan(conn, statement)
        assert sorted(tuple(row) for row in conn.execute(statement)) == ROWS[:count]


def test_a_list_of_rows_changes_its_text_for_sqlite_alone() -> None:
    columns = (WORK.c.token, WORK.c.part)
    ours, plain = rows_in(columns, ROWS), tuple_(*columns).in_(ROWS)
    expanded = {"render_postcompile": True}

    assert str(ours.compile(dialect=postgresql.dialect(), compile_kwargs=expanded)) == str(
        plain.compile(dialect=postgresql.dialect(), compile_kwargs=expanded)
    )
    assert "IN (SELECT * FROM (VALUES (?, ?), (?, ?), (?, ?)))" in str(ours.compile(dialect=sqlite.dialect(), compile_kwargs=expanded))


def test_the_order_does_not_depend_on_the_order_of_declaration() -> None:
    names = ["m", "z", "a", "k"]
    for declared in (names, names[::-1]):
        table = Table("t", MetaData(), Column("x", Integer), *(Index(name, "x") for name in declared))
        fix_index_order(table.metadata)
        assert [index.name for index in table.indexes] == ["a", "k", "m", "z"]
