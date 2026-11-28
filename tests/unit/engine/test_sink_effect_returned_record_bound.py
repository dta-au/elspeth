"""An effect-level returned record over many rows is recorded, so the effect finalizes.

The engine records each provider return with the partition it validated. For
an effect-level commit or reconcile, that partition grows with the rows in the
effect and is checked by finalization against the request partition, so it is
not a reason to refuse the record. These tests run the database sink, whose
returned record carries the partition at the top level and again inside its
own evidence, at sizes where the two copies together pass 64 KiB.

The second test is the unit form of resuming a stuck run: the write landed,
its response was lost, and the next attempt reconciles from the ledger marker.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, func, select

from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.plugins.sinks.database_sink import DatabaseSink, database_effect_ledger_table
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db
from tests.fixtures.stores import MockPayloadStore
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members
from tests.unit.engine.test_sink_effect_executor import _execution_request

LEDGER_TABLE = "_elspeth_sink_effects"

# 1,000 is below every limit. Before the change, 7,000 and 10,000 fail on the
# returned record (about 6,700 rows); 13,000 still fails on the commit result's
# own evidence, which this change does not touch.
_SIZES = [1_000, 7_000, 10_000]


def provision_database(url: str) -> None:
    engine = create_engine(url)
    metadata = MetaData()
    Table("output", metadata, Column("ordinal", Integer, nullable=False))
    database_effect_ledger_table(metadata, LEDGER_TABLE)
    metadata.create_all(engine)
    engine.dispose()


def database_counts(url: str) -> tuple[int, int, int]:
    """(rows, distinct ordinals, ledger markers) in the target database."""
    engine = create_engine(url)
    metadata = MetaData()
    output = Table("output", metadata, autoload_with=engine)
    ledger = Table(LEDGER_TABLE, metadata, autoload_with=engine)
    with engine.connect() as conn:
        rows = conn.scalar(select(func.count()).select_from(output))
        distinct = conn.scalar(select(func.count(func.distinct(output.c.ordinal))))
        markers = conn.scalar(select(func.count()).select_from(ledger))
    engine.dispose()
    assert type(rows) is int and type(distinct) is int and type(markers) is int
    return rows, distinct, markers


def database_sink(url: str) -> DatabaseSink:
    return inject_write_failure(
        DatabaseSink(
            {
                "url": url,
                "table": "output",
                "schema": {"mode": "fixed", "fields": ["ordinal: int"]},
                "if_exists": "append",
                "effect_ledger": {"table": LEDGER_TABLE, "schema_version": 1, "permissions": ["select", "insert"]},
            }
        )
    )


@pytest.mark.parametrize("rows", _SIZES)
def test_database_effect_over_many_rows_publishes_once_and_finalizes(tmp_path: Path, rows: int) -> None:
    url = f"sqlite:///{tmp_path / 'target.db'}"
    provision_database(url)
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, rows)

        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members), database_sink(url)
        )

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (rows, rows, 1)
        assert {member.member_state for member in factory.execution.sink_effects.get_members(result.effect.effect_id)} == {"finalized"}
    finally:
        db.close()


@pytest.mark.parametrize("rows", _SIZES)
def test_lost_database_commit_over_many_rows_reconciles_without_republishing(tmp_path: Path, rows: int) -> None:
    url = f"sqlite:///{tmp_path / 'target.db'}"
    provision_database(url)
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, rows)
        request = _execution_request(run_id, sink_id, members)

        def lose_the_response(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory, worker_id="worker-a", fault_hook=lose_the_response, coordination_token=leader_token_for(db, run_id)
            ).execute(request, database_sink(url))
        assert database_counts(url) == (rows, rows, 1)

        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            request, database_sink(url)
        )

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (rows, rows, 1)
    finally:
        db.close()
