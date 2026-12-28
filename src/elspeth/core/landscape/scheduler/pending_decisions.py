"""Reconcile durable pending deliveries against their original park and producer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import batched

from sqlalchemy import Connection, select

from elspeth.contracts.enums import TerminalOutcome
from elspeth.contracts.error_hash import compute_error_hash
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json_loads, is_lower_sha256_hex
from elspeth.contracts.identity import lineage_path_to_json
from elspeth.contracts.pending_decision import PendingDecisionKind, pending_decision_context
from elspeth.contracts.scheduler import SchedulerEvent, SchedulerEventType, TokenWorkItem, TokenWorkStatus
from elspeth.core.landscape.model_loaders import SchedulerEventLoader
from elspeth.core.landscape.scheduler.events import scheduler_event_id
from elspeth.core.landscape.scheduler.payloads import _Envelope
from elspeth.core.landscape.scheduler.pending_routing import validate_pending_routes
from elspeth.core.landscape.scheduler.pending_transform import validate_pending_transforms
from elspeth.core.landscape.schema import scheduler_events_table


def _park_events(conn: Connection, run_id: str, items: Sequence[TokenWorkItem]) -> dict[str, SchedulerEvent]:
    events = scheduler_events_table.c
    query = select(scheduler_events_table).where(
        events.run_id == run_id,
        events.work_item_id.in_([item.work_item_id for item in items]),
        events.event_type == SchedulerEventType.MARK_PENDING_SINK.value,
    )
    loader = SchedulerEventLoader()
    original: dict[str, SchedulerEvent] = {}
    for row in conn.execute(query):
        try:
            event = loader.load(row)
        except (TypeError, ValueError) as exc:
            raise AuditIntegrityError("Malformed original pending sink event") from exc
        if event.work_item_id in original:
            raise AuditIntegrityError("Ambiguous original pending sink event")
        original[event.work_item_id] = event
    if len(original) != len(items):
        raise AuditIntegrityError("Missing original pending sink event")
    return original


def _check_park(event: SchedulerEvent, item: TokenWorkItem) -> str | None:
    """Even a purported success must still agree with the original journal."""
    image = _Envelope(
        item.run_id,
        item.token_id,
        item.row_id,
        item.node_id,
        item.step_index,
        item.row_payload_json,
        item.attempt,
        item.on_success_sink,
        (
            item.ingest_sequence,
            item.join_group_id,
            lineage_path_to_json(item.lineage_path),
            item.coalesce_node_id,
            item.coalesce_name,
            item.row_union_name,
            item.collector_name,
        ),
        item.pending_sink_name,
    )
    if (
        event.run_id != item.run_id
        or event.token_id != item.token_id
        or event.node_id != item.node_id
        or event.to_status is not TokenWorkStatus.PENDING_SINK
        or event.to_attempt != item.attempt
        or type(event.context_json) is not str
        or event.event_id != scheduler_event_id(event, event.context_json, image.prefix)
    ):
        raise AuditIntegrityError("Original pending sink event differs from its work item or identity")
    try:
        context = canonical_json_loads(event.context_json)
    except (ValueError, RecursionError, OverflowError):
        raise AuditIntegrityError("Invalid pending sink event context") from None
    if type(context) is not dict:
        raise AuditIntegrityError("Invalid pending sink event context")
    decision = item.pending_decision
    if item.pending_outcome == TerminalOutcome.SUCCESS:
        if decision is not None or "pending_decision_sha256" in context or "source_reason_hash" in context:
            raise AuditIntegrityError("A pending failure cannot be replayed as a success")
        return None
    if decision is None or item.pending_error_message is None or "pending_decision_sha256" not in context:
        raise AuditIntegrityError("Missing original pending sink decision")
    expected = pending_decision_context(
        None,
        pending_decision=decision,
        sink_name=item.pending_sink_name,
        outcome=item.pending_outcome,
        path=item.pending_path,
        error_hash=item.pending_error_hash,
        error_message=item.pending_error_message,
    )
    if expected is None or context["pending_decision_sha256"] != expected["pending_decision_sha256"]:
        raise AuditIntegrityError("Pending sink evidence differs from the original decision")
    # Preserve the hash the producer wrote, including the original type domain
    # for an empty message. Never derive attribution from ResumedPendingSink.
    source = decision.kind is PendingDecisionKind.SOURCE_QUARANTINE
    error_type = None if source else "ExpressionEvaluationError" if decision.kind is PendingDecisionKind.GATE_DIVERT else "TransformError"
    if compute_error_hash(item.pending_error_message, exception_type=error_type) != item.pending_error_hash:
        raise AuditIntegrityError("Pending sink pending_error_hash differs from the original message")
    if source:
        if "source_reason_hash" not in context or not is_lower_sha256_hex(context["source_reason_hash"]):
            raise AuditIntegrityError("Missing source quarantine decision digest")
        return context["source_reason_hash"]
    if "source_reason_hash" in context:
        raise AuditIntegrityError("Unexpected source quarantine decision digest")
    return None


def validate_pending_decisions(
    conn: Connection,
    items: Sequence[TokenWorkItem],
    *,
    sink_ids: Mapping[str, str] | None,
    edge_ids: Mapping[tuple[str, str], str] | None,
) -> None:
    """Check locked items in bounded sets before a claim or terminal repair."""
    for page in batched(items, 250, strict=False):
        events = _park_events(conn, page[0].run_id, page)
        transforms: list[TokenWorkItem] = []
        routes: list[TokenWorkItem] = []
        source_hashes: dict[str, str] = {}
        for item in page:
            source_hash = _check_park(events[item.work_item_id], item)
            decision = item.pending_decision
            if decision is None:
                continue
            if decision.kind in (PendingDecisionKind.TRANSFORM_ERROR, PendingDecisionKind.TRANSFORM_EXCEPTION, PendingDecisionKind.BATCH):
                transforms.append(item)
            else:
                routes.append(item)
                if source_hash is not None:
                    source_hashes[item.work_item_id] = source_hash
        if not transforms and not routes:
            continue
        if sink_ids is None or edge_ids is None:
            raise AuditIntegrityError("Missing registered graph for a pending error delivery")
        validate_pending_transforms(conn, transforms, sink_ids, edge_ids)
        validate_pending_routes(conn, routes, source_hashes, sink_ids, edge_ids)
