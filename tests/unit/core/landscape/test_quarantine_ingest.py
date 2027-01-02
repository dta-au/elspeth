"""The fenced source-quarantine ingest records a rejected row's whole audit record in ONE transaction.

QR-1 (DESIGN-QR, lane 5887): no sink-bound token exists only in memory. A row the
source rejects gets its ``rows`` + ``tokens`` record, the step-0 FAILED source
state, the DIVERT routing event on ``__quarantine__`` and a durable PENDING_SINK
handoff to its quarantine sink — together or not at all — so a resume re-drives
the parked item through the ordinary pending-sink drain and never re-derives the
rejected row through the source schema. Every case here runs against a real
Landscape through the production composition (``engine.tokens.ingest_source_quarantine``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import Table, delete, insert, select, update
from sqlalchemy import event as sqlalchemy_event

from elspeth.contracts import NodeType, RoutingMode
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import NodeStateStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, ExecutionError, RunLeadershipLostError, SourceQuarantineReason
from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.scheduler import BarrierEmission, SchedulerEventType, SourceIngestSpec, TokenWorkStatus
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.types import NodeID
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    node_states_table,
    pending_sink_bundle_clause,
    routing_events_table,
    rows_table,
    scheduler_events_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.quarantine_storable import storable_quarantine_row
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.tokens import ingest_source_quarantine, quarantine_pipeline_row
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db, recorded_read_ordinal

_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})
_TABLES = (rows_table, tokens_table, node_states_table, routing_events_table, token_work_items_table, scheduler_events_table)
_ERROR = "id: [int_parsing]"


@dataclass(frozen=True)
class _Harness:
    db: LandscapeDB
    factory: RecorderFactory
    leader: CoordinationToken
    edge_id: str


@pytest.fixture
def harness() -> Iterator[_Harness]:
    db = make_landscape_db()
    factory = make_factory(db)
    run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
    leader = leader_token_for(db, run.run_id)
    for node_id, node_type in (("source", NodeType.SOURCE), ("sink_bad", NodeType.SINK)):
        factory.data_flow.register_node(node_id, node_type, "1.0", {}, node_id=node_id, schema_config=_SCHEMA, coordination_token=leader)
    edge = factory.data_flow.register_edge("source", "sink_bad", "__quarantine__", RoutingMode.DIVERT, coordination_token=leader)
    try:
        yield _Harness(db, factory, leader, edge.edge_id)
    finally:
        db.close()


def _ingest(h: _Harness, row: object, *, leader: CoordinationToken | None = None, error: str = _ERROR):
    prepared = storable_quarantine_row(row)
    return ingest_source_quarantine(
        scheduler=h.factory.scheduler,
        data_flow=h.factory.data_flow,
        execution=h.factory.execution,
        coordination_token=leader or h.leader,
        source_node_id=NodeID("source"),
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        row=prepared.value,
        substitutions=prepared.substitutions,
        validation_error_id=None,
        quarantine_sink="bad",
        quarantine_error=error,
        quarantine_edge_id=h.edge_id,
        terminal_step_index=2,
    )


def _snapshot(h: _Harness) -> dict[str, tuple[tuple[object, ...], ...]]:
    with h.db.read_only_connection() as conn:
        return {table.name: tuple(tuple(row) for row in conn.execute(select(table))) for table in _TABLES}


def test_one_transaction_records_row_token_failed_state_divert_and_parked_handoff(harness: _Harness) -> None:
    result = _ingest(harness, {"id": "abc"})

    assert (result.outcome, result.path, result.sink_name) == (TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE, "bad")
    assert result.scheduler_pending_sink is True
    assert result.authoritative_error_hash == compute_error_hash(_ERROR)
    token_id = result.token.token_id
    with harness.db.read_only_connection() as conn:
        (state,) = conn.execute(select(node_states_table).where(node_states_table.c.token_id == token_id)).mappings().all()
        (route,) = conn.execute(select(routing_events_table).where(routing_events_table.c.state_id == state["state_id"])).mappings().all()
        (item,) = conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == token_id)).mappings().all()
        (event,) = conn.execute(select(scheduler_events_table).where(scheduler_events_table.c.token_id == token_id)).mappings().all()
        bundle_complete = conn.execute(
            select(pending_sink_bundle_clause()).where(token_work_items_table.c.work_item_id == item["work_item_id"])
        ).scalar_one()
        outcomes = conn.execute(select(token_outcomes_table).where(token_outcomes_table.c.token_id == token_id)).all()
    assert (state["node_id"], state["step_index"], state["status"]) == ("source", 0, NodeStateStatus.FAILED.value)
    assert json.loads(state["error_json"]) == {"exception": _ERROR, "type": "ValidationError"}
    assert (route["edge_id"], route["mode"]) == (harness.edge_id, RoutingMode.DIVERT.value)
    assert (item["pending_decision_kind"], item["pending_decision_ref"], item["pending_decision_state_id"]) == (
        PendingDecisionKind.SOURCE_QUARANTINE.value,
        route["event_id"],
        None,
    )
    context = json.loads(event["context_json"])
    assert context["reason"] == "source_quarantine_ingest"
    assert is_lower_sha256_hex(context["pending_decision_sha256"])
    assert is_lower_sha256_hex(route["reason_hash"])
    assert context["source_reason_hash"] == route["reason_hash"]
    # Born parked on the node_id-NULL terminal lane, owner-attributed to the leader.
    assert item["status"] == TokenWorkStatus.PENDING_SINK.value
    assert item["node_id"] is None
    assert (item["pending_sink_name"], item["pending_outcome"], item["pending_path"]) == (
        "bad",
        TerminalOutcome.FAILURE.value,
        TerminalPath.QUARANTINED_AT_SOURCE.value,
    )
    assert (item["pending_error_hash"], item["pending_error_message"]) == (compute_error_hash(_ERROR), _ERROR)
    assert (item["lease_owner"], item["lease_expires_at"]) == (harness.leader.worker_id, None)
    assert bundle_complete
    assert (event["event_type"], event["from_status"], event["to_status"]) == (
        SchedulerEventType.MARK_PENDING_SINK.value,
        None,
        TokenWorkStatus.PENDING_SINK.value,
    )
    # The outcome is recorded after sink durability, never at ingest.
    assert outcomes == []


@pytest.mark.parametrize(
    ("row", "expected"),
    [({"x": float("nan")}, {"x": None}), (["not", "an", "object"], {"_raw": ["not", "an", "object"]}), (42, {"_raw": 42})],
    ids=["sanitised_non_finite_value", "list_row", "scalar_row"],
)
def test_parked_payload_round_trips_to_the_exact_live_audit_row(harness: _Harness, row: object, expected: dict[str, object]) -> None:
    """The resumed sink write rebuilds the SAME member row the live write would (effect reuse, M1).

    The router sanitises non-finite values before the ingest, so the parked
    payload is the sanitised row (NaN -> None), exactly as the live write sees it.
    """
    result = _ingest(harness, row)

    with harness.db.read_only_connection() as conn:
        payload = conn.execute(
            select(token_work_items_table.c.row_payload_json).where(token_work_items_table.c.token_id == result.token.token_id)
        ).scalar_one()
    restored = harness.factory.scheduler.deserialize_row_payload(payload)
    assert restored.to_dict() == expected == result.final_data.to_dict()
    assert restored.contract == result.final_data.contract


def test_non_canonical_rejected_data_is_recorded_through_the_quarantined_hash_fallback(harness: _Harness) -> None:
    """Kill mutant: ``quarantined=True`` -> ``False`` on the row insert.

    Supply a noncanonical integer directly to the fenced repository verb.
    The router replaces this value before calling the repository.
    """
    _ingest_through_the_repository_verb(harness, {"bad_data": 2**64}, leader=harness.leader)

    row = harness.factory.query.get_row("row-direct")
    assert row is not None
    assert row.source_data_hash is not None


def test_stale_leader_epoch_refuses_the_whole_ingest_with_no_mutation(harness: _Harness) -> None:
    before = _snapshot(harness)
    with pytest.raises(RunLeadershipLostError):
        _ingest(harness, {"id": "abc"}, leader=replace(harness.leader, leader_epoch=harness.leader.leader_epoch + 1))
    assert _snapshot(harness) == before


def _ingest_through_the_repository_verb(h: _Harness, raw_row: object, *, leader: CoordinationToken, fault: str | None = None) -> None:
    """Call the fenced repository verb itself with the arguments the composition builds."""
    row = quarantine_pipeline_row(raw_row)
    state_id = "state-direct"
    divert_event = h.factory.execution.node_states.prepare_routing_event_for_new_state(
        "state-other" if fault == "other_state" else state_id,
        h.edge_id,
        RoutingMode.DIVERT,
        SourceQuarantineReason(quarantine_error=_ERROR),
        coordination_token=leader,
        owner="test_quarantine_ingest",
    )
    reference_id = divert_event.event.event_id
    if fault == "other_event":
        reference_id = "another-divert"
    elif fault == "wrong_mode":
        divert_event = replace(divert_event, event=replace(divert_event.event, mode=RoutingMode.MOVE))
    elif fault == "missing_hash":
        divert_event = replace(divert_event, event=replace(divert_event.event, reason_hash=None))
    elif fault == "invalid_hash":
        divert_event = replace(divert_event, event=replace(divert_event.event, reason_hash="X" * 64))
    h.factory.scheduler.ingest_quarantine_row_with_pending_sink(
        coordination_token=leader,
        source=SourceIngestSpec(
            source_read_ordinal=recorded_read_ordinal(),
            source_node_id="source",
            row_index=0,
            data=row.to_dict(),
            source_row_index=0,
            ingest_sequence=0,
            row_id="row-direct",
            token_id="token-direct",
        ),
        data_flow=h.factory.data_flow,
        execution=h.factory.execution,
        validation_error_id=None,
        source_state_id=state_id,
        failure=ExecutionError(exception=_ERROR, exception_type="ValidationError"),
        divert_event=divert_event,
        pending_sink=BarrierEmission(
            token_id="token-other" if fault == "other_handoff" else "token-direct",
            row_payload_json=h.factory.scheduler.serialize_row_payload(row),
            sink_name="bad",
            outcome=TerminalOutcome.FAILURE.value,
            path=TerminalPath.QUARANTINED_AT_SOURCE.value,
            error_hash=compute_error_hash(_ERROR),
            error_message=_ERROR,
            pending_decision=PendingDecisionRef(PendingDecisionKind.SOURCE_QUARANTINE, reference_id),
            row_id="row-other" if fault == "other_handoff" else "row-direct",
            node_id=None,
            step_index=2,
            ingest_sequence=1 if fault == "other_handoff" else 0,
        ),
    )


@pytest.mark.parametrize(
    ("fault", "match"),
    [("other_handoff", "pending-sink image"), ("other_state", "DIVERT event does not belong")],
)
def test_quarantine_ingest_cannot_bind_a_rejection_to_another_row(harness: _Harness, fault: str, match: str) -> None:
    # Both the other scheduler cursor and the other source state resolve in this run.
    data = {"id": 1}
    harness.factory.data_flow.create_row_with_token(
        "source",
        1,
        data,
        row_id="row-other",
        token_id="token-other",
        source_row_index=1,
        ingest_sequence=1,
        coordination_token=harness.leader,
    )
    harness.factory.execution.record_completed_node_state(
        "token-other", "source", 0, data, data, 0, state_id="state-other", coordination_token=harness.leader
    )
    before = _snapshot(harness)
    with pytest.raises(AuditIntegrityError, match=match):
        _ingest_through_the_repository_verb(harness, {"id": "abc"}, leader=harness.leader, fault=fault)
    assert _snapshot(harness) == before

    _ingest_through_the_repository_verb(harness, {"id": "abc"}, leader=harness.leader)
    with harness.db.read_only_connection() as conn:
        assert conn.execute(select(token_work_items_table.c.token_id, token_work_items_table.c.row_id)).one() == (
            "token-direct",
            "row-direct",
        )
        assert conn.execute(select(routing_events_table.c.state_id)).scalar_one() == "state-direct"


@pytest.mark.parametrize("fault", ["other_event", "wrong_mode", "missing_hash", "invalid_hash"])
def test_quarantine_ingest_requires_the_original_divert_and_reason(harness: _Harness, fault: str) -> None:
    before = _snapshot(harness)
    with pytest.raises(AuditIntegrityError, match=r"source DIVERT event|DIVERT event requires a valid reason hash"):
        _ingest_through_the_repository_verb(harness, {"id": "abc"}, leader=harness.leader, fault=fault)
    assert _snapshot(harness) == before


def test_stale_leader_epoch_refuses_the_repository_verb_with_no_mutation(harness: _Harness) -> None:
    """F-10 retained evidence for ``ingest_quarantine_row_with_pending_sink``: the verb itself is fenced."""
    before = _snapshot(harness)
    with pytest.raises(RunLeadershipLostError):
        _ingest_through_the_repository_verb(
            harness, {"id": "abc"}, leader=replace(harness.leader, leader_epoch=harness.leader.leader_epoch + 1)
        )
    assert _snapshot(harness) == before
    # Control: the same arguments under the current leader ingest the row, so
    # the refusal above is the fence and not a malformed call.
    _ingest_through_the_repository_verb(harness, {"id": "abc"}, leader=harness.leader)
    with harness.db.read_only_connection() as conn:
        assert conn.execute(select(tokens_table.c.token_id)).scalars().all() == ["token-direct"]


@pytest.mark.parametrize(
    "statement_prefix",
    ["INSERT INTO NODE_STATES", "INSERT INTO ROUTING_EVENTS", "INSERT INTO TOKEN_WORK_ITEMS", "INSERT INTO SCHEDULER_EVENTS"],
)
def test_a_fault_anywhere_inside_the_ingest_leaves_nothing(harness: _Harness, statement_prefix: str) -> None:
    """W0a: no token without its FAILED state, routing event and handoff — one transaction (mutation M6)."""
    before = _snapshot(harness)

    def fail(_conn: object, _cursor: object, statement: str, _parameters: object, _context: object, _executemany: bool) -> None:
        if statement.lstrip().upper().startswith(statement_prefix):
            raise RuntimeError("injected quarantine-ingest fault")

    sqlalchemy_event.listen(harness.db.engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="injected quarantine-ingest fault"):
            _ingest(harness, {"id": "abc"})
    finally:
        sqlalchemy_event.remove(harness.db.engine, "before_cursor_execute", fail)
    assert _snapshot(harness) == before


def test_a_resuming_leader_claims_the_parked_quarantine_handoff(harness: _Harness) -> None:
    result = _ingest(harness, {"id": "abc"})

    claimed = harness.factory.scheduler.claim_pending_sink(
        coordination_token=harness.leader,
        lease_owner=harness.leader.worker_id,
        lease_seconds=60,
        sink_ids={"bad": "sink_bad"},
        edge_ids={("source", "__quarantine__"): harness.edge_id},
    )

    assert claimed is not None
    assert claimed.token_id == result.token.token_id
    assert (claimed.pending_path, claimed.pending_error_hash) == (TerminalPath.QUARANTINED_AT_SOURCE.value, compute_error_hash(_ERROR))


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("pending_error_hash", None),
        ("pending_error_message", None),
        ("join_group_id", "join-1"),
    ],
)
def test_bundle_predicate_refuses_an_incomplete_source_quarantine_bundle(harness: _Harness, column: str, value: object) -> None:
    """C1: the fifth arm admits the source-quarantine pair ONLY with its complete evidence."""
    result = _ingest(harness, {"id": "abc"})
    with harness.db.engine.begin() as conn:
        conn.execute(
            update(token_work_items_table).where(token_work_items_table.c.token_id == result.token.token_id).values({column: value})
        )
        complete = conn.execute(
            select(pending_sink_bundle_clause()).where(token_work_items_table.c.token_id == result.token.token_id)
        ).scalar_one()
    assert not complete


def _hold_rejected_row(h: _Harness) -> str:
    """The image a resume leaves when it dies after claiming a rejected row for its sink write."""
    token_id = _ingest(h, {"id": "abc"}).token.token_id
    claimed = h.factory.scheduler.claim_pending_sink(
        coordination_token=h.leader,
        lease_owner=h.leader.worker_id,
        lease_seconds=60,
        sink_ids={"bad": "sink_bad"},
        edge_ids={("source", "__quarantine__"): h.edge_id},
    )
    assert claimed is not None and (claimed.token_id, claimed.status) == (token_id, TokenWorkStatus.LEASED)
    return token_id


def _hold_accepted_row(h: _Harness) -> str:
    """The image of a worker that died while it processed a row its source accepted."""
    data = {"id": 1}
    h.factory.scheduler.ingest_row_with_initial_claim(
        coordination_token=h.leader,
        source=SourceIngestSpec(
            source_read_ordinal=recorded_read_ordinal(),
            source_node_id="source",
            row_index=1,
            data=data,
            source_row_index=1,
            ingest_sequence=1,
            row_id="row-accepted",
            token_id="token-accepted",
        ),
        data_flow=h.factory.data_flow,
        execution=h.factory.execution,
        node_id=None,
        step_index=1,
        row_payload_json=h.factory.scheduler.serialize_row_payload(quarantine_pipeline_row(data)),
        lease_owner=h.leader.worker_id,
        lease_seconds=60,
    )
    return "token-accepted"


def _reconcile(h: _Harness) -> int:
    return h.factory.execution.reconcile_source_completions_from_scheduler(coordination_token=h.leader)


def test_reconciliation_accepts_a_held_rejected_row_beside_an_accepted_one(harness: _Harness) -> None:
    _hold_rejected_row(harness)
    _hold_accepted_row(harness)
    before = _snapshot(harness)
    assert _reconcile(harness) == 0
    assert _snapshot(harness) == before


def test_reconciliation_refuses_a_completed_row_with_another_rows_ingest_sequence(harness: _Harness) -> None:
    _hold_rejected_row(harness)
    token_id = _hold_accepted_row(harness)
    assert _reconcile(harness) == 0
    with harness.db.engine.begin() as conn:
        held = token_work_items_table.c.token_id == token_id
        assert conn.execute(update(token_work_items_table).where(held).values(ingest_sequence=0)).rowcount == 1
    before = _snapshot(harness)
    with pytest.raises(AuditIntegrityError, match="scheduler/row ingest-sequence mismatch"):
        _reconcile(harness)
    assert _snapshot(harness) == before


_REJECTION_ERROR_JSON = canonical_json(ExecutionError(exception=_ERROR, exception_type="ValidationError").to_dict())
_OTHER_ERROR = "id: another message"


@pytest.mark.parametrize(
    ("table", "values", "match"),
    [
        # The item's own record of the rejection contradicts itself or the source state.
        (token_work_items_table, {"pending_error_hash": "0" * 16}, "contradicts itself"),
        (token_work_items_table, {"pending_error_message": _OTHER_ERROR}, "contradicts itself"),
        (token_work_items_table, {"node_id": "source"}, "contradicts itself"),
        (token_work_items_table, {"join_group_id": "join-1"}, "contradicts itself"),
        (tokens_table, {"step_in_pipeline": 3}, "contradicts itself"),
        (
            token_work_items_table,
            {"pending_error_message": _OTHER_ERROR, "pending_error_hash": compute_error_hash(_OTHER_ERROR)},
            "error_json",
        ),
        (token_work_items_table, {"pending_decision_ref": "another-divert"}, "routing_events"),
        # Another decision never explains a source that rejected the row.
        (
            token_work_items_table,
            {"pending_path": TerminalPath.ON_ERROR_ROUTED.value, "pending_decision_kind": PendingDecisionKind.GATE_DIVERT.value},
            "'status': \\('failed', 'completed'\\)",
        ),
        # The source state or its event contradicts the item.
        (node_states_table, {"error_json": _REJECTION_ERROR_JSON.replace("ValidationError", "OtherError")}, "error_json"),
        (node_states_table, {"input_hash": "0" * 64}, "input_hash"),
        (node_states_table, {"attempt": 1}, "attempt"),
        (node_states_table, {"duration_ms": 5.0}, "duration_ms"),
        (node_states_table, {"output_hash": "0" * 64}, "output_hash"),
        (node_states_table, {"step_index": 1}, "step_index"),
        (node_states_table, {"context_before_json": "{}"}, "context_before_json"),
        (node_states_table, {"context_after_json": "{}"}, "context_after_json"),
        (node_states_table, {"resume_checkpoint_id": "checkpoint-1"}, "resume_checkpoint_id"),
        (node_states_table, {"completed_at": datetime(2030, 1, 1, tzinfo=UTC)}, "completed_at"),
        (rows_table, {"source_data_hash": "0" * 64}, "input_hash"),
        (routing_events_table, {"mode": RoutingMode.MOVE.value}, "routing_events"),
    ],
    ids=[
        "item_hash",
        "item_message",
        "item_node",
        "item_join_group",
        "token_step",
        "item_message_and_hash",
        "item_decision",
        "item_gate_decision",
        "state_error",
        "state_input",
        "state_attempt",
        "state_duration",
        "state_output",
        "state_step",
        "state_context_before",
        "state_context_after",
        "state_checkpoint",
        "state_completed_at",
        "row_hash",
        "event_mode",
    ],
)
def test_reconciliation_refuses_a_rejected_row_whose_records_disagree(
    harness: _Harness, table: Table, values: dict[str, object], match: str
) -> None:
    _hold_rejected_row(harness)
    with harness.db.engine.begin() as conn:
        assert conn.execute(update(table).values(values)).rowcount == 1
    before = _snapshot(harness)
    with pytest.raises(AuditIntegrityError, match=match):
        _reconcile(harness)
    assert _snapshot(harness) == before


_MARKER = "marker-7f3a"
_MARKED_ERROR_JSON = canonical_json(ExecutionError(exception=f"id: {_MARKER}", exception_type="ValidationError").to_dict())


def _reported(text: str) -> str:
    encoded = text.encode()
    return f"<redacted bytes={len(encoded)} sha256={hashlib.sha256(encoded).hexdigest()}>"


def test_reconciliation_reports_the_size_and_digest_of_a_rejected_rows_error_text(harness: _Harness) -> None:
    _hold_rejected_row(harness)
    with harness.db.engine.begin() as conn:
        conn.execute(update(node_states_table).values(error_json=_MARKED_ERROR_JSON, attempt=1))
    with pytest.raises(AuditIntegrityError) as raised:
        _reconcile(harness)
    message = str(raised.value)
    assert f"'error_json': ('{_reported(_MARKED_ERROR_JSON)}', '{_reported(_REJECTION_ERROR_JSON)}')" in message
    assert "'attempt': (1, 0)" in message
    assert _MARKER not in message
    assert _ERROR not in message


def test_reconciliation_reports_the_size_and_digest_of_an_accepted_rows_free_text(harness: _Harness) -> None:
    state = node_states_table.c.token_id == _hold_accepted_row(harness)
    stored = {name: canonical_json({name: _MARKER}) for name in ("context_before_json", "context_after_json", "success_reason_json")}
    with harness.db.engine.begin() as conn:
        conn.execute(update(node_states_table).where(state).values(**stored))
    with pytest.raises(AuditIntegrityError) as raised:
        _reconcile(harness)
    message = str(raised.value)
    for name, text in stored.items():
        assert f"'{name}': ('{_reported(text)}', '<redacted none>')" in message
    assert _MARKER not in message

    failed = {"status": NodeStateStatus.FAILED.value, "output_hash": None, "error_json": _MARKED_ERROR_JSON, "success_reason_json": None}
    with harness.db.engine.begin() as conn:
        conn.execute(update(node_states_table).where(state).values(**failed))
    with pytest.raises(AuditIntegrityError) as raised:
        _reconcile(harness)
    message = str(raised.value)
    assert f"'error_json': ('{_reported(_MARKED_ERROR_JSON)}', '<redacted none>')" in message
    assert "'status': ('failed', 'completed')" in message
    assert _MARKER not in message


def test_reconciliation_refuses_a_rejected_row_its_source_state_calls_completed(harness: _Harness) -> None:
    _hold_rejected_row(harness)
    with harness.db.engine.begin() as conn:
        conn.execute(
            update(node_states_table).values(
                status=NodeStateStatus.COMPLETED.value, output_hash=node_states_table.c.input_hash, error_json=None
            )
        )
    with pytest.raises(AuditIntegrityError, match=r"'status': \('completed', 'failed'\)"):
        _reconcile(harness)


def test_reconciliation_never_recreates_the_source_state_of_a_rejected_row(harness: _Harness) -> None:
    _hold_rejected_row(harness)
    with harness.db.engine.begin() as conn:
        conn.execute(delete(routing_events_table))
        conn.execute(delete(node_states_table))
    with pytest.raises(AuditIntegrityError, match="found 0 step-0/source-node states"):
        _reconcile(harness)


def test_reconciliation_refuses_a_rejected_row_whose_token_has_a_parent(harness: _Harness) -> None:
    child, parent = _hold_rejected_row(harness), _hold_accepted_row(harness)
    with harness.db.engine.begin() as conn:
        run_id = conn.execute(select(tokens_table.c.run_id).where(tokens_table.c.token_id == child)).scalar_one()
        conn.execute(insert(token_parents_table).values(token_id=child, parent_token_id=parent, run_id=run_id, ordinal=0))
    with pytest.raises(AuditIntegrityError, match="contradicts itself"):
        _reconcile(harness)


def test_reconciliation_refuses_a_second_divert_event_of_a_rejected_row(harness: _Harness) -> None:
    _hold_rejected_row(harness)
    with harness.db.engine.begin() as conn:
        event = dict(conn.execute(select(routing_events_table)).mappings().one())
        conn.execute(insert(routing_events_table).values(**(event | {"event_id": "second", "ordinal": 1})))
    with pytest.raises(AuditIntegrityError, match="routing_events"):
        _reconcile(harness)


@pytest.mark.parametrize("place", [{}, {"node_id": "sink_bad"}, {"step_index": 1}], ids=["same", "other_node", "other_step"])
def test_reconciliation_refuses_a_second_source_state_of_a_rejected_row(harness: _Harness, place: dict[str, object]) -> None:
    _hold_rejected_row(harness)
    with harness.db.engine.begin() as conn:
        state = dict(conn.execute(select(node_states_table)).mappings().one())
        conn.execute(insert(node_states_table).values(**(state | {"state_id": "second", "attempt": 1} | place)))
    with pytest.raises(AuditIntegrityError, match="found 2 step-0/source-node states"):
        _reconcile(harness)


def test_reconciliation_refuses_a_failed_source_state_under_an_item_held_for_processing(harness: _Harness) -> None:
    """A rejected row is never processed: an item without a record of the rejection cannot explain the state."""
    token_id = _hold_accepted_row(harness)
    with harness.db.engine.begin() as conn:
        conn.execute(
            update(node_states_table)
            .where(node_states_table.c.token_id == token_id)
            .values(status=NodeStateStatus.FAILED.value, output_hash=None, error_json=_REJECTION_ERROR_JSON)
        )
    before = _snapshot(harness)
    with pytest.raises(AuditIntegrityError, match=r"'status': \('failed', 'completed'\)"):
        _reconcile(harness)
    assert _snapshot(harness) == before
