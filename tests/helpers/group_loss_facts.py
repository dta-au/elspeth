"""Normalized group-loss facts for comparisons between isolated test runs."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.engine import Connection

from elspeth.core.landscape.schema import (
    group_losses_table,
    group_records_table,
    rows_table,
    run_sources_table,
    token_lineage_frames_table,
    token_parents_table,
    tokens_table,
)


def group_loss_facts(conn: Connection) -> tuple[Any, ...]:
    """Read loss facts from a database containing one test run.

    The comparison excludes generated IDs, the run ID, the writer and timestamps.
    It compares whether a loss was adopted and omits the numeric adoption epoch.
    Verdict rows are compared elsewhere. Group records and lineage identify the
    losses without comparing either ledger in full. Run status, terminal outcomes,
    node states, routing events and sink rows are outside this comparison.
    """
    losses = conn.execute(select(group_losses_table)).all()
    if not losses:
        return ()

    groups = {row.group_id: row for row in conn.execute(select(group_records_table))}
    ordinals = {(row.token_id, row.parent_token_id): row.ordinal for row in conn.execute(select(token_parents_table))}

    def member_key(group_id: str, member: str) -> str:
        group = groups[group_id]
        # Fork members have branch names. Expansion members have generated token IDs,
        # with a persisted output ordinal on the link back to the group's opener.
        return member if group.kind == "fork" else str(ordinals[member, group.opener_token_id])

    lineage: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for frame in conn.execute(select(token_lineage_frames_table).order_by(token_lineage_frames_table.c.depth)):
        lineage[frame.token_id].append((frame.kind, member_key(frame.group_id, frame.member_key)))

    # Source node IDs incorporate configuration such as the fixture's input path.
    tokens = (
        select(
            tokens_table.c.token_id,
            run_sources_table.c.source_name,
            rows_table.c.source_row_index,
            tokens_table.c.step_in_pipeline,
            tokens_table.c.token_data_ref,
        )
        .select_from(tokens_table)
        .join(rows_table, and_(rows_table.c.run_id == tokens_table.c.run_id, rows_table.c.row_id == tokens_table.c.row_id))
        .join(
            run_sources_table,
            and_(run_sources_table.c.run_id == rows_table.c.run_id, run_sources_table.c.source_node_id == rows_table.c.source_node_id),
        )
    )
    token_keys = {
        token.token_id: (
            token.source_name,
            token.source_row_index,
            (token.step_in_pipeline is not None, token.step_in_pipeline or 0),
            tuple(lineage[token.token_id]),
            token.token_data_ref or "",
        )
        for token in conn.execute(tokens)
    }

    records = []
    for loss in losses:
        group = groups[loss.group_id]
        # A collector release belongs to the group it closed. Its opener is a representative member.
        origin = groups[group.closes_group_id] if group.closes_group_id is not None else group
        records.append(
            (
                loss.closer_name,
                (group.kind, group.closes_group_id is not None, token_keys[origin.opener_token_id]),
                member_key(loss.group_id, loss.member_key),
                token_keys[loss.token_id],
                loss.reason,
                loss.adopted_epoch is not None,
            )
        )
    return tuple(sorted(records))
