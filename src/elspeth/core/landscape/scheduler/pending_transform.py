"""Corroborate pending transform failures on the scheduler's locked connection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import Connection, and_, select

from elspeth.contracts import NodeStateStatus, NodeType, RoutingMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.pending_decision import PendingDecisionKind
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.canonical import stable_hash
from elspeth.core.index_use import checked_only
from elspeth.core.landscape.batch_lineage import recorded_failure_verdict_condition
from elspeth.core.landscape.data_flow.serialization import read_node_error, read_transform_verdict
from elspeth.core.landscape.execution.node_states import NodeStateRepository
from elspeth.core.landscape.scheduler.payload_codec import deserialize_row_payload
from elspeth.core.landscape.scheduler.pending_routing import pending_producer_states
from elspeth.core.landscape.schema import (
    batch_members_table,
    batches_table,
    tokens_table,
    transform_errors_table,
)


def check_divert_reason(*, text: str, payload_mode: str, reason_hash: str | None, reason_ref: str | None, owner: str) -> None:
    """Only an audit-only writer may have stored the digest without a payload."""
    if payload_mode not in (PayloadRunMode.AUDIT_ONLY, PayloadRunMode.RUNNABLE):
        raise AuditIntegrityError(f"{owner} has invalid DIVERT payload mode")
    digest = sha256(text.encode("utf-8")).hexdigest()
    hash_only = payload_mode == PayloadRunMode.AUDIT_ONLY and reason_ref is None
    if reason_hash != digest or (not hash_only and reason_ref != digest):
        raise AuditIntegrityError(f"{owner} has inconsistent DIVERT reason evidence")


@dataclass(frozen=True, slots=True)
class _Producer:
    kind: PendingDecisionKind
    node_id: str
    token_id: str
    text: str
    destination: str
    # Only a single transform's state hashes the individual failed row.
    row_hash: str | None

    def check_item(self, item: TokenWorkItem, row_id: str) -> None:
        if row_id != item.row_id or self.destination != item.pending_sink_name or self.text != item.pending_error_message:
            raise AuditIntegrityError("Pending transform handoff disagrees with its recorded error")


def _row_producers(conn: Connection, run_id: str, rows: dict[str, TokenWorkItem], states: dict[str, _Producer]) -> None:
    errors, tokens = transform_errors_table.c, tokens_table.c
    query = (
        select(
            errors.error_id,
            errors.token_id,
            errors.transform_id,
            errors.error_details_json,
            errors.destination,
            errors.row_hash,
            tokens.row_id,
        )
        .select_from(transform_errors_table)
        .join(tokens_table, and_(tokens.token_id == errors.token_id, tokens.run_id == errors.run_id))
        .where(checked_only(errors.run_id == run_id), errors.error_id.in_(tuple(rows)))
    )
    for row in conn.execute(query):
        item = rows.pop(row.error_id)
        ref = item.pending_decision
        if ref is None or ref.state_id is None or ref.state_id in states or row.token_id != item.token_id:
            raise AuditIntegrityError("Invalid pending transform attempt identity")
        producer = _Producer(ref.kind, row.transform_id, row.token_id, row.error_details_json, row.destination, row.row_hash)
        producer.check_item(item, row.row_id)
        # Both returned errors and converted exceptions divert the unchanged input.
        if row.row_hash != stable_hash(deserialize_row_payload(item.row_payload_json).to_dict()):
            raise AuditIntegrityError("Pending transform payload differs from its failed row")
        states[ref.state_id] = producer
    if rows:
        raise AuditIntegrityError("Missing pending transform error")


def _batch_producers(conn: Connection, run_id: str, batches: dict[str, dict[str, TokenWorkItem]], states: dict[str, _Producer]) -> None:
    # A retry copies its ancestor's members. Only the final failed batch owns
    # their verdict. Isolate the correlated predicate from the member join.
    b = batches_table.c
    failed = (
        select(b.batch_id, b.run_id, b.aggregation_node_id, b.aggregation_state_id)
        .where(checked_only(b.run_id == run_id), b.batch_id.in_(tuple(batches)), recorded_failure_verdict_condition())
        .subquery()
    )
    m, e, t = batch_members_table.c, transform_errors_table.c, tokens_table.c
    query = (
        select(
            failed.c.batch_id,
            failed.c.aggregation_node_id,
            failed.c.aggregation_state_id,
            m.ordinal,
            m.token_id,
            t.row_id,
            e.error_details_json,
            e.destination,
        )
        .select_from(failed)
        .join(batch_members_table, and_(m.run_id == failed.c.run_id, m.batch_id == failed.c.batch_id))
        .join(tokens_table, and_(checked_only(t.run_id == m.run_id), t.token_id == m.token_id))
        .outerjoin(
            transform_errors_table,
            and_(
                checked_only(e.run_id == m.run_id),
                e.token_id == m.token_id,
                checked_only(e.transform_id == failed.c.aggregation_node_id),
            ),
        )
        .order_by(failed.c.batch_id, m.ordinal)
    )
    # Validate all siblings, including members outside this pending page.
    # Missing errors yield NULL, duplicate errors repeat an ordinal.
    counts: dict[str, int] = {}
    for row in conn.execute(query):
        ordinal = counts.get(row.batch_id, 0)
        if row.ordinal != ordinal or type(row.error_details_json) is not str or row.aggregation_state_id is None:
            raise AuditIntegrityError("Incomplete pending batch verdict")
        counts[row.batch_id] = ordinal + 1
        if ordinal == 0:
            # AggregationExecutor opens the flush on its first buffered token.
            if row.aggregation_state_id in states:
                raise AuditIntegrityError("Ambiguous pending batch flush")
            states[row.aggregation_state_id] = _Producer(
                PendingDecisionKind.BATCH, row.aggregation_node_id, row.token_id, row.error_details_json, row.destination, None
            )
        producer = states[row.aggregation_state_id]
        if row.error_details_json != producer.text or row.destination != producer.destination:
            raise AuditIntegrityError("Divergent pending batch member decisions")
        pending = batches[row.batch_id]
        if row.token_id in pending:
            producer.check_item(pending.pop(row.token_id), row.row_id)
    if any(batches.values()):
        raise AuditIntegrityError("Missing pending failed batch or member")


def _check_converted_exception(text: str) -> None:
    """The guard writes an ExecutionError before the processor converts the exception."""
    error = read_node_error(text)
    if (
        not {"exception", "type"} <= error.keys() <= {"exception", "type", "phase", "context"}
        or type(error["exception"]) is not str
        or not error["exception"]
        or type(error["type"]) is not str
        or not error["type"]
        or ("phase" in error and error["phase"] not in ("transform_execution", "retry_pre_attempt_shutdown"))
        or ("context" in error and type(error["context"]) is not dict)
    ):
        raise AuditIntegrityError("Invalid pending transform exception state")


def validate_pending_transforms(
    conn: Connection, items: Sequence[TokenWorkItem], sink_ids: Mapping[str, str], edge_ids: Mapping[tuple[str, str], str]
) -> None:
    """Check one run's pending page against the exact row attempts and batch flushes."""
    if not items:
        return
    run_id = items[0].run_id
    rows: dict[str, TokenWorkItem] = {}
    batches: dict[str, dict[str, TokenWorkItem]] = {}
    for item in items:
        ref = item.pending_decision
        if item.run_id != run_id or ref is None:
            raise AuditIntegrityError("Invalid pending transform decision scope")
        if ref.kind in (PendingDecisionKind.TRANSFORM_ERROR, PendingDecisionKind.TRANSFORM_EXCEPTION) and ref.reference_id not in rows:
            rows[ref.reference_id] = item
        elif ref.kind is PendingDecisionKind.BATCH:
            pending = batches.setdefault(ref.reference_id, {})
            if item.token_id in pending:
                raise AuditIntegrityError("Duplicate pending batch member")
            pending[item.token_id] = item
        else:
            raise AuditIntegrityError("Unexpected or duplicate pending transform decision")

    states: dict[str, _Producer] = {}
    if rows:
        _row_producers(conn, run_id, rows, states)
    if batches:
        _batch_producers(conn, run_id, batches, states)

    # The scheduler's attempt counts leases. The referenced node visit must
    # itself be the final attempt for that token at that node.
    attempts = pending_producer_states(conn, run_id, tuple(states))
    if states.keys() != attempts.keys():
        raise AuditIntegrityError("Missing pending transform attempt or DIVERT")
    for state_id, producer in states.items():
        row = attempts[state_id]
        if (
            row.node_id != producer.node_id
            or row.token_id != producer.token_id
            or row.status != NodeStateStatus.FAILED
            or row.attempt < 0
            or row.output_hash is not None
            or row.success_reason_json is not None
        ):
            raise AuditIntegrityError("Mismatched pending transform attempt")
        group_id = NodeStateRepository._default_routing_group_id(state_id)
        edge = (row.node_id, row.edge_label)
        if (
            row.mode != RoutingMode.DIVERT
            or row.ordinal != 0
            or row.routing_group_id != group_id
            or row.event_id != NodeStateRepository._default_routing_event_id(group_id, 0)
            or row.routed_edge != row.edge_id
            or not row.edge_label.startswith("__error_")
            or not row.edge_label.endswith("__")
            or edge not in edge_ids
            or edge_ids[edge] != row.edge_id
            or producer.destination not in sink_ids
            or sink_ids[producer.destination] != row.to_node_id
        ):
            raise AuditIntegrityError("Pending transform DIVERT does not match the registered error route")
        read_transform_verdict(producer.text)
        if producer.kind is PendingDecisionKind.BATCH:
            if row.node_type != NodeType.AGGREGATION or row.error_json != producer.text:
                raise AuditIntegrityError("Pending batch disagrees with its failed flush")
        else:
            if row.node_type != NodeType.TRANSFORM or row.input_hash != producer.row_hash:
                raise AuditIntegrityError("Pending transform disagrees with its failed input")
            if producer.kind is PendingDecisionKind.TRANSFORM_EXCEPTION:
                _check_converted_exception(row.error_json)
            elif row.error_json != producer.text:
                raise AuditIntegrityError("Pending transform disagrees with its returned verdict")
        check_divert_reason(
            text=producer.text,
            payload_mode=row.payload_mode,
            reason_hash=row.reason_hash,
            reason_ref=row.reason_ref,
            owner="Pending transform",
        )
