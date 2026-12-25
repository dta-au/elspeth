"""Check gate, quarantine and expansion decisions before a pending sink claim."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import Connection, Row, and_, select

from elspeth.contracts.enums import NodeStateStatus, NodeType, RoutingMode, error_edge_label
from elspeth.contracts.errors import AuditIntegrityError, ExecutionError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.recorded_error import decode_recorded_json, read_node_error
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.index_use import checked_only
from elspeth.core.landscape.data_flow.serialization import canonical_or_recorded_hash
from elspeth.core.landscape.execution.node_states import NodeStateRepository
from elspeth.core.landscape.scheduler.payload_codec import deserialize_row_payload
from elspeth.core.landscape.schema import (
    edges_table,
    group_records_table,
    node_states_table,
    nodes_table,
    routing_events_table,
    rows_table,
    runs_table,
    tokens_table,
)


def pending_producer_states(conn: Connection, run_id: str, state_ids: Sequence[str]) -> dict[str, Row[Any]]:
    """Read the complete decision for each state, including competing routes."""
    s, n, t = node_states_table.c, nodes_table.c, tokens_table.c
    r, e, route = rows_table.c, edges_table.c, routing_events_table.c
    sink = nodes_table.alias("destination")
    later = node_states_table.alias("later")
    superseded = select(later.c.state_id).where(
        later.c.run_id == s.run_id, later.c.token_id == s.token_id, later.c.node_id == s.node_id, later.c.attempt > s.attempt
    )
    groups = group_records_table.c
    opened = select(groups.group_id).where(groups.run_id == s.run_id, groups.opener_token_id == s.token_id)
    query = (
        select(
            s.state_id,
            s.node_id,
            s.token_id,
            s.step_index,
            s.attempt,
            s.status,
            s.input_hash,
            s.output_hash,
            s.error_json,
            s.success_reason_json,
            n.node_type,
            n.plugin_name,
            n.config_json,
            n.config_hash,
            t.row_id,
            r.source_node_id,
            r.source_data_hash,
            runs_table.c.payload_mode,
            e.edge_id,
            e.label.label("edge_label"),
            e.to_node_id,
            route.event_id,
            route.routing_group_id,
            route.edge_id.label("routed_edge"),
            route.mode,
            route.ordinal,
            route.reason_hash,
            route.reason_ref,
            opened.exists().label("opened_group"),
        )
        .select_from(node_states_table)
        .join(runs_table, runs_table.c.run_id == s.run_id)
        .join(nodes_table, and_(n.node_id == s.node_id, n.run_id == s.run_id))
        .join(tokens_table, and_(t.token_id == s.token_id, t.run_id == s.run_id))
        .join(rows_table, and_(r.row_id == t.row_id, r.run_id == s.run_id))
        .join(edges_table, and_(e.run_id == s.run_id, e.from_node_id == s.node_id, e.default_mode == RoutingMode.DIVERT))
        .join(sink, and_(sink.c.run_id == s.run_id, sink.c.node_id == e.to_node_id, sink.c.node_type == NodeType.SINK))
        .outerjoin(routing_events_table, and_(route.state_id == s.state_id, route.run_id == s.run_id))
        .where(checked_only(s.run_id == run_id), s.state_id.in_(state_ids), s.completed_at.is_not(None), ~superseded.exists())
    )
    states: dict[str, Row[Any]] = {}
    for row in conn.execute(query):
        if row.state_id in states:
            raise AuditIntegrityError("Ambiguous pending sink route or DIVERT edge")
        states[row.state_id] = row
    return states


def _gate_digest(row: Row[Any], item: TokenWorkItem, message: str) -> str:
    config = decode_recorded_json(row.config_json)
    prefix = "config_gate:"
    if (
        row.node_type != NodeType.GATE
        or not row.plugin_name.startswith(prefix)
        or row.edge_label != error_edge_label(row.plugin_name.removeprefix(prefix))
        or "condition" not in config
        or type(config["condition"]) is not str
        or "on_error" not in config
        or config["on_error"] != item.pending_sink_name
        or stable_hash(config) != row.config_hash
    ):
        raise AuditIntegrityError("Pending gate DIVERT differs from the registered gate")
    return stable_hash({"condition": config["condition"], "error_type": "ExpressionEvaluationError", "error": message})


def _check_decision(row: Row[Any], item: TokenWorkItem, decision: PendingDecisionRef, source_reason_hashes: Mapping[str, str]) -> None:
    source = decision.kind is PendingDecisionKind.SOURCE_QUARANTINE
    data = deserialize_row_payload(item.row_payload_json).to_dict()
    digest = canonical_or_recorded_hash(data) if source else stable_hash(data)
    if row.token_id != item.token_id or row.row_id != item.row_id or row.input_hash != digest or row.attempt < 0:
        raise AuditIntegrityError("Pending sink item differs from the producer input")
    if decision.kind is PendingDecisionKind.EXPANSION_REFUSAL:
        # The opener succeeded. The engine refused the width before minting
        # children. The original park, not a failed state, binds the message.
        if (
            row.node_type != NodeType.TRANSFORM
            or row.status != NodeStateStatus.COMPLETED
            or row.output_hash is None
            or row.error_json is not None
            or row.event_id is not None
            or row.opened_group
            or not row.edge_label.startswith("__error_")
            or not row.edge_label.endswith("__")
        ):
            raise AuditIntegrityError("Pending expansion refusal lacks its successful opener")
        return

    message = item.pending_error_message
    group_id = NodeStateRepository._default_routing_group_id(row.state_id)
    if (
        not message
        or row.status != NodeStateStatus.FAILED
        or row.output_hash is not None
        or row.success_reason_json is not None
        or row.event_id != decision.reference_id
        or row.mode != RoutingMode.DIVERT
        or row.routed_edge != row.edge_id
        or row.ordinal != 0
        or row.routing_group_id != group_id
        or row.event_id != NodeStateRepository._default_routing_event_id(group_id, 0)
    ):
        raise AuditIntegrityError("Pending failure lacks its original DIVERT event")
    expected = ExecutionError(exception=message, exception_type="ValidationError" if source else "ExpressionEvaluationError").to_dict()
    if read_node_error(row.error_json) != expected or row.error_json != canonical_json(expected):
        raise AuditIntegrityError("Pending DIVERT message differs from the failed state")
    if source:
        if (
            row.node_type != NodeType.SOURCE
            or row.source_node_id != row.node_id
            or row.source_data_hash != digest
            or row.step_index != 0
            or row.attempt != 0
            or row.edge_label != "__quarantine__"
            or item.work_item_id not in source_reason_hashes
        ):
            raise AuditIntegrityError("Pending quarantine lacks the original source decision")
        # The original envelope can contain substitutions lost from the sanitized row.
        reason_hash = source_reason_hashes[item.work_item_id]
    else:
        reason_hash = _gate_digest(row, item, message)
    hash_only = row.payload_mode == PayloadRunMode.AUDIT_ONLY and row.reason_ref is None
    if (
        row.payload_mode not in (PayloadRunMode.RUNNABLE, PayloadRunMode.AUDIT_ONLY)
        or row.reason_hash != reason_hash
        or (not hash_only and row.reason_ref != reason_hash)
    ):
        raise AuditIntegrityError("Pending DIVERT reason does not match its original digest and reference")


def validate_pending_routes(
    conn: Connection,
    items: Sequence[TokenWorkItem],
    source_reason_hashes: Mapping[str, str],
    sink_ids: Mapping[str, str],
    edge_ids: Mapping[tuple[str, str], str],
) -> None:
    """Validate one bounded run cohort after the original park witness has been checked."""
    if not items:
        return
    run_id = items[0].run_id
    decisions: list[tuple[TokenWorkItem, PendingDecisionRef]] = []
    event_ids: list[str] = []
    for item in items:
        decision = item.pending_decision
        if decision is None or item.run_id != run_id:
            raise AuditIntegrityError("Missing or foreign pending routing decision")
        if decision.kind in (PendingDecisionKind.GATE_DIVERT, PendingDecisionKind.SOURCE_QUARANTINE):
            event_ids.append(decision.reference_id)
        elif decision.kind is not PendingDecisionKind.EXPANSION_REFUSAL:
            raise AuditIntegrityError("Unexpected pending routing decision")
        decisions.append((item, decision))
    events = routing_events_table.c
    event_states: dict[str, str] = {}
    if event_ids:
        query = select(events.event_id, events.state_id).where(events.run_id == run_id, events.event_id.in_(event_ids))
        event_states = {row.event_id: row.state_id for row in conn.execute(query)}
        if len(event_states) != len(event_ids):
            raise AuditIntegrityError("Missing or repeated pending DIVERT event")
    state_ids = [
        ref.reference_id if ref.kind is PendingDecisionKind.EXPANSION_REFUSAL else event_states[ref.reference_id] for _, ref in decisions
    ]
    states = pending_producer_states(conn, run_id, state_ids)
    if len(states) != len(items):
        raise AuditIntegrityError("Missing or repeated pending sink producer state")
    for state_id, (item, decision) in zip(state_ids, decisions, strict=True):
        row = states[state_id]
        sink = item.pending_sink_name
        edge = (row.node_id, row.edge_label)
        if (
            sink is None
            or sink not in sink_ids
            or sink_ids[sink] != row.to_node_id
            or edge not in edge_ids
            or edge_ids[edge] != row.edge_id
        ):
            raise AuditIntegrityError("Pending sink destination or edge differs from the registered graph")
        _check_decision(row, item, decision, source_reason_hashes)
