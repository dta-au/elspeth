"""A database output stores every field of every accepted row, whatever fields its neighbours have.

An observed schema and the rows an output receives from validation or from a
transform's ``on_error`` give one write rows with different fields. Each test
compares what was sent with what the table holds, value by value.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from itertools import permutations
from pathlib import Path

import pytest
from sqlalchemy import Column, Engine, Integer, MetaData, Table, Text, create_engine, event, select
from sqlalchemy.exc import DataError

from elspeth.contracts.sink_effects import (
    SinkEffectCommitResult,
    SinkEffectInspectionRequest,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
)
from elspeth.plugins.sinks.database_sink import DatabaseEffectLedgerError, DatabaseSink, database_effect_ledger_table
from tests.fixtures.base_classes import inject_write_failure
from tests.unit.plugins.sinks.test_database_sink_large_batch import _CTX, _LEDGER, _effect_input

type Row = dict[str, object]

# What a column holds when the row does not have its field.
_WHEN_ABSENT: Row = {"id": None, "amount": None, "note": "no note", "level": 7}
_FIELD_SETS: tuple[Row, ...] = (
    {"id": 1},
    {"id": 2, "amount": "two"},
    {"note": "three", "id": 3},
    {"id": 4, "level": 40, "note": "four", "amount": "4"},
)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    metadata = MetaData()
    Table(
        "output",
        metadata,
        Column("written", Integer, primary_key=True, autoincrement=True),
        Column("id", Integer, unique=True),
        Column("amount", Text),
        Column("note", Text, nullable=False, server_default="no note"),
        Column("level", Integer, server_default="7"),
    )
    database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    metadata.create_all(engine)
    yield engine
    engine.dispose()


def _sink(engine: Engine) -> DatabaseSink:
    url = engine.url.render_as_string(hide_password=False)
    return inject_write_failure(
        DatabaseSink({"url": url, "table": "output", "schema": {"mode": "observed"}, "if_exists": "append", "effect_ledger": _LEDGER})
    )


def _write(engine: Engine, rows: Sequence[Row], *, sink: DatabaseSink | None = None) -> SinkEffectCommitResult:
    sink = sink or _sink(engine)
    effect_input = _effect_input(list(rows))
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None), _CTX)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="a" * 64, effect_input=effect_input, inspection=inspection), _CTX)
    result = sink.commit_effect(plan, _CTX)
    reconciled = _sink(engine).reconcile_effect(plan, _CTX)
    assert reconciled.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert reconciled.accepted_ordinals == result.accepted_ordinals
    return result


def _stored(engine: Engine) -> list[Row]:
    """Every stored row in the order it was written."""
    table = Table("output", MetaData(), autoload_with=engine)
    with engine.connect() as connection:
        rows = connection.execute(select(table).order_by(table.c.written)).mappings().all()
    return [{name: value for name, value in row.items() if name != "written"} for row in rows]


def _expected(rows: Sequence[Row], result: SinkEffectCommitResult) -> list[Row]:
    """What the rows recorded as accepted must look like in the table."""
    return [{**_WHEN_ABSENT, **rows[ordinal]} for ordinal in result.accepted_ordinals]


@pytest.mark.parametrize("rows", permutations(_FIELD_SETS), ids=lambda rows: "-".join(str(row["id"]) for row in rows))
def test_every_value_of_every_row_is_stored_in_row_order(engine: Engine, rows: tuple[Row, ...]) -> None:
    result = _write(engine, rows)

    assert result.accepted_ordinals == (0, 1, 2, 3)
    assert _stored(engine) == _expected(rows, result)


def test_an_absent_field_takes_the_column_default_and_an_explicit_null_stays_null(engine: Engine) -> None:
    rows: list[Row] = [{"id": 1, "level": None}, {"id": 2}, {"id": 3, "level": None, "amount": None}]

    result = _write(engine, rows)

    assert [row["level"] for row in _stored(engine)] == [None, 7, None]
    assert _stored(engine) == _expected(rows, result)


def test_a_refused_row_takes_no_row_of_any_field_set_with_it(engine: Engine) -> None:
    rows: list[Row] = [
        {"id": 1},
        {"id": 2, "amount": "two"},
        {"id": 1, "amount": "a duplicate id"},
        {"note": "three", "id": 3},
        {"id": 5, "note": None},
        {"id": 4},
    ]

    result = _write(engine, rows)

    assert result.accepted_ordinals == (0, 1, 3, 5)
    assert result.diverted_ordinals == (2, 4)
    assert _stored(engine) == _expected(rows, result)


def test_rows_with_different_fields_are_written_in_one_transaction(engine: Engine) -> None:
    sink = _sink(engine)
    effect_input = _effect_input(list(_FIELD_SETS))
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None), _CTX)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="a" * 64, effect_input=effect_input, inspection=inspection), _CTX)
    statements: list[str] = []
    sink_engine = sink._engine
    assert sink_engine is not None
    event.listen(sink_engine, "commit", lambda _connection: statements.append("commit"))
    event.listen(
        sink_engine,
        "before_cursor_execute",
        lambda _connection, _cursor, statement, *_rest: statements.append(statement) if statement.startswith("INSERT") else None,
    )

    sink.commit_effect(plan, _CTX)

    assert [statement == "commit" for statement in statements] == [False] * (len(statements) - 1) + [True]
    assert len(_stored(engine)) == len(_FIELD_SETS)


@pytest.mark.parametrize("position", [0, 1, 2])
@pytest.mark.parametrize("duplicate", [False, True], ids=["batch", "row-by-row"])
def test_only_the_row_with_a_field_the_table_does_not_have_is_refused(engine: Engine, position: int, duplicate: bool) -> None:
    rows: list[Row] = [{"id": 1}, {"id": 2, "amount": "two"}]
    rows.insert(position, {"id": 3, "colour": "private", "amount": "not stored either", "shape": "x"})
    if duplicate:
        rows.append({"id": 1, "note": "a duplicate id"})
    sink = _sink(engine)

    result = _write(engine, rows, sink=sink)

    refused = [position, 3] if duplicate else [position]
    assert list(result.diverted_ordinals) == refused
    assert _stored(engine) == _expected(rows, result)
    # The reason names the fields and none of the values.
    reasons = {diversion.row_index: diversion.reason for diversion in sink._get_diversions()}
    assert sorted(reasons) == refused
    assert reasons[position] == "Row contains fields the database table does not have: colour, shape"
    kinds = {diversion.row_index: diversion.kind.value for diversion in sink._get_diversions()}
    assert kinds[position] == "output_schema_mismatch"
    if duplicate:
        assert kinds[3] == "output_constraint_failed"


def test_a_driver_data_error_is_a_target_refusal(engine: Engine) -> None:
    sink = _sink(engine)

    def reject_value(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if statement.startswith("INSERT INTO output "):
            raise DataError(statement, {}, ValueError("out of range"))

    effect_input = _effect_input([{"id": 1}])
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None), _CTX)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="a" * 64, effect_input=effect_input, inspection=inspection), _CTX)
    assert sink._engine is not None
    event.listen(sink._engine, "before_cursor_execute", reject_value)
    result = sink.commit_effect(plan, _CTX)
    assert result.diverted_ordinals == (0,)
    [refusal] = sink._get_diversions()
    assert refusal.kind.value == "output_rejected"


def test_a_write_whose_rows_all_have_unknown_fields_stores_nothing(engine: Engine) -> None:
    result = _write(engine, [{"id": 1, "colour": "a"}, {"colour": "b"}])

    assert result.accepted_ordinals == ()
    assert result.diverted_ordinals == (0, 1)
    assert _stored(engine) == []


def test_another_process_refuses_the_same_rows_from_the_stored_plan(engine: Engine) -> None:
    rows: list[Row] = [{"id": 1}, {"id": 2, "colour": "private"}, {"id": 3, "note": "three"}]
    effect_input = _effect_input(list(rows))
    first = _sink(engine)
    inspection = first.inspect_effect(SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None), _CTX)
    plan = first.prepare_effect(SinkEffectPrepareRequest(effect_id="a" * 64, effect_input=effect_input, inspection=inspection), _CTX)
    first.close()

    second = _sink(engine)
    second.restage_effect(plan, effect_input, _CTX)
    result = second.commit_effect(plan, _CTX)

    assert (result.accepted_ordinals, result.diverted_ordinals) == ((0, 2), (1,))
    assert _stored(engine) == _expected(rows, result)
    # A repeat of the write returns the recorded result and adds no row.
    third = _sink(engine)
    third.restage_effect(plan, effect_input, _CTX)
    assert third.commit_effect(plan, _CTX) == result
    assert len(_stored(engine)) == 2


@pytest.mark.parametrize(("mode", "match"), [("fixed", "do not match the fixed"), ("flexible", "missing flexible sink schema columns")])
def test_a_declared_field_without_a_column_stops_the_write(engine: Engine, mode: str, match: str) -> None:
    # A declared field is configuration, not row content: no row is refused for it.
    url = engine.url.render_as_string(hide_password=False)
    schema = {"mode": mode, "fields": ["id: int", "colour: str?"]}
    sink = inject_write_failure(
        DatabaseSink({"url": url, "table": "output", "schema": schema, "if_exists": "append", "effect_ledger": _LEDGER})
    )

    with pytest.raises(DatabaseEffectLedgerError, match=match):
        _write(engine, [{"id": 1}], sink=sink)

    assert _stored(engine) == []
