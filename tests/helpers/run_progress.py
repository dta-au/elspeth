"""A run's recorded Landscape work, as a snapshot a progress-aware wait can compare.

The snapshot counts what a run has done: source rows, work items and node states by status,
outcomes, sink effects by state, their members and attempts, payload attempts and artifacts. It deliberately
leaves out every liveness clock (the leader seat's and the workers' heartbeat expiries). A
heartbeat shows a process is alive, not that the run is advancing, and a live but stuck leader
must still count as a stall.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, Table, func, select
from sqlalchemy.engine import Connection

from elspeth.contracts.payload_identity import PayloadHolderKind
from elspeth.core.landscape.schema import (
    artifacts_table,
    node_states_table,
    payload_attempts_table,
    rows_table,
    sink_effect_attempts_table,
    sink_effect_members_table,
    sink_effects_table,
    token_outcomes_table,
    token_work_items_table,
)


def landscape_work_counts(conn: Connection, run_id: str) -> tuple[object, ...]:
    """The run's work counts, each in a fixed position; per-state counts are sorted (state, count) pairs."""

    def by_state(column: ColumnElement[str], *where: ColumnElement[bool]) -> tuple[tuple[str, int], ...]:
        rows = conn.execute(select(column, func.count()).where(*where).group_by(column)).all()
        return tuple(sorted((state, count) for state, count in rows))

    def count(table: Table, *where: ColumnElement[bool]) -> int:
        return conn.execute(select(func.count()).select_from(table).where(*where)).scalar_one()

    attempts = conn.execute(
        select(sink_effect_attempts_table.c.state, func.count())
        .select_from(
            sink_effect_attempts_table.join(sink_effects_table, sink_effect_attempts_table.c.effect_id == sink_effects_table.c.effect_id)
        )
        .where(sink_effects_table.c.run_id == run_id)
        .group_by(sink_effect_attempts_table.c.state)
    ).all()
    return (
        count(rows_table, rows_table.c.run_id == run_id),
        by_state(token_work_items_table.c.status, token_work_items_table.c.run_id == run_id),
        count(token_outcomes_table, token_outcomes_table.c.run_id == run_id),
        by_state(node_states_table.c.status, node_states_table.c.run_id == run_id),
        by_state(sink_effects_table.c.state, sink_effects_table.c.run_id == run_id),
        count(sink_effect_members_table, sink_effect_members_table.c.run_id == run_id),
        tuple(sorted((state, n) for state, n in attempts)),
        count(artifacts_table, artifacts_table.c.run_id == run_id),
        # Each distinct sink payload can be claimed and sealed before the effect is reserved.
        by_state(
            payload_attempts_table.c.state,
            payload_attempts_table.c.kind == PayloadHolderKind.RUN,
            payload_attempts_table.c.holder_id == run_id,
        ),
    )
