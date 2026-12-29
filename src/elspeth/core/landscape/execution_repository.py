"""Execution recording repository — compatibility facade.

The behaviour lives in the cohesive components under
:mod:`elspeth.core.landscape.execution` (archived issue elspeth-c227effc89):
node states and routing events (:class:`NodeStateRepository`), the external
call audit trail with thread-safe call index allocation
(:class:`CallAuditRepository`), source/sink operation lifecycle
(:class:`OperationRepository`), aggregation batches
(:class:`BatchRepository`), and sink artifacts
(:class:`ArtifactRepository`). :class:`ExecutionRepository` composes them
behind the historical surface so call sites can migrate incrementally —
new code should prefer the component attributes (``.node_states``,
``.calls``, ``.operations``, ``.batches``, ``.artifacts``) over the flat
delegators.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal, Unpack, overload

from sqlalchemy import select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts import (
    AggregationMemberAction,
    AggregationResultMember,
    AggregationResultReceipt,
    Artifact,
    Batch,
    BatchMember,
    BatchStatus,
    Call,
    CallEffect,
    CallStatus,
    CallType,
    CoalesceFailureReason,
    FrameKind,
    NodeState,
    NodeStateCompleted,
    NodeStateFailed,
    NodeStateOpen,
    NodeStatePending,
    NodeStateStatus,
    Operation,
    OperationType,
    OutputMode,
    RoutingEvent,
    RoutingMode,
    RoutingReason,
    RoutingSpec,
    RowUnionFailureReason,
    TerminalPath,
    TriggerType,
)
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, CallVerification, NodeAttempt, TokenRef
from elspeth.contracts.call_data import CallPayload
from elspeth.contracts.call_dispatch import CallAdmission, PendingCall
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CollectorGroupFailureReason
from elspeth.contracts.errors import AuditIntegrityError, ExecutionError, RecordedReason, TransformErrorReason
from elspeth.contracts.node_state_context import SerializedCompletionMetadata
from elspeth.contracts.row_data import CallDataResult
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.batch_lineage import batch_retry_lineage_ids_on
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.collector_group_failure_holds import COLLECTOR_GROUP_FAILURE_TYPE
from elspeth.core.landscape.data_flow.errors import insert_batch_transform_errors_on
from elspeth.core.landscape.data_flow.serialization import record_transform_reason
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.execution import (
    ArtifactRepository,
    BatchRepository,
    CallAuditRepository,
    NodeStateRepository,
    OperationRepository,
    SinkEffectRepository,
    SourceCompletionReconciler,
)
from elspeth.core.landscape.execution.node_states import serialize_completion_metadata
from elspeth.core.landscape.execution.result_payloads import prepare_aggregation
from elspeth.core.landscape.lineage_frames import load_member_keys
from elspeth.core.landscape.model_loaders import (
    ArtifactLoader,
    BatchLoader,
    BatchMemberLoader,
    CallLoader,
    NodeStateLoader,
    OperationLoader,
    RoutingEventLoader,
    SinkEffectLoader,
    SinkEffectMemberLoader,
    SinkEffectStreamLoader,
)
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.scheduler.group_losses import group_member_candidates, group_member_witness_query
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    aggregation_result_outputs_table,
    aggregation_results_table,
    batch_members_table,
    batches_table,
    collector_group_failures_table,
    group_records_table,
    node_states_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    tokens_table,
)
from elspeth.core.payload_ledger.row_references import settle_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import recorded_on

if TYPE_CHECKING:
    from elspeth.contracts.errors import TransformSuccessReason
    from elspeth.contracts.node_state_context import NodeStateContext
    from elspeth.contracts.payload_store import PayloadStore

__all__ = ["ExecutionRepository", "GroupRecord"]


class _ReceiptProbeOutcome(Enum):
    """Declared result of the post-failure idempotency probe.

    ``PROBE_UNAVAILABLE`` is the probe's recorded failure result: the
    read-back store could not be queried (it just failed a write, so an
    unreadable store is expected there) — the caller then surfaces the
    ORIGINAL write failure. An ``AuditIntegrityError`` raised by receipt
    comparison is never converted into an outcome; it propagates.
    """

    MATCH = "match"
    NO_MATCH = "no_match"
    PROBE_UNAVAILABLE = "probe_unavailable"


@dataclass(frozen=True, slots=True)
class GroupRecord:
    """One ``group_records`` row (spec §4.3): the durable opener/roster-size
    witness minted for both FORK and EXPAND groups."""

    kind: FrameKind
    opener_token_id: str
    member_count: int
    # META-38: the group this RELEASE group closed; None for a real
    # fork/expand opener. The written release fact (`is_release_group`).
    closes_group_id: str | None


class ExecutionRepository:
    """Node state recording, external call tracking, and batch management.

    Compatibility facade over the execution components: every historical
    verb delegates to exactly one component. The components share the same
    :class:`LandscapeDB` and :class:`DatabaseOps` instances, so test seams
    that patch ``repo._db`` / ``repo._ops`` attributes remain effective.
    """

    def __init__(
        self,
        db: LandscapeDB,
        ops: DatabaseOps,
        *,
        node_state_loader: NodeStateLoader,
        routing_event_loader: RoutingEventLoader,
        call_loader: CallLoader,
        operation_loader: OperationLoader,
        batch_loader: BatchLoader,
        batch_member_loader: BatchMemberLoader,
        artifact_loader: ArtifactLoader,
        sink_effect_loader: SinkEffectLoader,
        sink_effect_member_loader: SinkEffectMemberLoader,
        sink_effect_stream_loader: SinkEffectStreamLoader,
        payload_store: PayloadStore | None = None,
    ) -> None:
        self._db = db
        self._ops = ops
        self._payload_store = payload_store
        self.node_states = NodeStateRepository(
            db,
            ops,
            node_state_loader=node_state_loader,
            routing_event_loader=routing_event_loader,
            payload_store=payload_store,
        )
        self.source_completion_recovery = SourceCompletionReconciler(db, node_states=self.node_states)
        self.calls = CallAuditRepository(db, ops, call_loader=call_loader, payload_store=payload_store)
        self.operations = OperationRepository(db, ops, operation_loader=operation_loader, payload_store=payload_store)
        self.batches = BatchRepository(db, ops, batch_loader=batch_loader, batch_member_loader=batch_member_loader)
        self.artifacts = ArtifactRepository(ops, artifact_loader=artifact_loader)
        self.sink_effects = SinkEffectRepository(
            db,
            ops,
            effect_loader=sink_effect_loader,
            member_loader=sink_effect_member_loader,
            stream_loader=sink_effect_stream_loader,
            payload_store=payload_store,
        )

    # ── Node state recording (NodeStateRepository) ─────────────────────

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
        """Begin recording a node state (token visiting a node)."""
        return self.node_states.begin_node_state(
            token_id,
            node_id,
            step_index,
            input_data,
            member_token=member_token,
            state_id=state_id,
            attempt=attempt,
            quarantined=quarantined,
            resume_checkpoint_id=resume_checkpoint_id,
        )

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
        """Insert an immediately completed node state in one audit transaction."""
        return self.node_states.record_completed_node_state(
            token_id,
            node_id,
            step_index,
            input_data,
            output_data,
            duration_ms,
            coordination_token=coordination_token,
            state_id=state_id,
            attempt=attempt,
            quarantined=quarantined,
            success_reason=success_reason,
            context_after=context_after,
        )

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
        """Insert an immediately completed node state on a caller-owned transaction."""
        return self.node_states.record_completed_node_state_on(
            conn,
            token_id,
            node_id,
            step_index,
            input_data,
            output_data,
            duration_ms,
            coordination_token=coordination_token,
            state_id=state_id,
            attempt=attempt,
            quarantined=quarantined,
            success_reason=success_reason,
            context_after=context_after,
        )

    def reconcile_source_completions_from_scheduler(
        self,
        *,
        coordination_token: CoordinationToken,
    ) -> int:
        """Repair fully witnessed pre-fix TS-02 source-completion gaps.

        The repair runs inside a leader-fenced transaction whose deadline is
        Landscape database time (ADR-047); no caller instant enters it.
        """
        return self.source_completion_recovery.reconcile(
            coordination_token=coordination_token,
        )

    def begin_node_states_many(
        self,
        entries: Sequence[tuple[str, str, int, Mapping[str, object]]],
        *,
        coordination_token: CoordinationToken,
    ) -> list[NodeStateOpen]:
        """Begin many node states in one audit transaction."""
        return self.node_states.begin_node_states_many(entries, coordination_token=coordination_token)

    @overload
    def complete_node_state(
        self,
        state_id: str,
        status: Literal[NodeStateStatus.PENDING],
        *,
        member_token: WorkerMembershipToken,
        output_data: Mapping[str, object] | list[Mapping[str, object]] | None = None,
        duration_ms: float | None = None,
        error: ExecutionError | TransformErrorReason | CoalesceFailureReason | RowUnionFailureReason | None = None,
        context_after: NodeStateContext | None = None,
    ) -> NodeStatePending: ...

    @overload
    def complete_node_state(
        self,
        state_id: str,
        status: Literal[NodeStateStatus.COMPLETED],
        *,
        member_token: WorkerMembershipToken,
        output_data: Mapping[str, object] | list[Mapping[str, object]] | None = None,
        duration_ms: float | None = None,
        error: ExecutionError | TransformErrorReason | CoalesceFailureReason | RowUnionFailureReason | None = None,
        success_reason: TransformSuccessReason | None = None,
        context_after: NodeStateContext | None = None,
        serialized_metadata: SerializedCompletionMetadata | None = None,
    ) -> NodeStateCompleted: ...

    @overload
    def complete_node_state(
        self,
        state_id: str,
        status: Literal[NodeStateStatus.FAILED],
        *,
        member_token: WorkerMembershipToken,
        output_data: Mapping[str, object] | list[Mapping[str, object]] | None = None,
        duration_ms: float | None = None,
        error: ExecutionError | TransformErrorReason | CoalesceFailureReason | RowUnionFailureReason | None = None,
        context_after: NodeStateContext | None = None,
        recorded_reason: RecordedReason | None = None,
        one_try: bool = False,
    ) -> NodeStateFailed: ...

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
        """Complete a node state (PENDING, COMPLETED, or FAILED). ``one_try`` asks once for a held lock."""
        return self.node_states.complete_node_state(
            state_id,
            status,
            member_token=member_token,
            output_data=output_data,
            duration_ms=duration_ms,
            error=error,
            success_reason=success_reason,
            context_after=context_after,
            serialized_metadata=serialized_metadata,
            recorded_reason=recorded_reason,
            one_try=one_try,
        )

    def get_node_state(self, state_id: str) -> NodeState | None:
        """Get a node state by ID."""
        return self.node_states.get_node_state(state_id)

    def source_state_id_for_current_state(self, *, source_run_id: str, current_state_id: str) -> str:
        """Read the exact source state for a replay row, including call-free followers."""
        return self.calls.source_state_id_for_current_state(source_run_id=source_run_id, current_state_id=current_state_id)

    def superseded_call_ids(self, *, run_id: str) -> frozenset[str]:
        """The calls that a later start or claim of the run made again."""
        return self.calls.superseded_call_ids(run_id=run_id)

    def get_max_node_state_attempts(self, run_id: str, token_ids: Sequence[str], *, step_index: int | None = None) -> dict[str, int]:
        """Max ``node_states.attempt`` per token (F1 resume attempt-offset derivation)."""
        return self.node_states.get_max_node_state_attempts(run_id, token_ids, step_index=step_index)

    def get_open_node_state_ids(
        self,
        run_id: str,
        *,
        node_ids: Sequence[str],
        token_ids: Sequence[str],
    ) -> dict[str, str]:
        """Outstanding (OPEN) node_state hold ids per token at the given nodes."""
        return self.node_states.get_open_node_state_ids(run_id, node_ids=node_ids, token_ids=token_ids)

    def row_id_for_token(self, *, run_id: str, token_id: str) -> str | None:
        """Return the durable row_id for one token, or None if it never minted.

        Mirrors :meth:`BarrierRestoreReadModel.row_id_for_token` for callers
        that construct the barrier-intake coordinator with this compatibility
        facade instead of the narrower read model; it resolves the row-scoped
        ``scope_row_id`` for its two group-loss replay fires — the row_union
        completion and the coalesce merge (spec §5/§6.2).
        """
        query = select(tokens_table.c.row_id).where(
            tokens_table.c.token_id == token_id,
            tokens_table.c.run_id == run_id,
        )
        row = self._ops.execute_fetchone(query)
        return None if row is None else str(row.row_id)

    def resolve_group_member_token(self, *, run_id: str, kind: FrameKind, group_id: str, member_key: str) -> str:
        """Resolve the LIVE token at one frame — the token that currently
        carries this group member (WS3 Task 6 fix round 2, Ruling 42; final
        review F1).

        The honest identity for an ESCALATED group loss is the token that
        WAS the lost outer member — not whichever inner sibling's failure
        happened to notice the loss first. A candidate's last non-release
        frame must be this member. A collector's successor carries the
        release group as provenance, while a descendant of an open fork
        or expansion still belongs to that inner group.

        More than one token can legitimately terminate at a frame: every
        successful inner closer MINTS a successor whose lineage is the
        popped remaining path (`coalesce_tokens` / `collect_tokens` in
        data_flow/tokens.py), so after an inner merge inside branch ``b``
        both the original branch token and the merged token terminate at
        ``b``'s frame — and a sequential fork→merge→fork→merge chain in one
        branch stacks a successor per merge. The member is then carried by
        the LATEST successor, and that succession is a structural fact the
        closer itself recorded: the merged token's `token_parents` rows lead
        back through the consumed members to the token it superseded. A
        candidate that is an ANCESTOR of another candidate has therefore
        been consumed at this frame and is dropped; exactly one candidate
        must remain. Two candidates with no ancestry between them are
        genuinely ambiguous and still fail closed. Reads
        `token_lineage_frames` via `ix_token_lineage_frames_group` plus a
        bounded upward `token_parents` walk; mints no new schema.

        Raises `AuditIntegrityError` if zero or more than one live token
        remains — both are lineage corruption for a frame
        `_first_bound_frame` resolved against the group-binding registry,
        which requires the frame to have actually been minted.
        """
        query = group_member_candidates(run_id=run_id, kind=kind, group_id=group_id, member_key=member_key)
        terminating = sorted(str(row.token_id) for row in self._ops.execute_fetchall(query))
        superseded = self._ancestors_among(run_id=run_id, token_ids=terminating) if len(terminating) > 1 else set()
        live = [token_id for token_id in terminating if token_id not in superseded]
        if len(live) != 1:
            raise AuditIntegrityError(
                f"resolve_group_member_token: expected exactly one live token whose own lineage path "
                f"terminates at group_id={group_id!r} member_key={member_key!r} (run_id={run_id!r}), "
                f"found {len(live)}: {live!r} (terminating={terminating!r}, superseded={sorted(superseded)!r})"
            )
        return live[0]

    def _ancestors_among(self, *, run_id: str, token_ids: Sequence[str]) -> set[str]:
        """The subset of ``token_ids`` that is an ANCESTOR (via
        `token_parents`, transitively) of another member of ``token_ids``.
        One upward walk from the whole set; every hop is a fork or a closer
        mint, so the walk is bounded by lineage depth."""
        candidates = set(token_ids)
        visited: set[str] = set()
        ancestors: set[str] = set()
        frontier = set(candidates)
        while frontier:
            visited |= frontier
            query = select(token_parents_table.c.parent_token_id).where(
                token_parents_table.c.run_id == run_id,
                token_parents_table.c.token_id.in_(sorted(frontier)),
            )
            parents = {str(row.parent_token_id) for row in self._ops.execute_fetchall(query)}
            ancestors |= parents
            frontier = parents - visited
        return candidates & ancestors

    def get_group_record(self, *, run_id: str, group_id: str) -> GroupRecord | None:
        """Read one ``group_records`` row (spec §4.3: mints for BOTH FORK and
        EXPAND openers). ``None`` means the ledger references a group the
        audit trail never minted."""
        query = select(
            group_records_table.c.kind,
            group_records_table.c.opener_token_id,
            group_records_table.c.member_count,
            group_records_table.c.closes_group_id,
        ).where(
            group_records_table.c.run_id == run_id,
            group_records_table.c.group_id == group_id,
        )
        row = self._ops.execute_fetchone(query)
        if row is None:
            return None
        return GroupRecord(
            kind=FrameKind(row.kind),
            opener_token_id=str(row.opener_token_id),
            member_count=int(row.member_count),
            closes_group_id=None if row.closes_group_id is None else str(row.closes_group_id),
        )

    def get_collector_group_failures_for_run(self, run_id: str) -> list[Any]:
        """Read immutable collector-group verdicts for audit export."""
        return self._ops.execute_fetchall(
            select(collector_group_failures_table)
            .where(collector_group_failures_table.c.run_id == run_id)
            .order_by(collector_group_failures_table.c.group_id)
        )

    def any_member_token_for_group(self, *, run_id: str, group_id: str) -> str | None:
        """An arbitrary token whose lineage passes through ``group_id``
        (escalation's enclosing-frame walk, spec §6.3): bound-region SESE
        nesting guarantees every member of a group shares the same
        enclosing prefix, so ONE witness token is sufficient — ``None``
        means the group minted no frames at all."""
        row = self._ops.execute_fetchone(group_member_witness_query(run_id=run_id, group_id=group_id))
        return None if row is None else str(row.token_id)

    def member_keys_for_group(self, *, run_id: str, group_id: str) -> tuple[str, ...]:
        """DISTINCT ``member_key`` values minted for one group (EXPAND roster
        derivation, spec §5): the runtime-minted roster, unlike a FORK
        binding's static ``member_roster``. Sorted for deterministic
        iteration; callers cross-check the count against ``group_records.
        member_count``."""
        query = (
            select(token_lineage_frames_table.c.member_key)
            .where(
                token_lineage_frames_table.c.run_id == run_id,
                token_lineage_frames_table.c.group_id == group_id,
            )
            .distinct()
        )
        rows = self._ops.execute_fetchall(query)
        return tuple(sorted(load_member_keys(rows, run_id=run_id, group_id=group_id)))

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
        """Record one complete one-route decision for a state.

        Fork/multi-destination decisions must use ``record_routing_events``
        with every route in one call. ``routing_group_id`` and ``ordinal``
        are explicit/legacy retry identities, not permission to append routes
        through sequential calls.
        """
        return self.node_states.record_routing_event(
            state_id,
            edge_id,
            mode,
            reason,
            member_token=member_token,
            event_id=event_id,
            routing_group_id=routing_group_id,
            ordinal=ordinal,
            reason_ref=reason_ref,
            recorded_reason=recorded_reason,
        )

    def record_routing_events(
        self,
        state_id: str,
        routes: list[RoutingSpec],
        reason: RoutingReason | None = None,
        *,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
    ) -> list[RoutingEvent]:
        """Atomically record one complete fork/multi-destination decision."""
        return self.node_states.record_routing_events(state_id, routes, reason, member_token=member_token, work_item=work_item)

    # ── Call recording (CallAuditRepository) ───────────────────────────

    def allocate_call_index(
        self, state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem, first_http_count: int = 0
    ) -> int:
        """Allocate next call index for a state_id (thread-safe)."""
        return self.calls.allocate_call_index(state_id, member_token=member_token, work_item=work_item, first_http_count=first_http_count)

    def begin_call(self, **admission: Unpack[CallAdmission]) -> PendingCall:
        return self.calls.begin_call(**admission)

    def record_call(
        self,
        state_id: str,
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: CallEffect | None = None,
        limiter_wait_ms: float | None = None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        request_ref: str | None = None,
        response_ref: str | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        source_call_id: str | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
    ) -> Call:
        """Record an external call for a node state."""
        return self.calls.record_call(
            state_id,
            call_index,
            call_type,
            status,
            request_data,
            response_data,
            error,
            latency_ms=latency_ms,
            effect_class=effect_class,
            limiter_wait_ms=limiter_wait_ms,
            member_token=member_token,
            work_item=work_item,
            request_ref=request_ref,
            response_ref=response_ref,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            token_usage=token_usage,
            source_call_id=source_call_id,
            call_id=call_id,
            created_at=created_at,
        )

    # === Operations (Source/Sink I/O) ===

    def begin_operation(
        self,
        node_id: str,
        operation_type: OperationType,
        *,
        coordination_token: CoordinationToken,
        input_data: Mapping[str, object] | None = None,
        sink_effect_id: str | None = None,
    ) -> Operation:
        """Begin an operation for source/sink I/O."""
        return self.operations.begin_operation(
            node_id,
            operation_type,
            coordination_token=coordination_token,
            input_data=input_data,
            sink_effect_id=sink_effect_id,
        )

    def complete_operation(
        self,
        operation_id: str,
        status: Literal["completed", "failed"],
        *,
        coordination_token: CoordinationToken,
        output_data: Mapping[str, object] | None = None,
        error: str | None = None,
        duration_ms: float | None = None,
    ) -> None:
        """Complete an operation."""
        return self.operations.complete_operation(
            operation_id,
            status,
            coordination_token=coordination_token,
            output_data=output_data,
            error=error,
            duration_ms=duration_ms,
        )

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: CoordinationToken) -> int:
        """Allocate next call index for an operation_id (thread-safe)."""
        return self.calls.allocate_operation_call_index(operation_id, coordination_token=coordination_token)

    def record_operation_call(
        self,
        operation_id: str,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: CallEffect | None = None,
        limiter_wait_ms: float | None = None,
        coordination_token: CoordinationToken,
        call_index: int | None = None,
        request_ref: str | None = None,
        response_ref: str | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        source_call_id: str | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
    ) -> Call:
        """Record an external call made during an operation."""
        return self.calls.record_operation_call(
            operation_id,
            call_type,
            status,
            request_data,
            response_data,
            error,
            latency_ms=latency_ms,
            effect_class=effect_class,
            limiter_wait_ms=limiter_wait_ms,
            coordination_token=coordination_token,
            call_index=call_index,
            request_ref=request_ref,
            response_ref=response_ref,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            token_usage=token_usage,
            source_call_id=source_call_id,
            call_id=call_id,
            created_at=created_at,
        )

    def record_verification_decision(
        self,
        *,
        current_run_id: str,
        current_call_id: str,
        source_run_id: str,
        source_call_id: str | None,
        is_match: bool | None,
        differences_json: str,
        coordination_token: CoordinationToken,
    ) -> CallVerification:
        return self.calls.record_verification_decision(
            current_run_id=current_run_id,
            current_call_id=current_call_id,
            source_run_id=source_run_id,
            source_call_id=source_call_id,
            is_match=is_match,
            differences_json=differences_json,
            coordination_token=coordination_token,
        )

    def get_verification_decision(self, current_call_id: str) -> CallVerification | None:
        return self.calls.get_verification_decision(current_call_id)

    def get_verification_decisions_for_run(self, current_run_id: str) -> list[CallVerification]:
        return self.calls.get_verification_decisions_for_run(current_run_id)

    def iter_verification_decisions_for_run(self, current_run_id: str, *, batch_size: int) -> Iterator[CallVerification]:
        return self.calls.iter_verification_decisions_for_run(current_run_id, batch_size=batch_size)

    def get_verification_decisions_for_calls(self, current_run_id: str, current_call_ids: Collection[str]) -> list[CallVerification]:
        return self.calls.get_verification_decisions_for_calls(current_run_id, current_call_ids)

    def get_all_calls_for_run(self, run_id: str) -> list[Call]:
        """Return both state-parented and operation-parented calls for finalization."""
        return self.calls.get_all_calls_for_run(run_id)

    def find_call_for_current_parent(
        self,
        *,
        source_run_id: str,
        call_type: CallType,
        request_hash: str | None,
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> Call | None:
        return self.calls.find_call_for_current_parent(
            source_run_id=source_run_id,
            call_type=call_type,
            request_hash=request_hash,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
            current_call_index=current_call_index,
        )

    def list_source_calls_for_current_parent(
        self,
        *,
        source_run_id: str,
        call_type: CallType,
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> list[Call]:
        return self.calls.list_source_calls_for_current_parent(
            source_run_id=source_run_id,
            call_type=call_type,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
        )

    def get_call_request_data(self, call_id: str) -> CallDataResult:
        return self.calls.get_call_request_data(call_id)

    def get_operation(self, operation_id: str) -> Operation | None:
        """Get an operation by ID."""
        return self.operations.get_operation(operation_id)

    def get_operation_calls(self, operation_id: str) -> list[Call]:
        """Get external calls for an operation."""
        return self.calls.get_operation_calls(operation_id)

    def get_operations_for_run(self, run_id: str) -> list[Operation]:
        """Get all operations for a run."""
        return self.operations.get_operations_for_run(run_id)

    def get_all_operation_calls_for_run(self, run_id: str) -> list[Call]:
        """Get all operation-parented calls for a run (batch query)."""
        return self.calls.get_all_operation_calls_for_run(run_id)

    def find_call_by_request_hash(
        self,
        run_id: str,
        call_type: CallType,
        request_hash: str,
        *,
        sequence_index: int = 0,
    ) -> Call | None:
        """Find a call by its request hash within a run (replay lookup)."""
        return self.calls.find_call_by_request_hash(run_id, call_type, request_hash, sequence_index=sequence_index)

    def get_call_response_data(self, call_id: str) -> CallDataResult:
        """Retrieve the response data for a call with explicit state."""
        return self.calls.get_call_response_data(call_id)

    # ── Batch recording (BatchRepository) ──────────────────────────────

    def create_batch(
        self,
        aggregation_node_id: str,
        *,
        coordination_token: CoordinationToken,
        batch_id: str | None = None,
        attempt: int = 0,
    ) -> Batch:
        """Create a new batch for aggregation."""
        return self.batches.create_batch(aggregation_node_id, coordination_token=coordination_token, batch_id=batch_id, attempt=attempt)

    def update_batch_status(
        self,
        batch_id: str,
        status: BatchStatus,
        *,
        coordination_token: CoordinationToken,
        trigger_type: TriggerType | None = None,
        trigger_reason: str | None = None,
        state_id: str | None = None,
    ) -> None:
        """Update batch status."""
        return self.batches.update_batch_status(
            batch_id,
            status,
            coordination_token=coordination_token,
            trigger_type=trigger_type,
            trigger_reason=trigger_reason,
            state_id=state_id,
        )

    def complete_batch(
        self,
        batch_id: str,
        status: BatchStatus,
        *,
        coordination_token: CoordinationToken,
        trigger_type: TriggerType | None = None,
        trigger_reason: str | None = None,
        state_id: str | None = None,
    ) -> Batch:
        """Complete a batch."""
        return self.batches.complete_batch(
            batch_id,
            status,
            coordination_token=coordination_token,
            trigger_type=trigger_type,
            trigger_reason=trigger_reason,
            state_id=state_id,
        )

    def _probe_existing_aggregation_receipt(
        self,
        *,
        state_id: str,
        batch_id: str,
        receipt_is_exact: Callable[..., bool],
    ) -> _ReceiptProbeOutcome:
        """Post-failure idempotency probe for ``complete_aggregation_result``.

        Returns ``MATCH`` when an exact receipt already exists (the failed
        write was a replay), ``NO_MATCH`` when it does not, and
        ``PROBE_UNAVAILABLE`` when the store cannot be read at all — the
        declared failure result the caller answers by surfacing the ORIGINAL
        write failure. ``AuditIntegrityError`` from ``receipt_is_exact``
        (a detected receipt divergence) propagates; it is never an outcome.
        """
        try:
            exact = self._aggregation_receipt_is_recorded(state_id=state_id, batch_id=batch_id, receipt_is_exact=receipt_is_exact)
        except SQLAlchemyError:
            return _ReceiptProbeOutcome.PROBE_UNAVAILABLE
        return _ReceiptProbeOutcome.MATCH if exact else _ReceiptProbeOutcome.NO_MATCH

    def _aggregation_receipt_is_recorded(self, *, state_id: str, batch_id: str, receipt_is_exact: Callable[..., bool]) -> bool:
        """Whether the store holds this exact receipt. A store that cannot be read raises its own error."""
        with self._db.read_only_connection() as conn:
            state = conn.execute(
                select(
                    node_states_table.c.status,
                    node_states_table.c.output_hash,
                    node_states_table.c.duration_ms,
                    node_states_table.c.success_reason_json,
                    node_states_table.c.context_after_json,
                ).where(node_states_table.c.state_id == state_id)
            ).one_or_none()
            batch = conn.execute(
                select(
                    batches_table.c.status,
                    batches_table.c.aggregation_state_id,
                    batches_table.c.trigger_type,
                    batches_table.c.trigger_reason,
                ).where(batches_table.c.batch_id == batch_id)
            ).one_or_none()
            return state is not None and batch is not None and receipt_is_exact(conn, state=state, batch=batch)

    def complete_aggregation_result(
        self,
        *,
        batch_id: str,
        coordination_token: CoordinationToken,
        aggregation_node_id: str,
        state_id: str,
        trigger_type: TriggerType,
        output_mode: OutputMode,
        output_rows: Sequence[PipelineRow],
        output_shape: str,
        output_hash: str,
        members: Sequence[AggregationResultMember],
        expansion_parent_token_id: str | None,
        duration_ms: float,
        success_reason_json: str | None,
        context_after: NodeStateContext,
    ) -> AggregationResultReceipt:
        """Atomically complete node, batch, and durable aggregation output.

        The caller has validated and serialised the success reason. It is stored as given.
        """
        run_id = coordination_token.run_id
        if type(output_mode) is not OutputMode:
            raise AuditIntegrityError("aggregation result receipt requires a nominal OutputMode")
        rows = tuple(output_rows)
        receipt_members = tuple(members)
        if not receipt_members:
            raise AuditIntegrityError("aggregation result receipt requires ordered members")
        if any(item.member_ref.run_id != run_id for item in receipt_members):
            raise AuditIntegrityError("aggregation result receipt members cross run identity")
        member_token_ids = tuple(item.member_ref.token_id for item in receipt_members)
        if len(set(member_token_ids)) != len(member_token_ids):
            raise AuditIntegrityError("aggregation result receipt contains duplicate members")
        for ordinal, item in enumerate(receipt_members):
            expected_error_hash = sha256(f"quarantined_in_batch:{batch_id}:{ordinal}".encode()).hexdigest()[:16]
            if item.action is AggregationMemberAction.QUARANTINE:
                if item.error_hash != expected_error_hash:
                    raise AuditIntegrityError("aggregation result receipt contains a divergent quarantine action")
            elif item.error_hash is not None:
                raise AuditIntegrityError("non-quarantine aggregation result member action forbids error_hash")

        if output_mode is OutputMode.TRANSFORM:
            if rows:
                if output_shape not in {"single", "multi"}:
                    raise AuditIntegrityError("non-empty transform aggregation result requires single or multi shape")
                if output_shape == "single" and len(rows) != 1:
                    raise AuditIntegrityError("single aggregation result receipt requires exactly one output row")
                if any(
                    item.action not in {AggregationMemberAction.CONSUME_BATCH, AggregationMemberAction.QUARANTINE}
                    for item in receipt_members
                ):
                    raise AuditIntegrityError("non-empty transform aggregation result has an illegal member action")
                first_consumed_token_id = next(
                    (item.member_ref.token_id for item in receipt_members if item.action is AggregationMemberAction.CONSUME_BATCH),
                    None,
                )
                if expansion_parent_token_id != first_consumed_token_id or first_consumed_token_id is None:
                    raise AuditIntegrityError("aggregation result expansion parent is not its first consumed batch member")
            else:
                if output_shape != "empty" or expansion_parent_token_id is not None:
                    raise AuditIntegrityError("empty transform aggregation result requires empty shape and no expansion parent")
                if any(
                    item.action not in {AggregationMemberAction.DROP_FILTERED, AggregationMemberAction.QUARANTINE}
                    for item in receipt_members
                ):
                    raise AuditIntegrityError("empty transform aggregation result has an illegal member action")
        elif rows:
            if output_shape != "multi" or len(rows) != len(receipt_members) or expansion_parent_token_id is not None:
                raise AuditIntegrityError(
                    "non-empty passthrough aggregation result requires multi shape, one output per member, and no expansion parent"
                )
            if any(item.action is not AggregationMemberAction.CONTINUE_PASSTHROUGH for item in receipt_members):
                raise AuditIntegrityError("non-empty passthrough aggregation result has an illegal member action")
        else:
            if output_shape != "empty" or expansion_parent_token_id is not None:
                raise AuditIntegrityError("empty passthrough aggregation result requires empty shape and no expansion parent")
            if any(item.action is not AggregationMemberAction.DROP_FILTERED for item in receipt_members):
                raise AuditIntegrityError("empty passthrough aggregation result has an illegal member action")

        output_data: Mapping[str, object] | list[Mapping[str, object]]
        if output_shape == "single":
            output_data = rows[0].to_dict()
        else:
            output_data = [row.to_dict() for row in rows]
        if stable_hash(output_data) != output_hash:
            raise AuditIntegrityError("aggregation result receipt output hash disagrees with output rows")

        if rows and self._payload_store is None:
            raise AuditIntegrityError("aggregation result rows require a payload store")
        payload_bytes = tuple(
            checkpoint_dumps({"data": row.to_dict(), "contract": row.contract.to_checkpoint_format()}).encode("utf-8") for row in rows
        )
        expected_refs = tuple(sha256(payload).hexdigest() for payload in payload_bytes)
        sites = prepare_aggregation(
            self._db,
            self._payload_store,
            coordination_token,
            batch_id=batch_id,
            node_id=aggregation_node_id,
            token_ids=member_token_ids if output_mode is OutputMode.PASSTHROUGH else (expansion_parent_token_id,) * len(rows),
            batch_token_ids=() if output_mode is OutputMode.PASSTHROUGH else member_token_ids,
            rows=rows,
            payloads=payload_bytes,
            refs=expected_refs,
        )

        expected_member_rows = tuple(
            (ordinal, item.member_ref.token_id, item.action.value, item.error_hash) for ordinal, item in enumerate(receipt_members)
        )
        metadata = SerializedCompletionMetadata(
            success_reason_json=success_reason_json, context_after_json=canonical_json(context_after.to_dict())
        )

        wrote_uses = False

        def existing_receipt_is_exact(conn: Connection, *, state: Any, batch: Any) -> bool:
            header = conn.execute(select(aggregation_results_table).where(aggregation_results_table.c.batch_id == batch_id)).one_or_none()
            if header is None:
                return False
            exact_header = (
                header.run_id == run_id
                and header.aggregation_state_id == state_id
                and header.output_mode == output_mode.value
                and header.output_shape == output_shape
                and header.output_hash == output_hash
                and header.expansion_parent_token_id == expansion_parent_token_id
            )
            exact_completion = (
                state.status == NodeStateStatus.COMPLETED.value
                and state.output_hash == output_hash
                and state.duration_ms == duration_ms
                and state.success_reason_json == metadata.success_reason_json
                and state.context_after_json == metadata.context_after_json
                and batch.status == BatchStatus.COMPLETED.value
                and batch.aggregation_state_id == state_id
                and batch.trigger_type == trigger_type.value
                and batch.trigger_reason is None
            )
            output_rows = tuple(
                (int(row.ordinal), str(row.token_data_ref))
                for row in conn.execute(
                    select(aggregation_result_outputs_table)
                    .where(aggregation_result_outputs_table.c.batch_id == batch_id)
                    .order_by(aggregation_result_outputs_table.c.ordinal)
                )
            )
            member_rows = tuple(
                (int(row.ordinal), str(row.token_id), str(row.action), row.error_hash)
                for row in conn.execute(
                    select(aggregation_result_members_table)
                    .where(aggregation_result_members_table.c.batch_id == batch_id)
                    .order_by(aggregation_result_members_table.c.ordinal)
                )
            )
            if not (
                exact_header and exact_completion and output_rows == tuple(enumerate(expected_refs)) and member_rows == expected_member_rows
            ):
                raise AuditIntegrityError(f"aggregation result receipt retry diverges for batch_id={batch_id}")
            if sites:
                assert isinstance(self._payload_store, RunPayloadStore)
                settle_on(conn, self._payload_store, sites, prior=True)
                if wrote_uses:
                    facts = {fact for uses in sites.values() for fact in uses}
                    if recorded_on(conn, facts) != facts:
                        raise AuditIntegrityError("Unconfirmed aggregation result payload uses")
            return True

        receipt = AggregationResultReceipt(
            batch_id=batch_id,
            run_id=run_id,
            aggregation_state_id=state_id,
            output_mode=output_mode.value,
            output_shape=output_shape,
            output_hash=output_hash,
            output_refs=expected_refs,
            members=receipt_members,
            expansion_parent_token_id=expansion_parent_token_id,
        )
        write_body_completed = False
        try:
            with fenced_leader_transaction(
                self._db.engine,
                token=coordination_token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="complete_aggregation_result",
            ) as conn:
                self._lock_verdict_members_on(conn, run_id=run_id, member_token_ids=member_token_ids, subject="aggregation result receipt")
                state = conn.execute(
                    select(
                        node_states_table.c.run_id,
                        node_states_table.c.node_id,
                        node_states_table.c.status,
                        node_states_table.c.output_hash,
                        node_states_table.c.duration_ms,
                        node_states_table.c.success_reason_json,
                        node_states_table.c.context_after_json,
                    )
                    .where(node_states_table.c.state_id == state_id)
                    .with_for_update(of=node_states_table)
                ).one_or_none()
                if state is None or state.run_id != run_id or state.node_id != aggregation_node_id:
                    raise AuditIntegrityError("aggregation result receipt references a missing, foreign, or wrong-node state")
                batch = conn.execute(
                    select(
                        batches_table.c.run_id,
                        batches_table.c.aggregation_node_id,
                        batches_table.c.status,
                        batches_table.c.aggregation_state_id,
                        batches_table.c.expansion_group_id,
                        batches_table.c.retry_of_batch_id,
                        batches_table.c.trigger_type,
                        batches_table.c.trigger_reason,
                    )
                    .where(batches_table.c.batch_id == batch_id)
                    .with_for_update(of=batches_table)
                ).one_or_none()
                if batch is None or batch.run_id != run_id or batch.aggregation_node_id != aggregation_node_id:
                    raise AuditIntegrityError("aggregation result receipt references a missing, foreign, or wrong-node batch")
                batch_member_rows = conn.execute(
                    select(batch_members_table.c.token_id)
                    .where(batch_members_table.c.batch_id == batch_id)
                    .where(batch_members_table.c.run_id == run_id)
                    .order_by(batch_members_table.c.ordinal)
                ).all()
                member_ids = tuple(str(row.token_id) for row in batch_member_rows)
                if member_ids != member_token_ids:
                    raise AuditIntegrityError("aggregation result receipt members do not match exact ordered batch membership")
                exact = existing_receipt_is_exact(conn, state=state, batch=batch)
                if not exact:
                    if (
                        state.status != NodeStateStatus.OPEN.value
                        or batch.status != BatchStatus.EXECUTING.value
                        or batch.aggregation_state_id not in (None, state_id)
                        or batch.expansion_group_id is not None
                    ):
                        raise AuditIntegrityError("aggregation result receipt requires an OPEN state and unclaimed EXECUTING batch")
                    self._require_live_unterminated_members_on(
                        conn,
                        run_id=run_id,
                        batch_id=batch_id,
                        aggregation_node_id=aggregation_node_id,
                        retry_of_batch_id=batch.retry_of_batch_id,
                        member_token_ids=member_token_ids,
                        subject="aggregation result receipt",
                    )

                    self.node_states.complete_node_state_on(
                        run_id=coordination_token.run_id,
                        state_id=state_id,
                        status=NodeStateStatus.COMPLETED,
                        output_data=output_data,
                        duration_ms=duration_ms,
                        serialized_metadata=metadata,
                        conn=conn,
                    )
                    self.batches.complete_batch_on(
                        run_id=coordination_token.run_id,
                        batch_id=batch_id,
                        status=BatchStatus.COMPLETED,
                        trigger_type=trigger_type,
                        state_id=state_id,
                        conn=conn,
                    )
                    inserted_batch_id = conn.execute(
                        aggregation_results_table.insert()
                        .values(
                            batch_id=batch_id,
                            run_id=coordination_token.run_id,
                            aggregation_state_id=state_id,
                            output_mode=output_mode.value,
                            output_shape=output_shape,
                            output_hash=output_hash,
                            expansion_parent_token_id=expansion_parent_token_id,
                            created_at=now(),
                        )
                        .returning(aggregation_results_table.c.batch_id)
                    ).scalar_one()
                    if inserted_batch_id != batch_id:
                        raise AuditIntegrityError("aggregation result receipt INSERT returned the wrong batch identity")
                    if expected_refs:
                        inserted_ordinals = (
                            conn.execute(
                                aggregation_result_outputs_table.insert().returning(aggregation_result_outputs_table.c.ordinal),
                                [
                                    {
                                        "batch_id": batch_id,
                                        "run_id": coordination_token.run_id,
                                        "ordinal": ordinal,
                                        "token_data_ref": token_data_ref,
                                    }
                                    for ordinal, token_data_ref in enumerate(expected_refs)
                                ],
                            )
                            .scalars()
                            .all()
                        )
                        if sorted(inserted_ordinals) != list(range(len(expected_refs))):
                            raise AuditIntegrityError("aggregation result output INSERT returned the wrong ordinals")
                        stored = conn.execute(
                            select(aggregation_result_outputs_table)
                            .where(aggregation_result_outputs_table.c.batch_id == batch_id)
                            .order_by(aggregation_result_outputs_table.c.ordinal)
                            .limit(len(expected_refs) + 1)
                        )
                        if tuple((row.run_id, row.ordinal, row.token_data_ref) for row in stored) != tuple(
                            (run_id, ordinal, digest) for ordinal, digest in enumerate(expected_refs)
                        ):
                            raise AuditIntegrityError("Stored aggregation result payload differs from its intended role")
                        if sites:
                            assert isinstance(self._payload_store, RunPayloadStore)
                            settle_on(conn, self._payload_store, sites, prior=False)
                        wrote_uses = True
                    if receipt_members:
                        inserted_ordinals = (
                            conn.execute(
                                aggregation_result_members_table.insert().returning(aggregation_result_members_table.c.ordinal),
                                [
                                    {
                                        "batch_id": batch_id,
                                        "run_id": coordination_token.run_id,
                                        "ordinal": ordinal,
                                        "token_id": item.member_ref.token_id,
                                        "action": item.action.value,
                                        "error_hash": item.error_hash,
                                    }
                                    for ordinal, item in enumerate(receipt_members)
                                ],
                            )
                            .scalars()
                            .all()
                        )
                        if sorted(inserted_ordinals) != list(range(len(receipt_members))):
                            raise AuditIntegrityError("aggregation result member INSERT returned the wrong ordinals")
                write_body_completed = True
        except SQLAlchemyError as exc:
            # AuditIntegrityError from the probe's receipt comparison is a
            # detected Tier-1 divergence: it PROPAGATES (with this write
            # failure as its context) instead of being reclassified into the
            # generic record/post-commit error below.
            probe = self._probe_existing_aggregation_receipt(
                state_id=state_id,
                batch_id=batch_id,
                receipt_is_exact=existing_receipt_is_exact,
            )
            if probe is _ReceiptProbeOutcome.MATCH:
                return receipt
            error_type = LandscapePostCommitError if write_body_completed else LandscapeRecordError
            raise error_type(f"complete_aggregation_result failed for batch_id={batch_id}: {type(exc).__name__}") from exc
        try:
            if not self._aggregation_receipt_is_recorded(state_id=state_id, batch_id=batch_id, receipt_is_exact=existing_receipt_is_exact):
                raise AuditIntegrityError("aggregation result receipt could not be read after commit")
        except (SQLAlchemyError, AuditIntegrityError) as exc:
            raise LandscapePostCommitError(f"aggregation result receipt {batch_id!r} failed exact post-commit readback") from exc
        return receipt

    @staticmethod
    def _require_live_unterminated_members_on(
        conn: Connection,
        *,
        run_id: str,
        batch_id: str,
        aggregation_node_id: str,
        retry_of_batch_id: str | None,
        member_token_ids: Sequence[str],
        subject: str,
    ) -> None:
        """Refuse to complete a flush unless every member is still live in this batch's lineage.

        Shared by the two flush verdicts (``complete_aggregation_result`` and
        ``complete_aggregation_failure``). The members' live BUFFERED
        acceptances keep the ORIGINAL batch_id across crash-retry (retry
        batches copy members but never rewrite immutable acceptance history),
        so the liveness proof binds against the durable retry lineage; a member
        that already has a terminal outcome cannot be completed a second time.
        """
        lineage_batch_ids = batch_retry_lineage_ids_on(
            conn,
            batch_id=batch_id,
            run_id=run_id,
            aggregation_node_id=aggregation_node_id,
            retry_of_batch_id=retry_of_batch_id,
        )
        # A batch has no row cap, so the member reads run in chunks of the
        # shared bind budget; the retry-lineage filter is applied to the read
        # rows rather than bound, keeping every chunk's bind count fixed.
        lineage = frozenset(lineage_batch_ids)
        live_rows = [
            row
            for chunk in bind_budget_chunks(member_token_ids)
            for row in conn.execute(
                select(token_outcomes_table.c.token_id, token_outcomes_table.c.batch_id)
                .where(token_outcomes_table.c.run_id == run_id)
                .where(token_outcomes_table.c.token_id.in_(chunk))
                .where(token_outcomes_table.c.completed == 0)
                .where(token_outcomes_table.c.path == TerminalPath.BUFFERED.value)
            ).all()
            if row.batch_id in lineage
        ]
        if tuple(sorted(str(row.token_id) for row in live_rows)) != tuple(sorted(member_token_ids)):
            raise AuditIntegrityError(f"{subject} requires one live BUFFERED outcome for every member within the batch retry lineage")
        terminal_rows = [
            row
            for chunk in bind_budget_chunks(member_token_ids)
            for row in conn.execute(
                select(token_outcomes_table.c.token_id)
                .where(token_outcomes_table.c.run_id == run_id)
                .where(token_outcomes_table.c.token_id.in_(chunk))
                .where(token_outcomes_table.c.completed == 1)
            ).all()
        ]
        if terminal_rows:
            terminal_token_ids = sorted(str(row.token_id) for row in terminal_rows)
            raise AuditIntegrityError(f"{subject} members already have terminal outcomes: {terminal_token_ids!r}")

    @staticmethod
    def _validate_verdict_members(member_refs: Sequence[TokenRef], *, run_id: str, subject: str) -> tuple[str, ...]:
        """The ordered member token ids of a failure verdict, refused when empty, repeated or cross-run.

        Shared by the two group failure verdicts (``complete_aggregation_failure``
        and ``complete_collector_failure``).
        """
        member_token_ids = tuple(ref.token_id for ref in member_refs)
        if not member_token_ids:
            raise AuditIntegrityError(f"{subject} requires ordered members")
        if any(ref.run_id != run_id for ref in member_refs):
            raise AuditIntegrityError(f"{subject} members cross run identity")
        if len(set(member_token_ids)) != len(member_token_ids):
            raise AuditIntegrityError(f"{subject} contains duplicate members")
        return member_token_ids

    @staticmethod
    def _lock_verdict_members_on(conn: Connection, *, run_id: str, member_token_ids: Sequence[str], subject: str) -> None:
        """Lock a flush verdict's member tokens, refusing a missing or foreign one.

        A batch or collector group has no row cap, so the lock read runs in
        ascending chunks of the shared bind budget on the caller's connection:
        every id in chunk N sorts before every id in chunk N+1, which keeps the
        global ``tokens.token_id`` lock order.
        """
        token_rows = [
            row
            for chunk in bind_budget_chunks(sorted(member_token_ids))
            for row in conn.execute(
                select(tokens_table.c.token_id, tokens_table.c.run_id)
                .where(tokens_table.c.token_id.in_(chunk))
                .order_by(tokens_table.c.token_id)
                .with_for_update(of=tokens_table)
            ).all()
        ]
        if {(str(row.token_id), str(row.run_id)) for row in token_rows} != {(token_id, run_id) for token_id in member_token_ids}:
            raise AuditIntegrityError(f"{subject} references a missing or foreign member token")

    @staticmethod
    def _lock_verdict_state_on(conn: Connection, *, run_id: str, state_id: str, node_id: str, subject: str) -> tuple[str, str]:
        """Lock one node_state a failure verdict completes; return its (status, token_id).

        Refuses a state that is missing, belongs to another run, or sits at
        another node.
        """
        state = conn.execute(
            select(node_states_table.c.run_id, node_states_table.c.node_id, node_states_table.c.status, node_states_table.c.token_id)
            .where(node_states_table.c.state_id == state_id)
            .with_for_update(of=node_states_table)
        ).one_or_none()
        if state is None or state.run_id != run_id or state.node_id != node_id:
            raise AuditIntegrityError(f"{subject} references a missing, foreign, or wrong-node state")
        return str(state.status), str(state.token_id)

    def complete_coalesce_failure(
        self,
        *,
        coordination_token: CoordinationToken,
        node_id: str,
        member_holds: Sequence[tuple[str, str, float]],
        error: CoalesceFailureReason,
        context_after: NodeStateContext | None,
    ) -> None:
        """Commit the group's failed holds together, preserving its original roster and cause for takeover."""
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="complete_coalesce_failure",
        ) as conn:
            if len({state_id for _, state_id, _ in member_holds}) != len(member_holds):
                raise AuditIntegrityError("Coalesce failure verdict requires distinct member hold states")
            failures = []
            for token_id, state_id, duration_ms in sorted(member_holds, key=lambda hold: hold[1]):
                status, owner = self._lock_verdict_state_on(
                    conn, run_id=coordination_token.run_id, state_id=state_id, node_id=node_id, subject="coalesce failure verdict"
                )
                if owner != token_id or status != NodeStateStatus.OPEN.value:
                    raise AuditIntegrityError("Coalesce failure verdict requires each member's own OPEN hold")
                failures.append((state_id, duration_ms, error))
            metadata = (
                serialize_completion_metadata(success_reason=None, context_after=context_after) if context_after is not None else None
            )
            self.node_states.complete_node_states_failed_many(
                failures, conn=conn, metadata_by_state={state_id: metadata for state_id, _, _ in failures} if metadata is not None else None
            )

    def complete_collector_failure(
        self,
        *,
        coordination_token: CoordinationToken,
        group_id: str,
        collector_node_id: str,
        failure_reason: CollectorGroupFailureReason,
        flush_state_id: str | None,
        flush_error: ExecutionError | None,
        flush_duration_ms: float | None,
        member_holds: Sequence[tuple[TokenRef, str, float]],
        hold_error: ExecutionError,
        flush_metadata: SerializedCompletionMetadata | None = None,
    ) -> None:
        """Record a collector group's FAILED verdict atomically: the group's one durable failure.

        A collector group fails as a whole (``CollectorExecutor._fail_group``):
        a ``require_all`` roster closed with lost members, the plugin returned
        ``TransformResult.error``, or a Tier-2 contract violation. The verdict
        is ONE leader-fenced transaction:

        - the flush's opener-anchored node_state FAILED with ``flush_error``
          (absent for the lost-members arm, which never opens a flush), and
          with the plugin's post-execution context when its returned error
          carried one (``flush_metadata``, serialised before this call; never
          on a member hold, never a success reason);
        - every arrived member's accept-time hold FAILED with ``hold_error``,
          the group-level ``CollectorGroupFailure`` each survivor carries;
        - one immutable group failure row, even when no member arrived.

        The holds witness the verdict for member-bearing groups. OPEN holds
        mean no verdict: a flush that died before this commits is re-run on
        resume. FAILED ``CollectorGroupFailure`` holds on members the journal
        still holds BLOCKED mean a recorded verdict, and resume completes its
        disposition without the plugin (the aggregation twin is
        ``complete_aggregation_failure``, operator ruling 2026-09-23). Before
        this verb each hold completed in its own transaction, so a crash
        after the first left a group restore treated as closed while its
        members stayed BLOCKED forever. A zero-arrival group has no holds;
        its failure row is the durable verdict.

        ``member_holds`` is ``(member, hold state_id, hold duration_ms)`` in
        member order.

        Raises:
            AuditIntegrityError: The group or reason is missing, or the hold
                error does not record this group and reason; members are
                repeated or cross the run; a flush state is named without its
                error or vice versa; flush metadata is named without its flush
                state; a state is missing, foreign, at another node, not OPEN,
                or a hold does not belong to its member.
            ValueError: The flush metadata carries a success reason (a FAILED
                state never records one).
        """
        subject = "collector failure verdict"
        run_id = coordination_token.run_id
        member_token_ids = (
            self._validate_verdict_members([ref for ref, _state_id, _duration in member_holds], run_id=run_id, subject=subject)
            if member_holds
            else ()
        )
        if not group_id or not failure_reason:
            raise AuditIntegrityError(f"{subject} requires a group ID and failure reason")
        # Every hold records the group it failed and why: the counting readers
        # and resume cross-check each hold against this group's row.
        hold_context = hold_error.context
        if (
            hold_error.exception_type != COLLECTOR_GROUP_FAILURE_TYPE
            or hold_context is None
            or "group_id" not in hold_context
            or hold_context["group_id"] != group_id
            or "failure_reason" not in hold_context
            or hold_context["failure_reason"] != failure_reason.value
        ):
            raise AuditIntegrityError(f"{subject} hold error does not record group {group_id!r} and its failure reason")
        if (flush_state_id is None) != (flush_error is None) or (flush_state_id is None) != (flush_duration_ms is None):
            raise AuditIntegrityError(f"{subject} names a flush state, its error and its duration together or not at all")
        if flush_metadata is not None and flush_state_id is None:
            raise AuditIntegrityError(f"{subject} names flush metadata only with its flush state")
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="complete_collector_failure",
        ) as conn:
            existing = conn.execute(
                select(collector_group_failures_table.c.collector_node_id, collector_group_failures_table.c.failure_reason)
                .where(collector_group_failures_table.c.run_id == run_id)
                .where(collector_group_failures_table.c.group_id == group_id)
                .with_for_update(of=collector_group_failures_table)
            ).one_or_none()
            if existing is not None:
                if (
                    not member_holds
                    and flush_state_id is None
                    and (existing.collector_node_id, existing.failure_reason)
                    == (
                        collector_node_id,
                        failure_reason,
                    )
                ):
                    return
                raise AuditIntegrityError(f"{subject} for group {group_id!r} was already recorded")
            self._lock_verdict_members_on(conn, run_id=run_id, member_token_ids=member_token_ids, subject=subject)
            if flush_state_id is not None:
                flush_status, _opener = self._lock_verdict_state_on(
                    conn, run_id=run_id, state_id=flush_state_id, node_id=collector_node_id, subject=subject
                )
                if flush_status != NodeStateStatus.OPEN.value:
                    raise AuditIntegrityError(f"{subject} requires an OPEN flush state")
            for ref, hold_state_id, _duration in member_holds:
                hold_status, hold_token_id = self._lock_verdict_state_on(
                    conn, run_id=run_id, state_id=hold_state_id, node_id=collector_node_id, subject=subject
                )
                if hold_status != NodeStateStatus.OPEN.value or hold_token_id != ref.token_id:
                    raise AuditIntegrityError(f"{subject} requires every member's own OPEN accept-time hold")
            failed_states: list[tuple[str, float, ExecutionError]] = [
                (hold_state_id, hold_duration_ms, hold_error) for _ref, hold_state_id, hold_duration_ms in member_holds
            ]
            if flush_state_id is not None and flush_error is not None and flush_duration_ms is not None:
                failed_states.insert(0, (flush_state_id, flush_duration_ms, flush_error))
            if failed_states:
                self.node_states.complete_node_states_failed_many(
                    failed_states,
                    conn=conn,
                    metadata_by_state=(
                        {flush_state_id: flush_metadata} if flush_state_id is not None and flush_metadata is not None else None
                    ),
                )
            conn.execute(
                collector_group_failures_table.insert().values(
                    run_id=run_id,
                    group_id=group_id,
                    collector_node_id=collector_node_id,
                    failure_reason=failure_reason,
                    recorded_at=now(),
                )
            )

    def complete_aggregation_failure(
        self,
        *,
        batch_id: str,
        coordination_token: CoordinationToken,
        aggregation_node_id: str,
        state_id: str,
        trigger_type: TriggerType,
        members: Sequence[tuple[TokenRef, PipelineRow]],
        reason: TransformErrorReason,
        destination: str,
        divert_edge_id: str | None,
        duration_ms: float,
    ) -> RecordedReason:
        """Record a batch transform's FAILED verdict atomically: the batch's one durable failure.

        A batch transform that returns ``TransformResult.error`` fails the
        whole batch. Its verdict is recorded in ONE leader-fenced transaction:

        - one ``transform_errors`` row per member, in member order, with the
          scrubbed ``reason`` and ``destination`` = the aggregation's
          ``on_error`` (a sink name or ``"discard"``) — operator ruling B5;
        - for a named sink, the flush state's ONE DIVERT ``routing_event``
          along ``divert_edge_id``;
        - the flush node_state FAILED with ``error_json`` = the reason;
        - the batch FAILED, bound to that state.

        So a verdict either exists whole or not at all. A flush that dies
        before this commits recorded no verdict and is re-run on resume; once
        it commits, the verdict is final — resume completes its disposition
        from these rows and never re-invokes the plugin (operator ruling,
        2026-09-23). ``batch_lineage.recorded_failure_verdict_condition`` is
        the one predicate for that fact; ``BatchRepository.get_incomplete_batches``
        excludes such a batch and
        ``BarrierRestoreReadModel.list_recorded_aggregation_failures`` reads it
        back for resume. Return the committed rendering for live disposition.

        Raises:
            AuditIntegrityError: The members are empty, repeated or cross the
                run; the reason category is unknown; a named destination has no
                DIVERT edge (or ``"discard"`` has one); the state is not this
                node's OPEN flush state; the batch is not this node's EXECUTING
                batch; the members are not the batch's exact ordered
                membership; or a member is not live in the batch lineage.
        """
        run_id = coordination_token.run_id
        subject = "aggregation failure verdict"
        member_token_ids = self._validate_verdict_members([ref for ref, _row in members], run_id=run_id, subject=subject)
        if (destination == "discard") != (divert_edge_id is None):
            raise AuditIntegrityError(
                f"aggregation failure verdict destination {destination!r} disagrees with its DIVERT edge {divert_edge_id!r}: "
                "a named on_error sink routes along exactly one DIVERT edge, and discard along none"
            )
        recorded_reason = record_transform_reason(reason)
        divert_event = (
            self.node_states.prepare_routing_event(
                state_id,
                divert_edge_id,
                RoutingMode.DIVERT,
                recorded_reason.reason,
                owner="complete_aggregation_failure",
                coordination_token=coordination_token,
                recorded_reason=recorded_reason,
            )
            if divert_edge_id is not None
            else None
        )
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="complete_aggregation_failure",
        ) as conn:
            self._lock_verdict_members_on(conn, run_id=run_id, member_token_ids=member_token_ids, subject=subject)
            state_status, _state_token_id = self._lock_verdict_state_on(
                conn, run_id=run_id, state_id=state_id, node_id=aggregation_node_id, subject=subject
            )
            batch = conn.execute(
                select(
                    batches_table.c.run_id,
                    batches_table.c.aggregation_node_id,
                    batches_table.c.status,
                    batches_table.c.aggregation_state_id,
                    batches_table.c.retry_of_batch_id,
                )
                .where(batches_table.c.batch_id == batch_id)
                .with_for_update(of=batches_table)
            ).one_or_none()
            if batch is None or batch.run_id != run_id or batch.aggregation_node_id != aggregation_node_id:
                raise AuditIntegrityError("aggregation failure verdict references a missing, foreign, or wrong-node batch")
            if (
                state_status != NodeStateStatus.OPEN.value
                or batch.status != BatchStatus.EXECUTING.value
                or batch.aggregation_state_id not in (None, state_id)
            ):
                raise AuditIntegrityError("aggregation failure verdict requires an OPEN state and an EXECUTING batch")
            batch_member_rows = conn.execute(
                select(batch_members_table.c.token_id)
                .where(batch_members_table.c.batch_id == batch_id)
                .where(batch_members_table.c.run_id == run_id)
                .order_by(batch_members_table.c.ordinal)
            ).all()
            if tuple(str(row.token_id) for row in batch_member_rows) != member_token_ids:
                raise AuditIntegrityError("aggregation failure verdict members do not match exact ordered batch membership")
            self._require_live_unterminated_members_on(
                conn,
                run_id=run_id,
                batch_id=batch_id,
                aggregation_node_id=aggregation_node_id,
                retry_of_batch_id=batch.retry_of_batch_id,
                member_token_ids=member_token_ids,
                subject="aggregation failure verdict",
            )
            insert_batch_transform_errors_on(
                conn,
                run_id=coordination_token.run_id,
                members=members,
                transform_id=aggregation_node_id,
                error_details=recorded_reason.reason,
                destination=destination,
                recorded_reason=recorded_reason,
            )
            if divert_event is not None:
                self.node_states.record_routing_event_on(
                    divert_event, conn=conn, run_id=coordination_token.run_id, owner="complete_aggregation_failure"
                )
            self.node_states.complete_node_state_on(
                run_id=coordination_token.run_id,
                state_id=state_id,
                status=NodeStateStatus.FAILED,
                duration_ms=duration_ms,
                error=recorded_reason.reason,
                recorded_reason=recorded_reason,
                conn=conn,
            )
            self.batches.complete_batch_on(
                run_id=coordination_token.run_id,
                batch_id=batch_id,
                status=BatchStatus.FAILED,
                trigger_type=trigger_type,
                state_id=state_id,
                conn=conn,
            )
        return recorded_reason

    def get_batch(self, batch_id: str) -> Batch | None:
        """Get a batch by ID."""
        return self.batches.get_batch(batch_id)

    def get_batches(
        self,
        run_id: str,
        *,
        status: BatchStatus | None = None,
        node_id: str | None = None,
    ) -> list[Batch]:
        """Get batches for a run."""
        return self.batches.get_batches(run_id, status=status, node_id=node_id)

    def get_incomplete_batches(self, run_id: str) -> list[Batch]:
        """Get batches whose flush recovery must (re-)run; a recorded FAILED verdict is final and excluded."""
        return self.batches.get_incomplete_batches(run_id)

    def get_batch_members(self, batch_id: str) -> list[BatchMember]:
        """Get all members of a batch."""
        return self.batches.get_batch_members(batch_id)

    def get_all_batch_members_for_run(self, run_id: str) -> list[BatchMember]:
        """Get all batch members for a run (batch query)."""
        return self.batches.get_all_batch_members_for_run(run_id)

    def retry_batch(self, batch_id: str, *, coordination_token: CoordinationToken) -> Batch:
        """Create a new batch attempt from a failed batch (idempotent)."""
        return self.batches.retry_batch(batch_id, coordination_token=coordination_token)

    # === Artifact Registration (ArtifactRepository) ===

    def get_artifacts(
        self,
        run_id: str,
        *,
        sink_node_id: str | None = None,
    ) -> list[Artifact]:
        """Get artifacts for a run."""
        return self.artifacts.get_artifacts(run_id, sink_node_id=sink_node_id)
