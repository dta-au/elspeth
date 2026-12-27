"""Which rows had failed before their output refused them, and which rows a source discarded.

A row that its source rejected, or that failed at a step, stays a failed one in
every count, also when the output it was sent to refused it, and the fallback
of that output took it or it was discarded. Its stored outcome then only says
where it went, so the counts read the other half here: the token's FAILED state
at its own source, or the error route in its handoff to the output. The run
totals, the web accounting and the MCP reports all use these conditions.

A row that its source discarded has no token and is in none of those counts.
The closing line of a run and the web pages name it by one condition.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, Select, and_, exists, or_, select

from elspeth.contracts import NodeStateStatus
from elspeth.contracts.enums import TerminalPath
from elspeth.core.landscape.schema import (
    node_states_table,
    rows_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
    validation_errors_table,
)

_REFUSED_PATHS = (TerminalPath.SINK_FALLBACK_TO_FAILSINK.value, TerminalPath.SINK_DISCARDED.value)


@dataclass(frozen=True, slots=True)
class RefusedFailedRows:
    """How many rows of a run had failed before their output refused them.

    ``on_fallback`` are the failed ones that a fallback took: their stored
    outcome does not say FAILURE, that of a discarded one does.
    ``rejected_by_source`` are the quarantined ones, on a fallback or discarded.
    """

    on_fallback: int
    rejected_by_source: int


def discarded_by_source(run_ids: Sequence[str]) -> ColumnElement[bool]:
    """Match the ``validation_errors`` records of the rows that a source of these runs discarded.

    A rejected row that went to an output has a record too, but it names that
    output, and the row is counted by its token.
    """
    return and_(validation_errors_table.c.run_id.in_(run_ids), validation_errors_table.c.destination == "discard")


def refused_after_failing_at_a_step() -> ColumnElement[bool]:
    """Match the ``token_outcomes`` records of the rows that a step failed and that their error output then refused.

    A step is a transform, a gate or a batch with an output in ``on_error``.
    The handoff to that output keeps this route after the write.
    """
    return and_(
        token_outcomes_table.c.path.in_(_REFUSED_PATHS),
        exists().where(
            token_work_items_table.c.run_id == token_outcomes_table.c.run_id,
            token_work_items_table.c.token_id == token_outcomes_table.c.token_id,
            token_work_items_table.c.pending_path == TerminalPath.ON_ERROR_ROUTED.value,
        ),
    )


def failed_at_own_source() -> ColumnElement[bool]:
    """Only a failed state at the row's own source proves source rejection."""
    return (
        exists()
        .where(
            node_states_table.c.token_id == tokens_table.c.token_id,
            node_states_table.c.node_id == rows_table.c.source_node_id,
            node_states_table.c.status == NodeStateStatus.FAILED.value,
        )
        .correlate(tokens_table, rows_table)
    )


def refused_failed_rows(run_ids: Sequence[str]) -> Select[tuple[str, str, str, bool]]:
    """Select ``run_id``, ``token_id``, stored ``outcome`` and ``rejected_by_source`` of each failed row that its output refused.

    The state is looked up by token and node, which the schema makes unique
    per attempt. Without a run predicate SQLite cannot choose to scan every
    state of the run for each token.
    """
    rejected_by_its_source = failed_at_own_source()
    return (
        select(
            token_outcomes_table.c.run_id,
            token_outcomes_table.c.token_id,
            token_outcomes_table.c.outcome,
            rejected_by_its_source.label("rejected_by_source"),
        )
        .join(tokens_table, tokens_table.c.token_id == token_outcomes_table.c.token_id)
        .join(rows_table, rows_table.c.row_id == tokens_table.c.row_id)
        .where(token_outcomes_table.c.run_id.in_(run_ids))
        .where(token_outcomes_table.c.completed == 1)
        .where(token_outcomes_table.c.path.in_(_REFUSED_PATHS))
        .where(or_(rejected_by_its_source, refused_after_failing_at_a_step()))
    )
