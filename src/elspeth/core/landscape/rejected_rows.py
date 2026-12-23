"""Which rows their source rejected and their output then refused.

A row its source rejected keeps that end in every count, also when the output
it was sent to refused it, and the fallback of that output took it or it was
discarded. Its stored outcome then only says where it went, so the counts read
the other half here: the token's FAILED state at its own source. The run
totals, the web accounting and the MCP diagnosis all use this one query.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import Select, exists, select

from elspeth.contracts import NodeStateStatus
from elspeth.contracts.enums import TerminalPath
from elspeth.core.landscape.schema import node_states_table, rows_table, token_outcomes_table, tokens_table


@dataclass(frozen=True, slots=True)
class RefusedRejectedRows:
    """How many source-rejected rows of a run their output refused, by where they went.

    All of them are quarantined and failed. The stored outcome of a discarded
    one says FAILURE already, that of one on a fallback output does not.
    """

    on_fallback: int
    discarded: int


def refused_rejected_rows(run_ids: Sequence[str]) -> Select[tuple[str, str, str]]:
    """Select ``run_id``, ``token_id`` and stored ``outcome`` of each source-rejected row that its output refused.

    The state is looked up by token and node, which the schema makes unique
    per attempt. Without a run predicate SQLite cannot choose to scan every
    state of the run for each token.
    """
    rejected_by_its_source = exists().where(
        node_states_table.c.token_id == tokens_table.c.token_id,
        node_states_table.c.node_id == rows_table.c.source_node_id,
        node_states_table.c.status == NodeStateStatus.FAILED.value,
    )
    return (
        select(token_outcomes_table.c.run_id, token_outcomes_table.c.token_id, token_outcomes_table.c.outcome)
        .join(tokens_table, tokens_table.c.token_id == token_outcomes_table.c.token_id)
        .join(rows_table, rows_table.c.row_id == tokens_table.c.row_id)
        .where(token_outcomes_table.c.run_id.in_(run_ids))
        .where(token_outcomes_table.c.completed == 1)
        .where(token_outcomes_table.c.path.in_((TerminalPath.SINK_FALLBACK_TO_FAILSINK.value, TerminalPath.SINK_DISCARDED.value)))
        .where(rejected_by_its_source)
    )
