"""Node-state and routing-event persistence (split from ``ExecutionRepository``).

Owns the ``node_states`` and ``routing_events`` audit aggregates: begin /
complete lifecycle writes (single and batched), resume-derivation reads,
and routing-event recording with store-first reason materialization.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import bindparam, func, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts import (
    CallEffect,
    CallStatus,
    CoalesceFailureReason,
    NodeState,
    NodeStateCompleted,
    NodeStateFailed,
    NodeStateOpen,
    NodeStatePending,
    NodeStateStatus,
    NodeType,
    RoutingEvent,
    RoutingMode,
    RoutingReason,
    RoutingSpec,
    RowUnionFailureReason,
)
from elspeth.contracts.advisory_locks import ELSPETH_ROUTING_GROUP_LOCK_CLASSID
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, NodeAttempt, validate_node_state_completion_fields
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, WorkerMembershipToken
from elspeth.contracts.engine import CoalesceParentCompletion
from elspeth.contracts.errors import AuditIntegrityError, ExecutionError, TransformErrorReason
from elspeth.contracts.hashing import repr_hash
from elspeth.contracts.node_state_context import SerializedCompletionMetadata
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.ids import generate_id
from elspeth.core.index_use import checked_only
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape._helpers import mismatch_diagnostic_value, now
from elspeth.core.landscape.data_flow.serialization import canonical_or_recorded_hash, recorded_text
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.execution.node_payloads import (
    FETCH_PLUGINS,
    FetchPublication,
    PreparedRoutingEvent,
    RoutingPayload,
    check_route,
    is_fetch_owner,
    node_writer,
    publish_fetch_on,
)
from elspeth.core.landscape.item_fencing import fenced_item_transaction
from elspeth.core.landscape.model_loaders import NodeStateLoader, RoutingEventLoader
from elspeth.core.landscape.run_coordination_repository import (
    fenced_leader_transaction,
    fenced_member_transaction,
    require_leader_fence_on,
)
from elspeth.core.landscape.schema import (
    calls_table,
    edges_table,
    node_states_table,
    nodes_table,
    routing_events_table,
    runs_table,
    tokens_table,
)
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.runtime import RunPayloadStore

if TYPE_CHECKING:
    from elspeth.contracts.errors import RecordedReason, TransformSuccessReason
    from elspeth.contracts.node_state_context import NodeStateContext
    from elspeth.contracts.payload_store import PayloadStore

_TERMINAL_NODE_STATE_STATUSES = frozenset({NodeStateStatus.COMPLETED, NodeStateStatus.FAILED})
# IN-clause chunk size for token-id lookups — stays under SQLite's default
# 999 bound-parameter ceiling with headroom for the fixed predicates.
_TOKEN_ID_CHUNK_SIZE = 500
# Same ceiling for state-id readback/validation batches.
_STATE_ID_CHUNK_SIZE = 500


def _validate_transform_success_reason(success_reason: object) -> None:
    """Validate TransformSuccessReason shape before Tier 1 audit serialization."""
    if success_reason is None:
        return
    if not isinstance(success_reason, Mapping):
        raise ValueError(f"success_reason must be a mapping, got {type(success_reason).__name__}")
    action = success_reason.get("action")
    if not isinstance(action, str):
        raise ValueError("success_reason['action'] must be a str")


def serialize_completion_metadata(
    *, success_reason: TransformSuccessReason | None, context_after: NodeStateContext | None
) -> SerializedCompletionMetadata:
    """Validate and canonicalise a completion's success reason and context; raises on refusal.

    The standalone and composed writers persist the same immutable
    :class:`SerializedCompletionMetadata` used to prepare fetch evidence.
    """
    context_after_json = canonical_json(context_after.to_dict()) if context_after is not None else None
    _validate_transform_success_reason(success_reason)
    success_reason_json = canonical_json(success_reason) if success_reason is not None else None
    return SerializedCompletionMetadata(success_reason_json=success_reason_json, context_after_json=context_after_json)


@dataclass(frozen=True, slots=True)
class _StateCompletion:
    """Frozen terminal fields used for preparation and the checked update."""

    status: NodeStateStatus
    output_hash: str | None
    duration_ms: float | None
    error_json: str | None
    metadata: SerializedCompletionMetadata

    @classmethod
    def prepare(
        cls,
        status: NodeStateStatus,
        *,
        output_hash: str | None,
        duration_ms: float | None,
        error: ExecutionError | TransformErrorReason | CoalesceFailureReason | RowUnionFailureReason | None,
        success_reason: TransformSuccessReason | None,
        context_after: NodeStateContext | None,
        serialized_metadata: SerializedCompletionMetadata | None,
        recorded_reason: RecordedReason | None,
    ) -> _StateCompletion:
        if recorded_reason is not None and error is None:
            raise AuditIntegrityError("Recorded transform reason requires a reason")
        if serialized_metadata is not None and (success_reason is not None or context_after is not None):
            raise ValueError("complete_node_state takes success_reason/context_after or serialized_metadata, not both")
        validate_node_state_completion_fields(
            status,
            output_data_present=output_hash is not None,
            duration_ms=duration_ms,
            error_present=error is not None,
            success_reason_present=(
                success_reason is not None if serialized_metadata is None else serialized_metadata.success_reason_json is not None
            ),
        )
        if serialized_metadata is None:
            serialized_metadata = serialize_completion_metadata(success_reason=success_reason, context_after=context_after)
        if error is None:
            error_json = None
        elif isinstance(error, (ExecutionError, CoalesceFailureReason, RowUnionFailureReason)):
            if recorded_reason is not None:
                raise AuditIntegrityError("Only a transform error accepts a recorded reason")
            error_json = canonical_json(error.to_dict())
        else:
            error_json = recorded_text(recorded_reason, error) if recorded_reason is not None else canonical_json(error)
        return cls(status, output_hash, duration_ms, error_json, serialized_metadata)


@dataclass(frozen=True, slots=True)
class _BulkStateCompletion:
    """One row of a bulk node-state completion: the terminal image one OPEN state takes."""

    state_id: str
    output_hash: str | None
    duration_ms: float
    error_json: str | None
    context_after_json: str | None


class NodeStateRepository:
    """Node-state lifecycle and routing-event recording for one audit boundary."""

    def __init__(
        self,
        db: LandscapeDB,
        ops: DatabaseOps,
        *,
        node_state_loader: NodeStateLoader,
        routing_event_loader: RoutingEventLoader,
        payload_store: PayloadStore | None = None,
    ) -> None:
        self._db = db
        self._ops = ops
        self._node_state_loader = node_state_loader
        self._routing_event_loader = routing_event_loader
        self._payload_store = payload_store
        # The run asked last, and whether it has a node whose completions carry fetch evidence.
        self._fetches_in_run: tuple[str, bool] | None = None

    def _has_fetch_nodes(self, run_id: str) -> bool:
        """Whether any node of the run can own fetch evidence. Asked once for a run.

        All nodes of a run are registered before its first state opens. A
        completion that wrongly came without its evidence is refused in the
        transaction, which reads the node itself.
        """
        if self._fetches_in_run is not None and self._fetches_in_run[0] == run_id:
            return self._fetches_in_run[1]
        n = nodes_table.c
        found = self._ops.execute_fetchone(
            select(n.node_id).where(n.run_id == run_id, n.node_type == NodeType.TRANSFORM, n.plugin_name.in_(FETCH_PLUGINS)).limit(1)
        )
        self._fetches_in_run = (run_id, found is not None)
        return found is not None

    @staticmethod
    def _repeat_context(conn: Connection, state: NodeStateOpen) -> str | None:
        """Name the previous dispatches once, at the start of the replacement claim.

        A claim can traverse several nodes. Match this token at this node,
        including both parts of a model request. A second stop links to the
        most recent dispatch, even if an intervening claim stopped before send.
        """
        if not state.claim_first_attempt or state.attempt != state.claim_first_attempt:
            return None
        nodes, calls = node_states_table.c, calls_table.c
        dispatched = calls.effect_class.in_((CallEffect.READS.value, CallEffect.PAID.value)) & or_(
            calls.status.in_((CallStatus.SENT.value, CallStatus.SUCCESS.value)),
            calls.latency_ms.is_not(None),
        )
        previous = (
            select(nodes.state_id)
            .where(
                nodes.token_id == state.token_id,
                nodes.node_id == state.node_id,
                nodes.attempt < state.claim_first_attempt,
                select(calls.call_id).where(calls.state_id == nodes.state_id, dispatched).correlate(node_states_table).exists(),
            )
            .order_by(nodes.attempt.desc())
            .limit(1)
            .scalar_subquery()
        )
        ids = list(conn.scalars(select(calls.call_id).where(calls.state_id == previous, dispatched).order_by(calls.call_index)))
        return canonical_json({"repeat_call_ids": ids}) if ids else None

    def begin_node_state(
        self,
        token_id: str,
        node_id: str,
        step_index: int,
        input_data: Mapping[str, object],
        *,
        member_token: WorkerMembershipToken,
        state_id: str | None = None,
        attempt: NodeAttempt = FIRST_NODE_ATTEMPT,
        quarantined: bool = False,
        resume_checkpoint_id: str | None = None,
    ) -> NodeStateOpen:
        """Begin recording a node state (token visiting a node).

        Args:
            token_id: Token being processed
            node_id: Node processing the token
            run_id: Run ID for composite FK to nodes table
            step_index: Position in token's execution path
            input_data: Input data for hashing
            state_id: Optional state ID (generated if not provided)
            attempt: The attempt and where its claim began (default: the token's first attempt)
            quarantined: If True, input_data is Tier-3 external data that may
                contain non-canonical values (NaN, Infinity). Uses repr_hash fallback.
            resume_checkpoint_id: Checkpoint ID this node_state was re-driven from
                during a resume operation. NULL for every original-run write; set when
                re-driving an incomplete token so explain() can distinguish resume
                re-drives from run-1 tenacity retries (epoch 11).

        Returns:
            NodeStateOpen model with status=OPEN
        """
        state_id = state_id or generate_id()
        if quarantined:
            try:
                input_hash = stable_hash(input_data)
            except (ValueError, TypeError):
                input_hash = repr_hash(input_data)
        else:
            input_hash = stable_hash(input_data)
        timestamp = now()

        state = NodeStateOpen(
            state_id=state_id,
            token_id=token_id,
            node_id=node_id,
            step_index=step_index,
            attempt=attempt.number,
            claim_first_attempt=attempt.claim_first,
            status=NodeStateStatus.OPEN,
            input_hash=input_hash,
            context_before_json=None,
            started_at=timestamp,
        )

        with fenced_member_transaction(self._db.engine, member_token=member_token, verb="begin_node_state") as conn:
            context = self._repeat_context(conn, state)
            if context is not None:
                state = replace(state, context_before_json=context)
            self._ops.execute_insert_on(
                conn,
                node_states_table.insert().values(
                    state_id=state.state_id,
                    token_id=state.token_id,
                    node_id=state.node_id,
                    run_id=member_token.run_id,
                    step_index=state.step_index,
                    attempt=state.attempt,
                    claim_first_attempt=state.claim_first_attempt,
                    status=state.status,
                    input_hash=state.input_hash,
                    started_at=state.started_at,
                    resume_checkpoint_id=resume_checkpoint_id,
                    context_before_json=state.context_before_json,
                ),
            )

        return state

    def _prepare_fetch(
        self,
        *,
        state_id: str,
        reason_json: str | None,
        member_token: WorkerMembershipToken | None = None,
        coordination_token: CoordinationToken | None = None,
        node_id: str | None = None,
        token_id: str | None = None,
    ) -> FetchPublication | None:
        """Read the producer before acquiring bytes. The transaction checks its actual result again."""
        if reason_json is None:
            return None
        require_no_active_transaction(self._db.engine)
        writer_token = member_token if member_token is not None else coordination_token
        if writer_token is not None and not self._has_fetch_nodes(writer_token.run_id):
            return None
        n, s, t = nodes_table.c, node_states_table.c, tokens_table.c
        query = (
            select(n.node_id, n.run_id, n.node_type, n.plugin_name, runs_table.c.payload_mode)
            .select_from(nodes_table)
            .join(runs_table, runs_table.c.run_id == n.run_id)
        )
        if member_token is not None:
            query = query.join(node_states_table, (n.run_id == s.run_id) & (n.node_id == s.node_id)).where(
                s.state_id == state_id, s.status.notin_(_TERMINAL_NODE_STATE_STATUSES)
            )
        elif coordination_token is not None:
            query = query.join(tokens_table, t.run_id == n.run_id).where(
                n.run_id == coordination_token.run_id, n.node_id == node_id, t.token_id == token_id
            )
        else:
            raise AuditIntegrityError("Node evidence requires the completing writer")
        target = self._ops.execute_fetchone(query)
        if target is None or not is_fetch_owner(target.payload_mode, target.node_type, target.plugin_name):
            # Missing/terminal states retain complete_node_state_on's authoritative error.
            return None
        writer = node_writer(
            self._db,
            self._payload_store,
            run_id=target.run_id,
            mode=target.payload_mode,
            member_token=member_token,
            coordination_token=coordination_token,
        )
        if writer is None:
            raise AuditIntegrityError("Fetch completion requires the registered RUN payload store")
        return FetchPublication.prepare(
            writer, state_id=state_id, node_id=target.node_id, plugin_name=target.plugin_name, reason_json=reason_json
        )

    def _completion_readback(
        self, conn: Connection, state_id: str, publication: FetchPublication | None, *, action: Literal["insert", "update"]
    ) -> NodeState:
        """Resolve the exact producer on the business connection after its checked write."""
        n, s = nodes_table.c, node_states_table.c
        row = conn.execute(
            select(node_states_table, n.plugin_name, n.node_type, runs_table.c.payload_mode)
            .select_from(node_states_table)
            .join(nodes_table, (n.run_id == s.run_id) & (n.node_id == s.node_id))
            .join(runs_table, runs_table.c.run_id == s.run_id)
            .where(s.state_id == state_id)
        ).fetchone()
        if row is None:
            raise LandscapeRecordError(f"NodeState {state_id} not found after {action} — database corruption or transaction failure")
        try:
            state = self._node_state_loader.load(row)
        except AuditIntegrityError as exc:
            operation = "insert" if action == "insert" else "completion"
            raise LandscapePostCommitError(f"NodeState {state_id} became unreadable immediately after {operation}: {exc}") from exc
        if state.status is NodeStateStatus.COMPLETED:
            publish_fetch_on(
                conn,
                publication,
                mode=row.payload_mode,
                run_id=row.run_id,
                state_id=state.state_id,
                node_id=state.node_id,
                node_type=row.node_type,
                plugin_name=row.plugin_name,
                reason_json=state.success_reason_json,
            )
        elif publication is not None:
            raise AuditIntegrityError("Fetch completion did not persist its intended state")
        return state

    def record_completed_node_state(
        self,
        token_id: str,
        node_id: str,
        step_index: int,
        input_data: Mapping[str, object],
        output_data: Mapping[str, object] | list[Mapping[str, object]],
        duration_ms: float,
        *,
        coordination_token: CoordinationToken,
        state_id: str | None = None,
        attempt: NodeAttempt = FIRST_NODE_ATTEMPT,
        quarantined: bool = False,
        success_reason: TransformSuccessReason | None = None,
        context_after: NodeStateContext | None = None,
    ) -> NodeStateCompleted:
        """Insert an immediately completed node state in one audit transaction.

        Source nodes are observed before processor traversal begins, so the
        common successful source path has no useful OPEN interval. This method
        preserves the same completed-row invariants as ``complete_node_state``
        without writing a transient OPEN row first.
        """
        state_id = state_id or generate_id()
        metadata = serialize_completion_metadata(success_reason=success_reason, context_after=context_after)
        input_hash = canonical_or_recorded_hash(input_data) if quarantined else stable_hash(input_data)
        output_hash = stable_hash(output_data)
        publication = self._prepare_fetch(
            state_id=state_id,
            node_id=node_id,
            token_id=token_id,
            coordination_token=coordination_token,
            reason_json=metadata.success_reason_json,
        )
        try:
            with fenced_leader_transaction(
                self._db.engine,
                token=coordination_token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="record_completed_node_state",
            ) as conn:
                return self._insert_completed_on(
                    conn,
                    token_id,
                    node_id,
                    step_index,
                    input_hash,
                    output_hash,
                    duration_ms,
                    coordination_token=coordination_token,
                    state_id=state_id,
                    attempt=attempt,
                    metadata=metadata,
                    publication=publication,
                )
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"record_completed_node_state failed for state_id={state_id} — database rejected audit write: {type(exc).__name__}"
            ) from exc

    def record_completed_node_state_on(
        self,
        conn: Connection,
        token_id: str,
        node_id: str,
        step_index: int,
        input_data: Mapping[str, object],
        output_data: Mapping[str, object] | list[Mapping[str, object]],
        duration_ms: float,
        *,
        coordination_token: CoordinationToken,
        state_id: str | None = None,
        attempt: NodeAttempt = FIRST_NODE_ATTEMPT,
        quarantined: bool = False,
        success_reason: TransformSuccessReason | None = None,
        context_after: NodeStateContext | None = None,
    ) -> NodeStateCompleted:
        """Insert an immediately completed state on a caller-owned transaction."""
        require_leader_fence_on(
            conn,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="record_completed_node_state_on",
        )
        metadata = serialize_completion_metadata(success_reason=success_reason, context_after=context_after)
        with conn.begin_nested():
            return self._insert_completed_on(
                conn,
                token_id,
                node_id,
                step_index,
                canonical_or_recorded_hash(input_data) if quarantined else stable_hash(input_data),
                stable_hash(output_data),
                duration_ms,
                coordination_token=coordination_token,
                state_id=state_id or generate_id(),
                attempt=attempt,
                metadata=metadata,
                publication=None,
            )

    def _insert_completed_on(
        self,
        conn: Connection,
        token_id: str,
        node_id: str,
        step_index: int,
        input_hash: str,
        output_hash: str,
        duration_ms: float,
        *,
        coordination_token: CoordinationToken,
        state_id: str,
        attempt: NodeAttempt,
        metadata: SerializedCompletionMetadata,
        publication: FetchPublication | None,
    ) -> NodeStateCompleted:
        timestamp = now()

        try:
            result = conn.execute(
                node_states_table.insert().values(
                    state_id=state_id,
                    token_id=token_id,
                    node_id=node_id,
                    run_id=coordination_token.run_id,
                    step_index=step_index,
                    attempt=attempt.number,
                    claim_first_attempt=attempt.claim_first,
                    status=NodeStateStatus.COMPLETED.value,
                    input_hash=input_hash,
                    output_hash=output_hash,
                    duration_ms=duration_ms,
                    error_json=None,
                    success_reason_json=metadata.success_reason_json,
                    context_after_json=metadata.context_after_json,
                    started_at=timestamp,
                    completed_at=timestamp,
                )
            )
            if result.rowcount == 0:
                raise LandscapeRecordError(f"record_completed_node_state: zero rows affected for state_id={state_id} — audit write failed")
            loaded = self._completion_readback(conn, state_id, publication, action="insert")
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"record_completed_node_state failed for state_id={state_id} — database rejected audit write: {type(exc).__name__}"
            ) from exc

        if loaded.status is not NodeStateStatus.COMPLETED:
            raise LandscapePostCommitError(f"NodeState {state_id} should be COMPLETED after atomic insert but has status {loaded.status}")
        return loaded

    def record_failed_source_quarantine_state_on(
        self,
        conn: Connection,
        *,
        token_id: str,
        source_node_id: str,
        input_data: Mapping[str, object],
        error: ExecutionError,
        coordination_token: CoordinationToken,
        state_id: str,
    ) -> NodeStateFailed:
        """Insert the step-0 FAILED source state of a quarantined row on a caller-owned transaction.

        The source-quarantine analogue of :meth:`record_completed_node_state_on`:
        the fenced quarantine ingest records the row, its token, this state, its
        DIVERT routing event and its PENDING_SINK handoff in ONE transaction.
        ``input_data`` is Tier-3 external data (it failed source validation), so
        it takes the quarantined hashing fallback.
        """
        return self.record_failed_source_state_on(
            conn,
            token_id=token_id,
            source_node_id=source_node_id,
            input_hash=canonical_or_recorded_hash(input_data),
            error=error,
            coordination_token=coordination_token,
            state_id=state_id,
        )

    def record_failed_source_state_on(
        self,
        conn: Connection,
        *,
        token_id: str,
        source_node_id: str,
        input_hash: str,
        error: ExecutionError,
        coordination_token: CoordinationToken,
        state_id: str,
    ) -> NodeStateFailed:
        """Insert and verify the failed source step on the intake owner's connection."""
        require_leader_fence_on(
            conn, token=coordination_token, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="record_failed_source_state_on"
        )
        validate_node_state_completion_fields(
            NodeStateStatus.FAILED, output_data_present=False, duration_ms=0, error_present=True, success_reason_present=False
        )
        error_json = canonical_json(error.to_dict())
        timestamp = now()
        try:
            result = conn.execute(
                node_states_table.insert().values(
                    state_id=state_id,
                    token_id=token_id,
                    node_id=source_node_id,
                    run_id=coordination_token.run_id,
                    step_index=0,
                    attempt=0,
                    claim_first_attempt=0,
                    status=NodeStateStatus.FAILED.value,
                    input_hash=input_hash,
                    output_hash=None,
                    duration_ms=0,
                    error_json=error_json,
                    success_reason_json=None,
                    context_after_json=None,
                    started_at=timestamp,
                    completed_at=timestamp,
                )
            )
            if result.rowcount == 0:
                raise LandscapeRecordError(f"record_failed_source_state: zero rows affected for state_id={state_id} — audit write failed")
            row = conn.execute(select(node_states_table).where(node_states_table.c.state_id == state_id)).fetchone()
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"record_failed_source_state failed for state_id={state_id} — database rejected audit write: {type(exc).__name__}: {exc}"
            ) from exc
        if row is None:
            raise LandscapeRecordError(f"NodeState {state_id} not found after insert — database corruption or transaction failure")
        try:
            loaded = self._node_state_loader.load(row)
        except AuditIntegrityError as exc:
            raise LandscapePostCommitError(f"NodeState {state_id} became unreadable immediately after insert: {exc}") from exc
        if not isinstance(loaded, NodeStateFailed):
            raise LandscapePostCommitError(f"NodeState {state_id} should be FAILED after atomic insert but has status {loaded.status}")
        if (
            loaded.state_id,
            loaded.token_id,
            loaded.node_id,
            loaded.input_hash,
            loaded.step_index,
            loaded.attempt,
            loaded.claim_first_attempt,
            loaded.duration_ms,
            loaded.error_json,
        ) != (state_id, token_id, source_node_id, input_hash, 0, 0, 0, 0, error_json):
            raise LandscapeRecordError(f"NodeState {state_id} does not match the failed source step")
        return loaded

    def validate_existing_source_completed_node_state_on(
        self,
        conn: Connection,
        *,
        token_id: str,
        source_node_id: str,
        run_id: str,
        expected_hash: str,
    ) -> bool:
        """Return whether the exact source witness exists; reject conflicts."""
        states = conn.execute(
            select(node_states_table).where(
                node_states_table.c.token_id == token_id,
                checked_only(node_states_table.c.run_id == run_id),
                or_(node_states_table.c.node_id == source_node_id, node_states_table.c.step_index == 0),
            )
        ).all()
        if not states:
            return False

        if len(states) != 1:
            raise AuditIntegrityError(
                f"Source completion reconciliation for token {token_id!r} found {len(states)} step-0/source-node states; expected exactly one."
            )
        state = states[0]
        # Do not treat a discriminator-shaped row as valid evidence until the
        # Tier-1 loader has enforced the persisted completed-state contract.
        self._node_state_loader.load(state)
        values = state._mapping
        expected = {
            "node_id": source_node_id,
            "step_index": 0,
            "attempt": 0,
            "claim_first_attempt": 0,
            "status": NodeStateStatus.COMPLETED.value,
            "input_hash": expected_hash,
            "output_hash": expected_hash,
            "duration_ms": 0.0,
            "error_json": None,
            "context_before_json": None,
            "context_after_json": None,
            "success_reason_json": None,
            "resume_checkpoint_id": None,
        }
        mismatches = {
            field: (mismatch_diagnostic_value(field, values[field]), mismatch_diagnostic_value(field, value))
            for field, value in expected.items()
            if values[field] != value
        }
        if values["started_at"] != values["completed_at"]:
            mismatches["completed_at"] = (values["completed_at"], values["started_at"])
        if mismatches:
            raise AuditIntegrityError(
                f"Source completion reconciliation for token {token_id!r} found conflicting audit evidence: {mismatches!r}."
            )
        return True

    def validate_existing_source_rejected_node_state_on(
        self,
        conn: Connection,
        *,
        token_id: str,
        source_node_id: str,
        run_id: str,
        expected_hash: str,
        error_message: str,
        decision_event_id: str,
    ) -> None:
        """Require the exact FAILED source witness of a row rejected at the source; reject everything else.

        The rejection ingest writes the row, this state, its DIVERT event and
        the parked sink handoff in one transaction, so a rejected row always
        has this state. It is never synthesized: a missing one is a conflict.
        ``error_message`` and ``decision_event_id`` come from the work item's
        own record of the rejection.
        """
        states = conn.execute(
            select(node_states_table).where(
                node_states_table.c.token_id == token_id,
                checked_only(node_states_table.c.run_id == run_id),
                or_(node_states_table.c.node_id == source_node_id, node_states_table.c.step_index == 0),
            )
        ).all()
        if len(states) != 1:
            raise AuditIntegrityError(
                f"Source completion reconciliation for rejected token {token_id!r} found {len(states)} "
                "step-0/source-node states; expected exactly one."
            )
        state = states[0]
        self._node_state_loader.load(state)
        values = state._mapping
        expected = {
            "node_id": source_node_id,
            "step_index": 0,
            "attempt": 0,
            "claim_first_attempt": 0,
            "status": NodeStateStatus.FAILED.value,
            "input_hash": expected_hash,
            "output_hash": None,
            "duration_ms": 0.0,
            "error_json": canonical_json(ExecutionError(exception=error_message, exception_type="ValidationError").to_dict()),
            "context_before_json": None,
            "context_after_json": None,
            "success_reason_json": None,
            "resume_checkpoint_id": None,
        }
        mismatches = {
            field: (mismatch_diagnostic_value(field, values[field]), mismatch_diagnostic_value(field, value))
            for field, value in expected.items()
            if values[field] != value
        }
        if values["started_at"] != values["completed_at"]:
            mismatches["completed_at"] = (values["completed_at"], values["started_at"])
        events = conn.execute(
            select(routing_events_table.c.event_id, routing_events_table.c.mode).where(
                routing_events_table.c.run_id == run_id,
                routing_events_table.c.state_id == values["state_id"],
            )
        ).all()
        recorded_events = sorted((str(event.event_id), str(event.mode)) for event in events)
        if recorded_events != [(decision_event_id, RoutingMode.DIVERT.value)]:
            mismatches["routing_events"] = (recorded_events, [(decision_event_id, RoutingMode.DIVERT.value)])
        if mismatches:
            raise AuditIntegrityError(
                f"Source completion reconciliation for rejected token {token_id!r} found conflicting audit evidence: {mismatches!r}."
            )

    def record_source_completions_on(
        self,
        conn: Connection,
        *,
        run_id: str,
        entries: Sequence[tuple[str, str, Mapping[str, object]]],
    ) -> int:
        """Insert the validated missing source witnesses as one atomic batch."""
        if not entries:
            return 0
        timestamp = now()
        values: list[dict[str, object]] = []
        for token_id, source_node_id, source_data in entries:
            source_hash = stable_hash(source_data)
            values.append(
                {
                    "state_id": generate_id(),
                    "token_id": token_id,
                    "node_id": source_node_id,
                    "run_id": run_id,
                    "step_index": 0,
                    "attempt": 0,
                    "claim_first_attempt": 0,
                    "status": NodeStateStatus.COMPLETED.value,
                    "input_hash": source_hash,
                    "output_hash": source_hash,
                    "duration_ms": 0.0,
                    "error_json": None,
                    "success_reason_json": None,
                    "context_after_json": None,
                    "started_at": timestamp,
                    "completed_at": timestamp,
                }
            )
        inserted = conn.execute(node_states_table.insert().returning(node_states_table), values).all()
        if len(inserted) != len(entries):
            raise LandscapeRecordError("Source completion reconciliation inserted an incomplete witness set")
        for row in inserted:
            loaded = self._node_state_loader.load(row)
            if loaded.status is not NodeStateStatus.COMPLETED:
                raise LandscapeRecordError("Source completion reconciliation inserted a non-completed witness")
        return len(inserted)

    def begin_node_states_many(
        self,
        entries: Sequence[tuple[str, str, int, Mapping[str, object]]],
        *,
        coordination_token: CoordinationToken,
    ) -> list[NodeStateOpen]:
        """Begin many node states in one audit transaction.

        This is intentionally narrower than ``begin_node_state``: it supports
        the high-volume sink success path where every entry is a normal
        non-quarantined first attempt. Each token still receives its own
        node_states row; only the database round trips are batched.
        """
        timestamp = now()
        states: list[NodeStateOpen] = []
        values: list[dict[str, object]] = []
        for token_id, node_id, step_index, input_data in entries:
            input_hash = stable_hash(input_data)
            state = NodeStateOpen(
                state_id=generate_id(),
                token_id=token_id,
                node_id=node_id,
                step_index=step_index,
                attempt=0,
                claim_first_attempt=0,
                status=NodeStateStatus.OPEN,
                input_hash=input_hash,
                context_before_json=None,
                started_at=timestamp,
            )
            states.append(state)
            values.append(
                {
                    "state_id": state.state_id,
                    "token_id": state.token_id,
                    "node_id": state.node_id,
                    "run_id": coordination_token.run_id,
                    "step_index": state.step_index,
                    "attempt": state.attempt,
                    "claim_first_attempt": state.claim_first_attempt,
                    "status": state.status,
                    "input_hash": state.input_hash,
                    "started_at": state.started_at,
                }
            )

        try:
            with fenced_leader_transaction(
                self._db.engine,
                token=coordination_token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="begin_node_states_many",
            ) as conn:
                if not entries:
                    return []
                # Rows are counted as the database returns them. A driver may send
                # them in pages, and its row count is then that of the last page.
                written = len(conn.execute(node_states_table.insert().returning(node_states_table.c.state_id), values).all())
                if written != len(values):
                    raise LandscapeRecordError(
                        f"begin_node_states_many affected {written} rows for {len(values)} states; expected one audit row per token."
                    )
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"begin_node_states_many failed for {len(values)} states — database rejected audit write: {type(exc).__name__}"
            ) from exc
        return states

    def complete_node_state(
        self,
        state_id: str,
        status: NodeStateStatus,
        *,
        member_token: WorkerMembershipToken,
        output_data: Mapping[str, object] | list[Mapping[str, object]] | None = None,
        duration_ms: float | None = None,
        error: ExecutionError | TransformErrorReason | CoalesceFailureReason | RowUnionFailureReason | None = None,
        success_reason: TransformSuccessReason | None = None,
        context_after: NodeStateContext | None = None,
        serialized_metadata: SerializedCompletionMetadata | None = None,
        recorded_reason: RecordedReason | None = None,
        one_try: bool = False,
    ) -> NodeStatePending | NodeStateCompleted | NodeStateFailed:
        """Complete one state under the writer's current membership. ``one_try`` asks once for a held lock."""
        completion = _StateCompletion.prepare(
            status,
            output_hash=stable_hash(output_data) if output_data is not None else None,
            duration_ms=duration_ms,
            error=error,
            success_reason=success_reason,
            context_after=context_after,
            serialized_metadata=serialized_metadata,
            recorded_reason=recorded_reason,
        )
        publication = self._prepare_fetch(state_id=state_id, member_token=member_token, reason_json=completion.metadata.success_reason_json)
        with fenced_member_transaction(self._db.engine, member_token=member_token, verb="complete_node_state", one_try=one_try) as conn:
            return self._complete_on(state_id, completion, conn=conn, run_id=member_token.run_id, publication=publication)

    def complete_node_state_on(
        self,
        state_id: str,
        status: NodeStateStatus,
        *,
        run_id: str,
        output_data: Mapping[str, object] | list[Mapping[str, object]] | None = None,
        duration_ms: float | None = None,
        error: ExecutionError | TransformErrorReason | CoalesceFailureReason | RowUnionFailureReason | None = None,
        success_reason: TransformSuccessReason | None = None,
        context_after: NodeStateContext | None = None,
        serialized_metadata: SerializedCompletionMetadata | None = None,
        recorded_reason: RecordedReason | None = None,
        conn: Connection,
    ) -> NodeStatePending | NodeStateCompleted | NodeStateFailed:
        """Protect a composing caller that handles a rejected completion in its own transaction."""
        completion = _StateCompletion.prepare(
            status,
            output_hash=stable_hash(output_data) if output_data is not None else None,
            duration_ms=duration_ms,
            error=error,
            success_reason=success_reason,
            context_after=context_after,
            serialized_metadata=serialized_metadata,
            recorded_reason=recorded_reason,
        )
        with conn.begin_nested():
            return self._complete_on(state_id, completion, run_id=run_id, publication=None, conn=conn)

    def _complete_on(
        self,
        state_id: str,
        completion: _StateCompletion,
        *,
        run_id: str,
        publication: FetchPublication | None,
        conn: Connection,
    ) -> NodeStatePending | NodeStateCompleted | NodeStateFailed:
        """Write and read back one frozen state image, including its typed evidence."""
        timestamp = now()

        # Single transaction: UPDATE + SELECT-back for atomicity.
        # Prevents a concurrent reader from seeing the row between states.
        # Atomic conditional UPDATE: guard against already-terminal status in the
        # WHERE clause (same TOCTOU-safe pattern as complete_batch).
        terminal_values = [s.value for s in _TERMINAL_NODE_STATE_STATUSES]

        try:
            update_result = conn.execute(
                node_states_table.update()
                .where(node_states_table.c.state_id == state_id)
                .where(node_states_table.c.run_id == run_id)
                .where(node_states_table.c.status.notin_(terminal_values))
                .values(
                    status=completion.status,
                    output_hash=completion.output_hash,
                    duration_ms=completion.duration_ms,
                    error_json=completion.error_json,
                    success_reason_json=completion.metadata.success_reason_json,
                    context_after_json=completion.metadata.context_after_json,
                    completed_at=timestamp,
                )
            )
            if update_result.rowcount == 0:
                # Distinguish "not found" from "already terminal".
                existing = conn.execute(
                    select(node_states_table.c.status, node_states_table.c.run_id).where(node_states_table.c.state_id == state_id)
                ).fetchone()
                if existing is not None:
                    if existing.run_id != run_id:
                        raise AuditIntegrityError("Cannot complete a node state belonging to a foreign run")
                    raise LandscapeRecordError(
                        f"Cannot complete node state {state_id}: current status {existing.status!r} is already terminal. "
                        f"Terminal node states are immutable."
                    )
                raise LandscapeRecordError(
                    f"complete_node_state: zero rows affected for state_id={state_id} — target row does not exist (audit data corruption)"
                )
            result = self._completion_readback(conn, state_id, publication, action="update")
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"complete_node_state failed for state_id={state_id} — database rejected audit update: {type(exc).__name__}"
            ) from exc

        # Type narrowing: result is guaranteed to be terminal (PENDING/COMPLETED/FAILED)
        if result.status is NodeStateStatus.OPEN:
            raise LandscapePostCommitError(f"NodeState {state_id} should be terminal after completion but has status OPEN")
        return result

    def complete_node_states_completed_many(
        self,
        completions: Sequence[tuple[str, Mapping[str, object], float]],
        *,
        conn: Connection,
        context_after_by_state: Mapping[str, NodeStateContext | None] | None = None,
    ) -> None:
        """Complete many node states as COMPLETED in one audit transaction.

        The method preserves the single-row immutability and post-write loader
        validation contract from ``complete_node_state`` while avoiding one
        transaction per sink token in high-volume writes.
        """
        rows: list[_BulkStateCompletion] = []
        for state_id, output_data, duration_ms in completions:
            context_after = context_after_by_state[state_id] if context_after_by_state is not None else None
            validate_node_state_completion_fields(
                NodeStateStatus.COMPLETED,
                output_data_present=output_data is not None,
                duration_ms=duration_ms,
                error_present=False,
                success_reason_present=False,
            )
            rows.append(
                _BulkStateCompletion(
                    state_id=state_id,
                    output_hash=stable_hash(output_data),
                    duration_ms=duration_ms,
                    error_json=None,
                    context_after_json=canonical_json(context_after.to_dict()) if context_after is not None else None,
                )
            )
        self._complete_node_states_many(rows, status=NodeStateStatus.COMPLETED, conn=conn)

    def complete_node_states_failed_many(
        self,
        failures: Sequence[tuple[str, float, ExecutionError | CoalesceFailureReason]],
        *,
        conn: Connection,
        metadata_by_state: Mapping[str, SerializedCompletionMetadata] | None = None,
    ) -> None:
        """Complete many node states as FAILED in one audit transaction.

        ``failures`` is ``(state_id, duration_ms, error)``. The FAILED twin of
        :meth:`complete_node_states_completed_many`: a verdict that fails
        several states at once (``ExecutionRepository.complete_collector_failure``)
        writes them all or none, with the same immutability and read-back
        contract as ``complete_node_state``.

        ``metadata_by_state`` names the states that carry a plugin's
        post-execution context, already serialised by
        :func:`serialize_completion_metadata`; every other state writes none.
        A FAILED state never carries a success reason, so serialised metadata
        holding one is refused, as is metadata for a state not being failed.
        """
        if metadata_by_state is not None:
            failing = {state_id for state_id, _duration_ms, _error in failures}
            if not set(metadata_by_state) <= failing:
                raise ValueError("complete_node_states_failed_many: metadata names a state that is not being failed")
        rows: list[_BulkStateCompletion] = []
        for state_id, duration_ms, error in failures:
            metadata = metadata_by_state[state_id] if metadata_by_state is not None and state_id in metadata_by_state else None
            validate_node_state_completion_fields(
                NodeStateStatus.FAILED,
                output_data_present=False,
                duration_ms=duration_ms,
                error_present=True,
                success_reason_present=metadata is not None and metadata.success_reason_json is not None,
            )
            rows.append(
                _BulkStateCompletion(
                    state_id=state_id,
                    output_hash=None,
                    duration_ms=duration_ms,
                    error_json=canonical_json(error.to_dict()),
                    context_after_json=metadata.context_after_json if metadata is not None else None,
                )
            )
        self._complete_node_states_many(rows, status=NodeStateStatus.FAILED, conn=conn)

    def _complete_node_states_many(self, rows: Sequence[_BulkStateCompletion], *, status: NodeStateStatus, conn: Connection) -> None:
        """Write one terminal status to many OPEN node states in the caller's transaction.

        PostgreSQL prelocks the unique state set in ascending
        ``_STATE_ID_CHUNK_SIZE`` chunks: chunk N's ids all sort before chunk
        N+1's, so overlapping bulk callers keep one global acquisition order
        while every statement stays under dialect bound-parameter ceilings.
        Non-PostgreSQL dialects skip the prelock entirely — SQLite ignores
        ``FOR UPDATE`` because ``BEGIN IMMEDIATE`` already owns the file's
        write slot for the complete boundary.
        """
        if not rows:
            return

        timestamp = now()
        verb = f"complete_node_states_{status.value}_many"
        bind_rows = [
            {
                "batch_state_id": row.state_id,
                "batch_status": status.value,
                "batch_output_hash": row.output_hash,
                "batch_duration_ms": row.duration_ms,
                "batch_error_json": row.error_json,
                "batch_completed_at": timestamp,
                "batch_context_after_json": row.context_after_json,
            }
            for row in rows
        ]
        terminal_values = [terminal.value for terminal in _TERMINAL_NODE_STATE_STATUSES]
        state_ids = [row.state_id for row in rows]
        lock_state_ids = sorted(set(state_ids))

        stmt = (
            node_states_table.update()
            .where(node_states_table.c.state_id == bindparam("batch_state_id"))
            .where(node_states_table.c.status != NodeStateStatus.COMPLETED.value)
            .where(node_states_table.c.status != NodeStateStatus.FAILED.value)
            .values(
                status=bindparam("batch_status"),
                output_hash=bindparam("batch_output_hash"),
                duration_ms=bindparam("batch_duration_ms"),
                error_json=bindparam("batch_error_json"),
                success_reason_json=None,
                context_after_json=bindparam("batch_context_after_json"),
                completed_at=bindparam("batch_completed_at"),
            )
        )

        try:
            if conn.dialect.name == "postgresql":
                for i in range(0, len(lock_state_ids), _STATE_ID_CHUNK_SIZE):
                    lock_chunk = lock_state_ids[i : i + _STATE_ID_CHUNK_SIZE]
                    conn.execute(
                        select(node_states_table.c.state_id)
                        .where(node_states_table.c.state_id.in_(lock_chunk))
                        .order_by(node_states_table.c.state_id)
                        .with_for_update(of=node_states_table)
                    ).fetchall()

            before_rows: list[Any] = []
            for i in range(0, len(state_ids), _STATE_ID_CHUNK_SIZE):
                chunk = state_ids[i : i + _STATE_ID_CHUNK_SIZE]
                before_rows.extend(
                    conn.execute(
                        select(node_states_table.c.state_id, node_states_table.c.status).where(node_states_table.c.state_id.in_(chunk))
                    ).fetchall()
                )
            before_by_id = {row.state_id: row.status for row in before_rows}
            missing = [state_id for state_id in state_ids if state_id not in before_by_id]
            if missing:
                raise LandscapeRecordError(f"{verb}: target rows do not exist (state_ids={missing!r}) — audit data corruption")
            terminal = [(state_id, before_by_id[state_id]) for state_id in state_ids if before_by_id[state_id] in terminal_values]
            if terminal:
                first_state_id, first_status = terminal[0]
                raise LandscapeRecordError(
                    f"Cannot complete node state {first_state_id}: current status {first_status!r} is already terminal. "
                    "Terminal node states are immutable."
                )

            result = conn.execute(stmt, bind_rows)
            if result.rowcount not in (-1, len(rows)):
                raise LandscapeRecordError(
                    f"{verb} affected {result.rowcount} rows for {len(rows)} states; expected one audit update per token."
                )
            after_rows: list[Any] = []
            for i in range(0, len(state_ids), _STATE_ID_CHUNK_SIZE):
                chunk = state_ids[i : i + _STATE_ID_CHUNK_SIZE]
                after_rows.extend(conn.execute(select(node_states_table).where(node_states_table.c.state_id.in_(chunk))).fetchall())
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"{verb} failed for {len(rows)} states — database rejected audit update: {type(exc).__name__}"
            ) from exc

        if len(after_rows) != len(rows):
            raise LandscapePostCommitError(f"{verb} loaded {len(after_rows)} states after update; expected {len(rows)}.")
        for row in after_rows:
            try:
                loaded = self._node_state_loader.load(row)
            except AuditIntegrityError as exc:
                raise LandscapePostCommitError(f"NodeState {row.state_id} became unreadable immediately after completion: {exc}") from exc
            if loaded.status is not status:
                raise LandscapePostCommitError(
                    f"NodeState {row.state_id} should be {status.name} after batch completion but has status {loaded.status}"
                )

    def complete_coalesce_node_states_on(
        self,
        conn: Connection,
        *,
        run_id: str,
        merged_token_id: str,
        parent_completions: Sequence[CoalesceParentCompletion],
    ) -> None:
        """Complete coalesce parents with their individual timing and context."""
        state_ids = [item.state_id for item in parent_completions]
        if not state_ids:
            return
        states = conn.execute(
            select(node_states_table.c.state_id, node_states_table.c.run_id).where(node_states_table.c.state_id.in_(state_ids))
        ).all()
        if len(states) != len(state_ids) or any(state.run_id != run_id for state in states):
            raise AuditIntegrityError("Cannot complete missing or foreign coalesce parent states")
        self.complete_node_states_completed_many(
            [(item.state_id, {"merged_into": merged_token_id}, item.duration_ms) for item in parent_completions],
            conn=conn,
            context_after_by_state={item.state_id: item.context_after for item in parent_completions},
        )

    def get_node_state(self, state_id: str) -> NodeState | None:
        """Get a node state by ID.

        Args:
            state_id: State ID to retrieve

        Returns:
            NodeState (union of Open, Pending, Completed, or Failed) or None
        """
        query = select(node_states_table).where(node_states_table.c.state_id == state_id)
        row = self._ops.execute_fetchone(query)
        if row is None:
            return None
        return self._node_state_loader.load(row)

    def get_max_node_state_attempts(self, run_id: str, token_ids: Sequence[str], *, step_index: int | None = None) -> dict[str, int]:
        """Max ``node_states.attempt`` per token (F1 resume attempt-offset derivation).

        The resume restore path stamps every journal-restored token with
        ``resume_attempt_offset = max_attempt + 1`` so re-driven node_states
        never collide with attempts already recorded in the audit trail.
        Tokens with no node_states rows are absent from the result (callers
        treat absence as max_attempt = -1, i.e. offset 0).

        Args:
            run_id: Run ID to scope the query.
            token_ids: Tokens to look up (chunked internally).
            step_index: Optional step scope. The node_states uniqueness key is
                ``(token_id, step_index, attempt)``, so a re-drive that only
                writes ONE step (the PENDING_SINK sink write) derives its
                offset from that step alone — a max over all steps would
                over-bump for tokens whose earlier transform steps recorded
                attempts the sink step never saw.

        Returns:
            Mapping of token_id -> max attempt observed in node_states.
        """
        result: dict[str, int] = {}
        for i in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = list(token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            query = (
                select(node_states_table.c.token_id, func.max(node_states_table.c.attempt).label("max_attempt"))
                .where(checked_only(node_states_table.c.run_id == run_id))
                .where(node_states_table.c.token_id.in_(chunk))
                .group_by(node_states_table.c.token_id)
            )
            if step_index is not None:
                query = query.where(node_states_table.c.step_index == step_index)
            for row in self._ops.execute_fetchall(query):
                result[row.token_id] = int(row.max_attempt)
        return result

    def get_open_node_state_ids(
        self,
        run_id: str,
        *,
        node_ids: Sequence[str],
        token_ids: Sequence[str],
    ) -> dict[str, str]:
        """Outstanding (OPEN) node_state hold ids per token at the given nodes.

        F1 resume derivation for coalesce ``state_ids``: a held branch's
        node_state is written by ``begin_node_state`` at accept() time (status
        OPEN — the "pending hold") and is completed only when the coalesce
        resolves, so the un-completed OPEN row at the coalesce node IS the
        hold whose ``state_id`` the restored ``_BranchEntry`` must carry.

        If a token somehow has multiple OPEN states at the queried nodes,
        the highest attempt wins (rows are scanned in attempt order and the
        last write per token survives).

        Args:
            run_id: Run ID to scope the query.
            node_ids: Node IDs to match (e.g. the coalesce node ids).
            token_ids: Tokens to look up (chunked internally).

        Returns:
            Mapping of token_id -> state_id of the outstanding hold.
        """
        if not node_ids:
            return {}
        result: dict[str, str] = {}
        for i in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = list(token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            query = (
                select(node_states_table.c.token_id, node_states_table.c.state_id)
                .where(checked_only(node_states_table.c.run_id == run_id))
                .where(node_states_table.c.node_id.in_(list(node_ids)))
                .where(node_states_table.c.token_id.in_(chunk))
                .where(node_states_table.c.status == NodeStateStatus.OPEN.value)
                .order_by(node_states_table.c.token_id, node_states_table.c.attempt)
            )
            for row in self._ops.execute_fetchall(query):
                result[row.token_id] = row.state_id
        return result

    def record_routing_event(
        self,
        state_id: str,
        edge_id: str,
        mode: RoutingMode,
        reason: RoutingReason | None = None,
        *,
        member_token: WorkerMembershipToken,
        event_id: str | None = None,
        routing_group_id: str | None = None,
        ordinal: int = 0,
        reason_ref: str | None = None,
        recorded_reason: RecordedReason | None = None,
    ) -> RoutingEvent:
        """Record one complete one-route routing decision.

        A state owns exactly one complete decision. This method cannot append
        routes to an existing decision. Fork and multi-destination callers
        must pass the entire decision to :meth:`record_routing_events` once.
        ``routing_group_id`` and ``ordinal`` are explicit/legacy identity
        controls for retry compatibility, not permission to assemble a group
        through sequential calls.

        Args:
            state_id: Node state that made the routing decision
            edge_id: Edge that was taken
            mode: RoutingMode enum (MOVE or COPY)
            reason: Reason for this routing decision
            event_id: Optional event ID
            routing_group_id: Optional explicit or legacy group identity
            ordinal: Optional explicit or legacy ordinal identity
            reason_ref: Optional payload store reference

        Returns:
            RoutingEvent model
        """
        prepared = self.prepare_routing_event(
            state_id,
            edge_id,
            mode,
            reason,
            owner="record_routing_event",
            member_token=member_token,
            recorded_reason=recorded_reason,
            event_id=event_id,
            routing_group_id=routing_group_id,
            ordinal=ordinal,
            reason_ref=reason_ref,
        )
        with fenced_member_transaction(self._db.engine, member_token=member_token, verb="record_routing_event") as conn:
            return self._insert_or_load_routing_decision(
                [prepared.event],
                payload=prepared.payload,
                conn=conn,
                run_id=member_token.run_id,
                owner="record_routing_event",
                enforce_event_ids=event_id is not None,
                enforce_group_id=routing_group_id is not None,
            )[0]

    def prepare_routing_event(
        self,
        state_id: str,
        edge_id: str,
        mode: RoutingMode,
        reason: RoutingReason | None = None,
        *,
        owner: str,
        member_token: WorkerMembershipToken | None = None,
        coordination_token: CoordinationToken | None = None,
        recorded_reason: RecordedReason | None = None,
        event_id: str | None = None,
        routing_group_id: str | None = None,
        ordinal: int = 0,
        reason_ref: str | None = None,
    ) -> PreparedRoutingEvent:
        """Build one route of a state's decision, its reason bytes already durable.

        The pre-transaction half of :meth:`record_routing_event`: identities
        default to the state's stable decision identity, and a reason is
        materialized in the payload store BEFORE any transaction that inserts
        the event (so a crash can never leave an event whose ``reason_ref``
        points at nothing). :meth:`record_routing_event_on` inserts it.

        A transform verdict binds its scrubbed reason to its recorded bytes.
        """
        writer = None
        node_id = None
        if reason is not None:
            writer, node_id = self._routing_writer(
                state_id=state_id,
                edge_ids=(edge_id,),
                owner=owner,
                member_token=member_token,
                coordination_token=coordination_token,
            )
        return self._build_routing_event(
            state_id,
            edge_id,
            mode,
            reason,
            writer=writer,
            node_id=node_id,
            recorded_reason=recorded_reason,
            event_id=event_id,
            routing_group_id=routing_group_id,
            ordinal=ordinal,
            reason_ref=reason_ref,
        )

    def prepare_routing_event_for_new_state(
        self,
        state_id: str,
        edge_id: str,
        mode: RoutingMode,
        reason: RoutingReason,
        *,
        coordination_token: CoordinationToken,
        owner: str,
    ) -> PreparedRoutingEvent:
        """Build the one-route decision of a state its caller will insert in the SAME transaction.

        :meth:`prepare_routing_event`'s pre-transaction check reads the state,
        which a caller composing the state insert and its routing decision
        into one transaction (the fenced source-quarantine ingest) has not
        committed yet. The same doomed-decision guard is kept on what does
        exist before that transaction: the edge must belong to ``run_id``.
        The reason bytes are materialized before the insert, as always.
        """
        require_no_active_transaction(self._db.engine)
        run_id = coordination_token.run_id
        edge_row = self._ops.execute_fetchone(
            select(edges_table.c.run_id, edges_table.c.from_node_id, runs_table.c.payload_mode)
            .join(runs_table, runs_table.c.run_id == edges_table.c.run_id)
            .where(edges_table.c.edge_id == edge_id)
        )
        if edge_row is None or edge_row.run_id != run_id:
            raise LandscapeRecordError(f"{owner} requires edge_id={edge_id!r} to exist in run {run_id!r}")
        writer = node_writer(
            self._db,
            self._payload_store,
            run_id=run_id,
            mode=edge_row.payload_mode,
            coordination_token=coordination_token,
        )
        return self._build_routing_event(state_id, edge_id, mode, reason, writer=writer, node_id=edge_row.from_node_id)

    def _build_routing_event(
        self,
        state_id: str,
        edge_id: str,
        mode: RoutingMode,
        reason: RoutingReason | None,
        *,
        writer: RunPayloadStore | None,
        node_id: str | None,
        recorded_reason: RecordedReason | None = None,
        event_id: str | None = None,
        routing_group_id: str | None = None,
        ordinal: int = 0,
        reason_ref: str | None = None,
    ) -> PreparedRoutingEvent:
        """Assemble one route with its stable identities and durable reason bytes."""
        routing_group_id = routing_group_id or self._default_routing_group_id(state_id)
        event_id = event_id or self._default_routing_event_id(routing_group_id, ordinal)
        if recorded_reason is None:
            reason_bytes = canonical_json(reason).encode("utf-8") if reason is not None else None
        else:
            reason_bytes = recorded_text(recorded_reason, reason).encode("utf-8")
        reason_hash = sha256(reason_bytes).hexdigest() if reason_bytes is not None else None
        materialized_reason_ref, payload = self._materialize_routing_reason_before_insert(
            writer=writer,
            node_id=node_id,
            reason_bytes=reason_bytes,
            reason_hash=reason_hash,
            supplied_reason_ref=reason_ref,
        )
        event = RoutingEvent(
            event_id=event_id,
            state_id=state_id,
            edge_id=edge_id,
            routing_group_id=routing_group_id,
            ordinal=ordinal,
            mode=mode,
            reason_hash=reason_hash,
            reason_ref=materialized_reason_ref,
            created_at=now(),
        )
        return PreparedRoutingEvent(event, payload)

    def record_routing_event_on(self, event: PreparedRoutingEvent, *, conn: Connection, run_id: str, owner: str) -> RoutingEvent:
        """Insert one :meth:`prepare_routing_event` route as the state's whole decision, on ``conn``.

        For a caller that must record the decision in the same transaction as
        other writes (a failed aggregation batch's verdict). The state owns
        exactly one decision; a retry of the identical decision loads it.
        """
        with conn.begin_nested():
            return self._insert_or_load_routing_decision(
                [event.event],
                payload=event.payload,
                conn=conn,
                run_id=run_id,
                owner=owner,
                enforce_event_ids=False,
                enforce_group_id=False,
            )[0]

    def record_routing_events(
        self,
        state_id: str,
        routes: list[RoutingSpec],
        reason: RoutingReason | None = None,
        *,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
    ) -> list[RoutingEvent]:
        """Record one complete fork/multi-destination routing decision.

        All events share one routing_group_id and commit atomically. Callers
        must provide every destination in this call; later single-event calls
        cannot extend the decision.

        Args:
            state_id: Node state that made the routing decision
            routes: List of RoutingSpec objects specifying edge_id and mode
            reason: Shared reason for all routes

        Returns:
            List of RoutingEvent models
        """
        routing_group_id = self._default_routing_group_id(state_id)
        reason_bytes = canonical_json(reason).encode("utf-8") if reason is not None else None
        reason_hash = sha256(reason_bytes).hexdigest() if reason_bytes is not None else None
        writer = None
        node_id = None
        if routes and reason is not None:
            writer, node_id = self._routing_writer(
                state_id=state_id,
                edge_ids=tuple(route.edge_id for route in routes),
                owner="record_routing_events",
                member_token=member_token,
                work_item=work_item,
            )
        reason_ref, payload = self._materialize_routing_reason_before_insert(
            writer=writer,
            node_id=node_id,
            reason_bytes=reason_bytes if routes else None,
            reason_hash=reason_hash,
            supplied_reason_ref=None,
        )
        timestamp = now()
        events = [
            RoutingEvent(
                event_id=self._default_routing_event_id(routing_group_id, ordinal),
                state_id=state_id,
                edge_id=route.edge_id,
                routing_group_id=routing_group_id,
                ordinal=ordinal,
                mode=route.mode,
                reason_hash=reason_hash,
                reason_ref=reason_ref,
                created_at=timestamp,
            )
            for ordinal, route in enumerate(routes)
        ]
        with fenced_item_transaction(
            self._db.engine,
            member_token=member_token,
            work_item=work_item,
            verb="record_routing_events",
        ) as conn:
            if not routes:
                return []
            state_token_id = conn.execute(select(node_states_table.c.token_id).where(node_states_table.c.state_id == state_id)).scalar_one()
            if state_token_id != work_item.token_id:
                raise AuditIntegrityError("record_routing_events: state does not belong to the claimed work item")
            return self._insert_or_load_routing_decision(
                events,
                payload=payload,
                conn=conn,
                run_id=member_token.run_id,
                owner="record_routing_events",
                enforce_event_ids=False,
                enforce_group_id=False,
            )

    def _routing_ownership(
        self,
        *,
        event: RoutingEvent,
        payload: RoutingPayload | None,
        owner: str,
        conn: Connection,
    ) -> str:
        """Verify the state and edge owner and the recorded reason."""
        state_id, edge_id = event.state_id, event.edge_id
        query = (
            select(
                node_states_table.c.run_id.label("state_run_id"),
                edges_table.c.run_id.label("edge_run_id"),
                node_states_table.c.node_id,
                runs_table.c.payload_mode,
            )
            .select_from(node_states_table.join(edges_table, edges_table.c.edge_id == edge_id))
            .join(
                nodes_table, (nodes_table.c.node_id == node_states_table.c.node_id) & (nodes_table.c.run_id == node_states_table.c.run_id)
            )
            .join(runs_table, runs_table.c.run_id == node_states_table.c.run_id)
            .where(node_states_table.c.state_id == state_id)
        )
        row = conn.execute(query).fetchone()
        if row is None:
            raise LandscapeRecordError(f"{owner} requires existing state_id={state_id!r} and edge_id={edge_id!r} in the same run")
        if row.state_run_id != row.edge_run_id:
            raise LandscapeRecordError(f"{owner} requires state_id={state_id!r} and edge_id={edge_id!r} to belong to the same run")
        check_route(
            event,
            payload,
            run_id=row.state_run_id,
            mode=row.payload_mode,
            node_id=row.node_id,
        )
        return str(row.state_run_id)

    def _routing_writer(
        self,
        *,
        state_id: str,
        edge_ids: Sequence[str],
        owner: str,
        member_token: WorkerMembershipToken | None,
        coordination_token: CoordinationToken | None = None,
        work_item: TokenWorkItem | None = None,
    ) -> tuple[RunPayloadStore | None, str]:
        """Reject a doomed decision before its reason bytes reach the payload store.

        The write transaction re-derives every state/edge run pairing
        authoritatively; this single pre-transaction read exists only so a
        decision that can never insert does not first leak an orphaned reason
        blob into the payload store.
        """
        require_no_active_transaction(self._db.engine)
        unique_edge_ids = sorted(set(edge_ids))
        rows = self._ops.execute_fetchall(
            select(
                edges_table.c.edge_id,
                edges_table.c.run_id.label("edge_run_id"),
                node_states_table.c.run_id.label("state_run_id"),
                node_states_table.c.node_id,
                node_states_table.c.token_id,
                runs_table.c.payload_mode,
            )
            .select_from(node_states_table.join(edges_table, edges_table.c.edge_id.in_(unique_edge_ids)))
            .join(runs_table, runs_table.c.run_id == node_states_table.c.run_id)
            .where(node_states_table.c.state_id == state_id)
        )
        found = {str(row.edge_id): row for row in rows}
        for edge_id in unique_edge_ids:
            if edge_id not in found:
                raise LandscapeRecordError(f"{owner} requires existing state_id={state_id!r} and edge_id={edge_id!r} in the same run")
            row = found[edge_id]
            if row.state_run_id != row.edge_run_id:
                raise LandscapeRecordError(f"{owner} requires state_id={state_id!r} and edge_id={edge_id!r} to belong to the same run")
        state = rows[0]
        if work_item is not None and work_item.token_id != state.token_id:
            raise AuditIntegrityError("record_routing_events: state does not belong to the claimed work item")
        writer = node_writer(
            self._db,
            self._payload_store,
            run_id=state.state_run_id,
            mode=state.payload_mode,
            member_token=member_token,
            work_item=work_item,
            coordination_token=coordination_token,
        )
        return writer, state.node_id

    @staticmethod
    def _default_routing_group_id(state_id: str) -> str:
        """Return the stable idempotency identity for one state's decision."""
        return stable_hash({"kind": "routing_group", "state_id": state_id})

    @staticmethod
    def _default_routing_event_id(routing_group_id: str, ordinal: int) -> str:
        """Return the stable identity for one ordinal within a decision."""
        return stable_hash({"kind": "routing_event", "routing_group_id": routing_group_id, "ordinal": ordinal})

    def _materialize_routing_reason_before_insert(
        self,
        *,
        writer: RunPayloadStore | None,
        node_id: str | None,
        reason_bytes: bytes | None,
        reason_hash: str | None,
        supplied_reason_ref: str | None,
    ) -> tuple[str | None, RoutingPayload | None]:
        """Durably store and verify reason bytes before an event can refer to them."""
        if supplied_reason_ref is not None and reason_bytes is None:
            raise AuditIntegrityError("A supplied routing reason_ref requires recorded reason bytes for verification")
        if supplied_reason_ref is not None and self._payload_store is None:
            raise AuditIntegrityError("A supplied routing reason_ref requires a configured payload store for verification")
        if reason_bytes is None or self._payload_store is None:
            return None, None
        if supplied_reason_ref is not None and supplied_reason_ref != reason_hash:
            raise AuditIntegrityError("Supplied routing reason ref does not match the SHA-256 hash of the recorded bytes")
        if writer is not None:
            if node_id is None or reason_hash is None:
                raise AuditIntegrityError("Routing evidence requires a bound node and reason hash")
            payload = RoutingPayload.acquire(
                writer,
                node_id=node_id,
                ref=reason_hash,
                reason=reason_bytes,
                supplied_ref=supplied_reason_ref is not None,
            )
            return reason_hash, payload
        try:
            reason_ref = supplied_reason_ref if supplied_reason_ref is not None else self._payload_store.store(reason_bytes)
            if reason_hash is None or reason_ref != reason_hash:
                raise AuditIntegrityError(
                    "Payload store returned a routing reason ref that does not match the SHA-256 hash of the recorded bytes"
                )
            if self._payload_store.retrieve(reason_ref) != reason_bytes:
                raise AuditIntegrityError("Payload store readback did not match the recorded routing reason bytes")
        except AuditIntegrityError:
            raise
        except Exception as exc:
            raise LandscapeRecordError(f"Routing reason materialization failed before audit insert: {type(exc).__name__}") from exc
        return reason_ref, None

    @staticmethod
    def _insert_routing_events_on(conn: Connection, values: Sequence[dict[str, object]]) -> int:
        """Execute a dialect-safe insert for the routing natural key."""
        if conn.dialect.name == "postgresql":
            # Suppress only the idempotency key. An unrelated event_id or FK
            # collision is database corruption/programmer error and must keep
            # the ordinary LandscapeRecordError surface.
            return conn.execute(
                postgresql_insert(routing_events_table).on_conflict_do_nothing(
                    index_elements=[
                        routing_events_table.c.routing_group_id,
                        routing_events_table.c.ordinal,
                    ]
                ),
                list(values),
            ).rowcount
        if conn.dialect.name == "sqlite":
            # BEGIN IMMEDIATE serializes the pre-read and INSERT. A plain
            # INSERT preserves the zero-row fail-closed invariant on SQLite.
            return conn.execute(sqlite_insert(routing_events_table), list(values)).rowcount
        raise LandscapeRecordError(
            f"Routing event idempotency is unsupported for database dialect {conn.dialect.name!r}; refusing an ambiguous audit write"
        )

    @staticmethod
    def _routing_event_values(event: RoutingEvent, *, run_id: str) -> dict[str, object]:
        return {
            "event_id": event.event_id,
            "state_id": event.state_id,
            "edge_id": event.edge_id,
            "run_id": run_id,
            "routing_group_id": event.routing_group_id,
            "ordinal": event.ordinal,
            "mode": event.mode,
            "reason_hash": event.reason_hash,
            "reason_ref": event.reason_ref,
            "created_at": event.created_at,
        }

    @staticmethod
    def _routing_state_decision_query(state_id: str) -> Any:
        """Return the complete durable decision for one state in stable order."""
        return (
            select(routing_events_table)
            .where(routing_events_table.c.state_id == state_id)
            .order_by(
                routing_events_table.c.routing_group_id,
                routing_events_table.c.ordinal,
                routing_events_table.c.event_id,
            )
        )

    @staticmethod
    def _acquire_routing_group_authority(conn: Connection, *, routing_group_id: str) -> None:
        """Serialize one group before locking its state or checking absence.

        Global routing lock order is group advisory authority, then the
        ``node_states`` row. PostgreSQL's transaction-scoped two-int4 lock
        supplies authority for an absent group key and releases on commit or
        rollback. Its classid is reserved ABI; ``hashtext`` collisions only
        over-serialize unrelated groups. SQLite is explicit no-op here because
        ``write_connection()`` already holds ``BEGIN IMMEDIATE`` authority for
        the whole database before this helper runs.
        """
        if conn.dialect.name == "sqlite":
            return
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql(
                "SELECT pg_catalog.pg_advisory_xact_lock(%s, pg_catalog.hashtext(%s))",
                (ELSPETH_ROUTING_GROUP_LOCK_CLASSID, routing_group_id),
            )
            return
        raise LandscapeRecordError(f"Routing group authority is unsupported for database dialect {conn.dialect.name!r}")

    @staticmethod
    def _lock_routing_state(conn: Connection, *, state_id: str, owner: str) -> str:
        """Take state-wide decision authority and return the state's run ID."""
        query = select(node_states_table.c.state_id, node_states_table.c.run_id).where(node_states_table.c.state_id == state_id)
        if conn.dialect.name == "postgresql":
            query = query.with_for_update(of=node_states_table)
        row = conn.execute(query).fetchone()
        if row is None:
            raise LandscapeRecordError(f"{owner} requires existing state_id={state_id!r}")
        return str(row.run_id)

    def _load_matching_routing_decision(
        self,
        rows: list[Any],
        expected_events: list[RoutingEvent],
        *,
        run_ids: list[str],
        enforce_event_ids: bool,
        enforce_group_id: bool,
    ) -> list[RoutingEvent]:
        """Return one complete retry, including compatible pre-stable-ID rows."""
        expected_group_id = expected_events[0].routing_group_id
        durable_group_ids = {str(row.routing_group_id) for row in rows}
        if len(durable_group_ids) != 1:
            raise AuditIntegrityError(
                f"Routing decision conflict for state={expected_events[0].state_id!r}: multiple durable routing groups exist"
            )
        durable_group_id = next(iter(durable_group_ids))
        if len(rows) != len(expected_events):
            raise AuditIntegrityError(
                f"Routing decision conflict for state={expected_events[0].state_id!r}: "
                f"complete routing decision has {len(rows)} durable route(s), retry has {len(expected_events)}"
            )

        # Before stable IDs, an omitted event identity could remain random when
        # the caller supplied the group, or both identities could be random.
        # A fully default row already in today's deterministic group must still
        # carry today's deterministic event ID. Explicit identities are strict.
        allow_legacy_event_identity = not enforce_event_ids and (enforce_group_id or durable_group_id != expected_group_id)
        loaded: list[RoutingEvent] = []
        for row, expected, run_id in zip(rows, expected_events, run_ids, strict=True):
            durable = self._routing_event_loader.load(row)
            identity_differs = (enforce_group_id and durable.routing_group_id != expected.routing_group_id) or (
                not allow_legacy_event_identity and durable.event_id != expected.event_id
            )
            content_differs = (
                durable.state_id != expected.state_id
                or durable.edge_id != expected.edge_id
                or str(row.run_id) != run_id
                or durable.ordinal != expected.ordinal
                or durable.mode != expected.mode
                or durable.reason_hash != expected.reason_hash
                or durable.reason_ref != expected.reason_ref
            )
            if identity_differs or content_differs:
                raise AuditIntegrityError(
                    f"Routing decision conflict for state={expected.state_id!r} ordinal={expected.ordinal}: "
                    "the durable event differs from the retried decision"
                )
            loaded.append(durable)
        return loaded

    @staticmethod
    def _assert_group_is_state_owned(
        conn: Connection,
        *,
        routing_group_id: str,
        state_id: str,
        expected_count: int,
    ) -> None:
        """Reject a routing group whose rows cross state-decision boundaries."""
        owners = list(
            conn.execute(
                select(routing_events_table.c.state_id).where(routing_events_table.c.routing_group_id == routing_group_id)
            ).fetchall()
        )
        if len(owners) != expected_count or any(str(row.state_id) != state_id for row in owners):
            raise AuditIntegrityError(f"Routing decision conflict for group={routing_group_id!r}: durable group has mixed state ownership")

    def _insert_or_load_routing_decision(
        self,
        events: list[RoutingEvent],
        *,
        payload: RoutingPayload | None,
        conn: Connection,
        run_id: str,
        owner: str,
        enforce_event_ids: bool,
        enforce_group_id: bool,
    ) -> list[RoutingEvent]:
        """Atomically establish or retry one complete state routing decision."""
        state_id = events[0].state_id
        routing_group_id = events[0].routing_group_id
        try:
            self._acquire_routing_group_authority(conn, routing_group_id=routing_group_id)
            locked_run_id = self._lock_routing_state(conn, state_id=state_id, owner=owner)
            if locked_run_id != run_id:
                raise AuditIntegrityError(f"{owner}: routing state belongs to a foreign run")
            run_ids: list[str] = []
            for event in events:
                if event.state_id != state_id or event.routing_group_id != routing_group_id:
                    raise AuditIntegrityError(f"{owner} attempted to write a mixed routing decision")
                durable_run_id = self._routing_ownership(
                    event=event,
                    payload=payload,
                    owner=owner,
                    conn=conn,
                )
                if durable_run_id != locked_run_id:
                    raise LandscapeRecordError(
                        f"{owner} requires state_id={state_id!r} and edge_id={event.edge_id!r} to remain in the same run"
                    )
                run_ids.append(durable_run_id)

            existing = list(conn.execute(self._routing_state_decision_query(state_id)).fetchall())
            if existing:
                loaded = self._load_matching_routing_decision(
                    existing,
                    events,
                    run_ids=run_ids,
                    enforce_event_ids=enforce_event_ids,
                    enforce_group_id=enforce_group_id,
                )
                durable_group_id = str(existing[0].routing_group_id)
                self._assert_group_is_state_owned(
                    conn,
                    routing_group_id=durable_group_id,
                    state_id=state_id,
                    expected_count=len(existing),
                )
                if payload is not None:
                    for route in loaded:
                        payload.publish_on(conn, route, prior=True)
                return loaded

            # A legacy/corrupt row may already own this group under a
            # different state. Never grow it into a mixed decision.
            self._assert_group_is_state_owned(
                conn,
                routing_group_id=routing_group_id,
                state_id=state_id,
                expected_count=0,
            )
            rowcount = self._insert_routing_events_on(
                conn,
                [self._routing_event_values(event, run_id=event_run_id) for event, event_run_id in zip(events, run_ids, strict=True)],
            )
            if rowcount != len(events) and conn.dialect.name != "postgresql":
                raise AuditIntegrityError(
                    f"Failed to insert routing events for state {state_id} - affected {rowcount} of {len(events)} rows"
                )

            durable_rows = list(conn.execute(self._routing_state_decision_query(state_id)).fetchall())
            self._assert_group_is_state_owned(
                conn,
                routing_group_id=routing_group_id,
                state_id=state_id,
                expected_count=len(events),
            )
            loaded = self._load_matching_routing_decision(
                durable_rows,
                events,
                run_ids=run_ids,
                enforce_event_ids=True,
                enforce_group_id=True,
            )
            if payload is not None:
                for route in loaded:
                    payload.publish_on(conn, route, prior=False)
            return loaded
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"{owner} failed for state_id={state_id} — database rejected audit write: {type(exc).__name__}"
            ) from exc
