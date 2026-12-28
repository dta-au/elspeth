"""Compare deterministic terminal state evidence at the end of verification."""

from __future__ import annotations

from collections.abc import Iterator
from hashlib import sha256
from itertools import chain, groupby
from operator import attrgetter
from typing import Any

from sqlalchemy import ColumnElement, Select, Text, and_, case, cast, exists, func, literal, or_, select
from sqlalchemy.engine import Row
from sqlalchemy.sql.selectable import CTE

from elspeth.contracts.enums import Determinism, NodeStateStatus, NodeType
from elspeth.contracts.errors import AuditIntegrityError, VerificationMismatchError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.core.landscape._database_ops import ReadSnapshot
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    aggregation_results_table,
    coalesce_effect_members_table,
    coalesce_effects_table,
    edges_table,
    group_records_table,
    node_states_table,
    nodes_table,
    routing_events_table,
    rows_table,
    token_lineage_frames_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)

_PAGE = 512


def _superseded() -> ColumnElement[bool]:
    """Same claim boundary as superseded_call_ids, including a changed route after resume."""
    state, node = node_states_table.c, nodes_table.c
    later = node_states_table.alias("later")
    work = token_work_items_table.c
    # A barrier can start new work behind the reclaimed part of the row.
    # Its downstream attempts have independent numbering.
    intervening_work = (
        select(1)
        .where(
            work.run_id == later.c.run_id,
            work.token_id == later.c.token_id,
            work.step_index > later.c.step_index,
            work.step_index <= state.step_index,
        )
        .correlate(later, node_states_table)
        .exists()
    )
    return (
        select(1)
        .where(
            later.c.token_id == state.token_id,
            later.c.claim_first_attempt > state.claim_first_attempt,
            later.c.step_index <= state.step_index,
            or_(later.c.step_index == state.step_index, and_(node.node_type == NodeType.TRANSFORM, ~intervening_work)),
        )
        .correlate(node_states_table, nodes_table)
        .exists()
    )


def _token_paths(runs: tuple[str, str]) -> CTE:
    """Address siblings by their ordinal path, including after frames have been popped.

    A token opens at most one group. A merge has one result and several
    parents. Follow its first parent once, and compare every parent's
    position and merged payload at the coalesce step itself.
    """
    t, p = tokens_table.c, token_parents_table.c
    roots = (
        select(t.token_id, t.row_id, cast(literal(""), Text).label("path"))
        .where(t.run_id.in_(runs), ~exists().where(p.token_id == t.token_id))
        .cte("token_paths", recursive=True)
    )
    return roots.union_all(
        select(t.token_id, t.row_id, roots.c.path + "/" + cast(p.ordinal, Text))
        .select_from(roots)
        .join(token_parents_table, p.parent_token_id == roots.c.token_id)
        .join(tokens_table, t.token_id == p.token_id)
        .where(t.row_id == roots.c.row_id, or_(t.join_group_id.is_(None), p.ordinal == 0))
    )


def _with_collector_outputs(query: Select[Any]) -> Select[Any]:
    """Attach release children to the flush on the opener, never to individual holds."""
    s, n = node_states_table.c, nodes_table.c
    opened = group_records_table.alias("opened")
    released = group_records_table.alias("released")
    child = tokens_table.alias("child")
    p = token_parents_table.c
    holds = node_states_table.alias("holds")
    frame = token_lineage_frames_table.c
    arrivals = (
        select(func.count(func.distinct(holds.c.token_id)))
        .select_from(holds)
        .join(token_lineage_frames_table, frame.token_id == holds.c.token_id)
        .where(frame.run_id == s.run_id, frame.group_id == opened.c.group_id, holds.c.node_id == s.node_id)
        .correlate(node_states_table, opened)
        .scalar_subquery()
    )
    return (
        query.outerjoin(
            opened,
            and_(
                n.node_type == NodeType.COLLECTOR,
                s.status == NodeStateStatus.COMPLETED,
                opened.c.run_id == s.run_id,
                opened.c.opener_token_id == s.token_id,
                opened.c.closes_group_id.is_(None),
            ),
        )
        .outerjoin(released, and_(released.c.run_id == s.run_id, released.c.closes_group_id == opened.c.group_id))
        .outerjoin(token_parents_table, p.parent_token_id == released.c.opener_token_id)
        .outerjoin(child, child.c.token_id == p.token_id)
        .add_columns(
            released.c.member_count.label("output_count"),
            # Count once per flush, including a release with no children.
            case((and_(released.c.group_id.is_not(None), or_(p.ordinal == 0, p.ordinal.is_(None))), arrivals)).label("arrivals"),
            p.ordinal.label("child_index"),
            child.c.token_id.label("child_id"),
            child.c.token_data_ref,
        )
    )


def _results(snapshot: ReadSnapshot, runs: tuple[str, str]) -> Select[Any]:
    s, n, t, r = node_states_table.c, nodes_table.c, tokens_table.c, rows_table.c
    kinds = {
        NodeType(row.node_type)
        for row in snapshot.select_all(select(n.node_type).distinct().where(n.run_id.in_(runs), n.determinism == Determinism.DETERMINISTIC))
    }
    # The common linear pipeline needs neither traversal nor a materialized path table.
    branched = snapshot.select_all(
        select(t.token_id).where(t.run_id.in_(runs), exists().where(token_parents_table.c.token_id == t.token_id)).limit(1)
    )
    paths = _token_paths(runs) if branched else None
    path = paths.c.path if paths is not None else literal("")
    position = (s.attempt - s.claim_first_attempt).label("position")
    key = (r.ingest_sequence, r.source_node_id, r.source_row_index, s.step_index, s.node_id, path.label("path"), position)
    query = (
        select(*key, s.run_id, s.state_id, n.node_type, s.status, s.output_hash)
        .select_from(node_states_table)
        .join(nodes_table, and_(n.run_id == s.run_id, n.node_id == s.node_id))
        .join(tokens_table, t.token_id == s.token_id)
        .join(rows_table, r.row_id == t.row_id)
        .where(
            s.run_id.in_(runs),
            n.determinism == Determinism.DETERMINISTIC,
            s.status.in_((NodeStateStatus.COMPLETED, NodeStateStatus.FAILED)),
            ~_superseded(),
        )
    )
    if paths is not None:
        query = query.outerjoin(paths, paths.c.token_id == s.token_id)
    # A transform can record a diversion even when its failed state has no output.
    e, route = edges_table.c, routing_events_table.c
    query = (
        query.outerjoin(routing_events_table, and_(route.run_id == s.run_id, route.state_id == s.state_id))
        .outerjoin(edges_table, e.edge_id == route.edge_id)
        .add_columns(route.ordinal.label("route_index"), route.mode, e.label, e.to_node_id)
    )
    if NodeType.COALESCE in kinds:
        m, effect = coalesce_effect_members_table.c, coalesce_effects_table.c
        query = (
            query.outerjoin(coalesce_effect_members_table, m.parent_state_id == s.state_id)
            .outerjoin(coalesce_effects_table, effect.effect_id == m.effect_id)
            .add_columns(m.ordinal.label("parent_index"), effect.result_token_id, effect.expected_token_data_ref)
        )
    if NodeType.AGGREGATION in kinds:
        a, member = aggregation_results_table.c, aggregation_result_members_table.c
        token, row = tokens_table.alias("member_token"), rows_table.alias("member_row")
        query = (
            query.outerjoin(aggregation_results_table, a.aggregation_state_id == s.state_id)
            .outerjoin(aggregation_result_members_table, member.batch_id == a.batch_id)
            .outerjoin(token, token.c.token_id == member.token_id)
            .outerjoin(row, row.c.row_id == token.c.row_id)
            .add_columns(member.ordinal.label("member_index"), member.action, row.c.ingest_sequence.label("member_row"))
        )
        # Expanded siblings can share the same source row within a batch.
        if paths is not None:
            member_paths = paths.alias("member_paths")
            query = query.outerjoin(member_paths, member_paths.c.token_id == member.token_id).add_columns(
                member_paths.c.path.label("member_path")
            )
        else:
            query = query.add_columns(literal("").label("member_path"))
    if NodeType.COLLECTOR in kinds:
        query = _with_collector_outputs(query)
    return query


def _collector_result(first: Row[Any], rows: Iterator[Row[Any]]) -> str:
    """Check the local ID-bearing receipt, then compare just the ordered content.

    Stream the canonical collector_flush_summary fields in JCS key order.
    A release can contain more outputs than one cursor partition.
    """
    recorded = sha256(b'{"member_count":' + canonical_json(first.arrivals).encode() + b',"ordered_outputs":[')
    comparable = recorded.copy()
    count = 0
    for row in rows:
        if row.child_id is None:
            continue
        if row.child_index != count or row.token_data_ref is None:
            raise AuditIntegrityError("Invalid collector release order or missing child payload")
        if count:
            recorded.update(b",")
            comparable.update(b",")
        recorded.update(canonical_json((row.child_id, row.token_data_ref)).encode())
        comparable.update(canonical_json(row.token_data_ref).encode())
        count += 1
    suffix = b'],"released_count":' + canonical_json(count).encode() + b"}"
    recorded.update(suffix)
    comparable.update(suffix)
    if first.output_count != count or recorded.hexdigest() != first.output_hash:
        raise AuditIntegrityError(f"Collector state {first.state_id} disagrees with its release")
    return comparable.hexdigest()


def _output(first: Row[Any], rest: Iterator[Row[Any]]) -> str | None:
    output: str | None = first.output_hash
    if first.status == NodeStateStatus.COMPLETED and output is None:
        raise AuditIntegrityError(f"Completed state {first.state_id} has no output hash")
    if first.node_type == NodeType.COALESCE and first.result_token_id is not None:
        if output != stable_hash({"merged_into": first.result_token_id}):
            raise AuditIntegrityError(f"Coalesce state {first.state_id} disagrees with its merge")
        return stable_hash((first.parent_index, first.expected_token_data_ref))
    if first.node_type == NodeType.COLLECTOR and first.output_count is not None:
        return _collector_result(first, chain((first,), rest))
    batch = first.node_type == NodeType.AGGREGATION and first.member_index is not None
    if first.route_index is not None or batch:
        digest = sha256(canonical_json(output).encode())
        for item in chain((first,), rest):
            if item.route_index is not None:
                digest.update(canonical_json((item.route_index, item.mode, item.label, item.to_node_id)).encode())
            if batch:
                digest.update(canonical_json((item.member_index, item.member_row, item.member_path, item.action)).encode())
        return digest.hexdigest()
    return output


def _state_result(evidence: Iterator[Row[Any]]) -> tuple[str, tuple[str, str | None]]:
    state = next(evidence)
    return state.run_id, (state.status, _output(state, evidence))


def assert_deterministic_results(snapshot: ReadSnapshot, source_run_id: str, current_run_id: str) -> None:
    """Compare both directions in run order, retaining at most one pair across pages."""
    differences = 0
    first_difference = ""
    key = attrgetter("ingest_sequence", "source_node_id", "source_row_index", "step_index", "node_id", "path", "position")
    evidence_rows = _results(snapshot, (source_run_id, current_run_id)).subquery()
    columns = evidence_rows.c
    # A single outer ordering keeps all evidence for one attempt adjacent,
    # even when its routes, batch or release span several cursor partitions.
    ordinals = [columns[name] for name in ("route_index", "member_index", "child_index") if name in columns]
    query = select(evidence_rows).order_by(*key(columns), columns.run_id, columns.state_id, *ordinals)
    with snapshot.stream_partitions(query, _PAGE) as pages:
        for identity, pair in groupby(chain.from_iterable(pages), key):
            _, source, index, step, node, path, position = identity
            if path is None:
                raise AuditIntegrityError(f"Disconnected token lineage at step {step} of row {index}")
            results: dict[str, tuple[str, str | None]] = {}
            for _, evidence in groupby(pair, attrgetter("state_id")):
                run_id, result = _state_result(evidence)
                if run_id in results:
                    raise AuditIntegrityError(f"Ambiguous deterministic state at step {step} of row {index}")
                results[run_id] = result
            if len(results) != 2 or results[source_run_id] != results[current_run_id]:
                differences += 1
                if differences == 1:
                    first_difference = f"step {step} ({node}), source {source} row {index}, attempt {position + 1}"
                    if path:
                        first_difference += f", member {path}"
    if differences:
        unit = "difference" if differences == 1 else "differences"
        raise VerificationMismatchError(
            f"Verify deterministic step results: {differences} {unit}. First at {first_difference}. "
            "Only steps declared DETERMINISTIC are compared for status and output."
        )
