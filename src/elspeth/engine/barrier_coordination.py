"""Barrier subsystem: journal-first intake and resume restore coordinators.

Extracted from RowProcessor (elspeth-e76a186916). Barrier adoption and
restore used to be choreography spread across the processor, the scheduler
repository, and the aggregation/coalesce executors, with the crash-window
ordering (open batch membership -> fenced adoption -> feed executor memory
-> evaluate trigger) preserved only by caller convention and docstring
prose. The two coordinators own that ordering behind one boundary:

- ``BarrierIntakeCoordinator`` — the ADR-030 §E.2/§E.3/§E.3a/§E.5
  journal-first intake pass: adopt intake-pending BLOCKED arrivals, feed
  executor memory with backdated accept timing, replay durable branch
  losses, and evaluate aggregation triggers from the same intake step as
  the triggering arrival's adoption. Each adopted row resolves to a typed
  ``BarrierIntakeDisposition`` (held / terminal / pending-sink /
  ready-continuation / flush-fired).
- ``BarrierRecoveryCoordinator`` — the F1 resume restore: rebuild
  aggregation buffers and coalesce pendings from journal BLOCKED rows +
  audit tables, reconciling the §E.3a/§E.4 crash windows before any
  executor mutation runs.

Both coordinators take their environmental lookups (repositories,
executors, navigator, clock) and the processor-owned continuation seams
(flush execution, coalesce fire completion, telemetry emission) as
injected collaborators; RowProcessor delegates through thin methods so its
public protocol is unchanged.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from elspeth.contracts import RowResult, TokenInfo, TransformProtocol
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.barrier_scalars import AggregationNodeScalars, BarrierScalars, CoalescePendingScalars
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import BatchStatus, FrameKind, GroupSettlementReason, TerminalOutcome, TerminalPath, TriggerType
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.contracts.freeze import deep_freeze
from elspeth.contracts.identity import LineageFrame, innermost_own_frame, path_fork_group_id
from elspeth.contracts.results import FailureInfo, failed_barrier_group_results
from elspeth.contracts.scheduler import GROUP_FAILED_REASON, BatchMembershipSpec, BufferedOutcomeSpec, GroupLossSpec, TokenWorkItem
from elspeth.contracts.types import CoalesceName, CollectorName, NodeID, RowUnionName
from elspeth.core.checkpoint.recovery import group_binding_view_from_bindings
from elspeth.core.config import GateSettings
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding, GroupBindingRegistry
from elspeth.core.landscape.group_settlement import GroupSettlementReads
from elspeth.core.landscape.scheduler import BarrierRestoreReadModel
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.landscape.scheduler_repository import GroupLoss, token_from_journal_item
from elspeth.engine.admission import shutdown_requested
from elspeth.engine.work_items import WorkItem, WorkItemFactory

if TYPE_CHECKING:
    from elspeth.contracts import (
        Batch,
        CommittedAggregationOutputReceipt,
        CommittedAggregationResidual,
        CommittedCoalesceResidual,
        RecordedAggregationFailure,
    )
    from elspeth.contracts.engine import CommittedCollectorResidual
    from elspeth.contracts.group_binding_view import GroupBindingView
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.core.config import AggregationSettings
    from elspeth.core.landscape.data_flow_repository import DataFlowRepository
    from elspeth.core.landscape.execution_repository import ExecutionRepository
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.engine.clock import Clock
    from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
    from elspeth.engine.dag_navigator import DAGNavigator
    from elspeth.engine.executors import AggregationExecutor
    from elspeth.engine.executors.collector import CollectorExecutor, CollectorOutcome
    from elspeth.engine.processor import CollectorRelease, _FailedFlushDisposition, _PreparedAggregationRoute
    from elspeth.engine.row_union_executor import RowUnionExecutor, RowUnionOutcome, RowUnionRestoreEntry

logger = logging.getLogger(__name__)

# Both kinds of enclosing loss wait for scheduled siblings before adoption.
_ENCLOSING_LOSS_REASONS = frozenset({GROUP_FAILED_REASON, GroupSettlementReason.ALL_MEMBERS_LOST.value})

# The in-memory reason of a FAIL verdict parked again after a restore.
_RESTORED_GROUP_FAILURE_REASON = "failed_before_restore"


@dataclass(frozen=True, slots=True)
class _EnclosingLoss:
    """A failed group or a best-effort collector that lost every member."""

    failure_reason: str | None

    @property
    def ledger_reason(self) -> str:
        return GROUP_FAILED_REASON if self.failure_reason is not None else GroupSettlementReason.ALL_MEMBERS_LOST.value


@dataclass(frozen=True, slots=True)
class _LiveBarrierHold:
    """In-memory companion of one durable BLOCKED barrier hold (ADR-030 §E.2).

    Recorded by the processor (``RowProcessor._record_barrier_arrival``, the
    one producer) at the moment a claimed token arrives at a barrier:
    aggregation buffering or a coalesce / row_union / collector hold, on a
    leader or a follower. The drain writes the BLOCKED row's barrier_key and
    held row from it, so the durable row is the token as it ARRIVED, after any
    transforms the claim ran on the way (elspeth-5887fb7928 AC-R4). On a leader
    the next drain iteration's journal-first intake then consumes it: the LIVE
    token keeps its resume provenance and this process's arrival instant (N=1
    parity). On a follower the drain drops it once the row is durable, because
    the leader adopts from the journal. Rows with no record (leader takeover,
    a follower's hand-off, resume) rehydrate from that same durable row with
    audit-derived attempt offsets, the same semantics as the restore path.

    ``arrived_monotonic`` is this process's exact witness of the arrival
    instant on the monotonic scale. The durable ``barrier_blocked_at`` is
    Landscape database time (ADR-047), whole-second on SQLite, so a live
    arrival must not round-trip through it: a branch stamped just before a
    second boundary and adopted just after it would be backdated before an
    earlier live arrival, and the recorded arrival order would contradict
    the accept order. Journal-only rows carry no witness and take the
    database-measured age (``_backdated_accept_monotonic``).
    """

    token: TokenInfo
    barrier_key: str
    arrived_monotonic: float


@dataclass(frozen=True, slots=True)
class BarrierJournalRestoreContext:
    """Resume inputs for the journal-based barrier restore (F1 design D3).

    Built by the resume path (``ResumeCoordinator``) and handed to
    ``RowProcessor.__init__``; its presence IS the resume signal — a normal
    run passes ``None`` and no restore sweep runs.

    Attributes:
        resume_checkpoint_id: Checkpoint id stamped on every journal-restored
            token (resume provenance).
        barrier_scalars: Underivable scalar barrier metadata from the
            checkpoint row (trigger latches / lost_branches). ``None`` means
            the checkpoint carried no scalars — every node restores with
            unlatched / no-losses defaults. The scalars snapshot is
            NON-transactional vs the journal (D3 staleness model): an absent
            entry always means not-fired / re-derivable, never corruption.
        batch_id_remap: old->retry batch_id edges returned by
            ``handle_incomplete_batches`` — BUFFERED token_outcomes still
            reference the dead original batch ids, so the restored in-progress
            batch id is read through this remap. Each entry is ONE retry hop;
            after repeated crashes the edges form a chain (A->B, B->C), and
            ``resolve_retry_chain`` is the only reader that follows it.
    """

    resume_checkpoint_id: str
    barrier_scalars: BarrierScalars | None
    batch_id_remap: Mapping[str, str]

    def __post_init__(self) -> None:
        if not self.resume_checkpoint_id:
            raise ValueError("BarrierJournalRestoreContext.resume_checkpoint_id must not be empty")
        object.__setattr__(self, "batch_id_remap", deep_freeze(self.batch_id_remap))


def resolve_retry_chain(batch_id_remap: Mapping[str, str], batch_id: str) -> tuple[str, ...]:
    """Follow ``batch_id``'s old->retry edges to the live end of its chain.

    ``handle_incomplete_batches`` records one edge per retried batch. A crash
    inside a retried flush leaves the retry FAILED too, so the next resume
    retries IT and the edges chain: ``{A: B, B: C}``. BUFFERED outcomes still
    carry ``A``; the batch the members must be restored into is ``C``. One
    lookup would land on the dead ``B`` (elspeth-5887fb7928 engine review).

    Returns:
        The chain, starting at ``batch_id`` and ending at the batch to use.
        A batch that was never retried is a chain of one.

    Raises:
        AuditIntegrityError: If the edges loop back on themselves — a retry
            always creates a fresh batch, so a cycle is audit corruption.
    """
    chain = [batch_id]
    while chain[-1] in batch_id_remap:
        successor = batch_id_remap[chain[-1]]
        if successor in chain:
            raise AuditIntegrityError(
                f"Aggregation batch retry chain is cyclic: {' -> '.join([*chain, successor])} — a retry always "
                "creates a new batch, so the old->retry remap is corrupt."
            )
        chain.append(successor)
    return tuple(chain)


@dataclass(frozen=True, slots=True)
class _AggregationRestorePlan:
    """Derived restore inputs for one aggregation node (journal restore).

    Built during the derivation phase of
    ``BarrierRecoveryCoordinator.restore_from_journal`` so every audit read
    completes (and can raise) before any executor mutation runs.
    """

    node_id: NodeID
    items: Sequence[TokenWorkItem]
    member_order: Sequence[str]
    batch_id: str | None
    accepted_count_total: int
    completed_flush_count: int
    scalars: AggregationNodeScalars

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", deep_freeze(self.items))
        object.__setattr__(self, "member_order", deep_freeze(self.member_order))


class BarrierIntakeDispositionKind(StrEnum):
    """Typed disposition taxonomy for one adopted barrier arrival."""

    HELD = "held"
    TERMINAL = "terminal"
    PENDING_SINK = "pending_sink"
    READY_CONTINUATION = "ready_continuation"
    FLUSH_FIRED = "flush_fired"


@dataclass(frozen=True, slots=True)
class BarrierIntakeDisposition:
    """One adopted arrival's resolution at the intake boundary.

    ``results`` and ``child_items`` carry the arrival's outputs in the exact
    order the pre-extraction choreography appended them, so flattening a
    disposition sequence reproduces the historical result ordering.
    """

    kind: BarrierIntakeDispositionKind
    results: tuple[RowResult, ...] = ()
    child_items: tuple[WorkItem, ...] = ()


@dataclass(frozen=True, slots=True)
class BarrierIntakePassOutcome:
    """All dispositions produced by one §E.2 intake pass, in intake order."""

    dispositions: tuple[BarrierIntakeDisposition, ...]
    # Whether a cooperative stop was in force when the pass ended. A cut pass
    # may have left steps unrun; its caller records prevented work when the
    # run still owes any.
    cut: bool

    @property
    def results(self) -> list[RowResult]:
        return [result for disposition in self.dispositions for result in disposition.results]

    @property
    def child_items(self) -> list[WorkItem]:
        return [item for disposition in self.dispositions for item in disposition.child_items]


class BarrierIntakeCoordinator:
    """Journal-first barrier intake (ADR-030 §E.2/§E.3/§E.3a/§E.5, slice 3).

    Owns the ordered adoption sequence the executors' docstrings used to
    delegate to caller convention: batch membership opens BEFORE the fenced
    adoption verb, executor memory is fed ONLY on the adopted=True arm with
    backdated accept timing, and aggregation triggers are evaluated from the
    SAME intake step as the triggering arrival's adoption. A fire that a
    restore or a cooperative stop left owed runs before the next adoption.
    """

    def __init__(
        self,
        *,
        run_id: str,
        scheduler: TokenSchedulerRepository,
        data_flow: DataFlowRepository,
        execution: ExecutionRepository,
        barrier_restore_reads: BarrierRestoreReadModel | ExecutionRepository,
        aggregation_executor: AggregationExecutor,
        coalesce_executor: CoalesceExecutor | None,
        nav: DAGNavigator,
        work_items: WorkItemFactory,
        clock: Clock,
        aggregation_settings: Mapping[NodeID, AggregationSettings],
        coalesce_node_ids: Mapping[CoalesceName, NodeID],
        coordination_token: CoordinationToken | None,
        scheduler_lease_owner: str,
        live_barrier_holds: dict[str, _LiveBarrierHold],
        resume_checkpoint_id: str | None,
        flush_batch: Callable[[NodeID, TransformProtocol, PluginContext, TriggerType], tuple[tuple[RowResult, ...], list[WorkItem]]],
        complete_coalesce_fire: Callable[..., None],
        terminal_coalesce_row_result: Callable[..., RowResult],
        emit_token_completed: Callable[..., None],
        settle_failed_coalesce_group: Callable[..., list[RowResult]],
        record_group_member_terminals: Callable[..., list[RowResult]],
        take_pending_group_losses: Callable[[], tuple[GroupLossSpec, ...]],
        row_union_executor: RowUnionExecutor | None = None,
        row_union_node_ids: Mapping[RowUnionName, NodeID] | None = None,
        complete_row_union_fire: Callable[..., None] | None = None,
        released_row_union_items: Callable[..., tuple[WorkItem, ...]] | None = None,
        group_bindings: GroupBindingRegistry,
        rederive_expand_binding: Callable[[LineageFrame], GroupBinding | None] | None = None,
        settlement_bindings: GroupBindingView | None = None,
        collector_executor: CollectorExecutor | None = None,
        collector_node_ids: Mapping[CollectorName, NodeID] | None = None,
        complete_collector_fire: Callable[..., None] | None = None,
        route_collector_release: Callable[..., CollectorRelease] | None = None,
        merged_continuation_cursor: Callable[
            [TokenInfo, CoalesceName], tuple[CoalesceName | None, RowUnionName | None, CollectorName | None]
        ],
    ) -> None:
        """Initialize barrier intake with the graph's FORK and EXPAND bindings."""
        self._run_id = run_id
        self._scheduler = scheduler
        self._data_flow = data_flow
        self._execution = execution
        self._barrier_restore_reads = barrier_restore_reads
        self._settlement_bindings = settlement_bindings
        self._aggregation_executor = aggregation_executor
        self._coalesce_executor = coalesce_executor
        self._nav = nav
        self._work_items = work_items
        self._clock = clock
        self._aggregation_settings = aggregation_settings
        self._coalesce_node_ids = coalesce_node_ids
        self._coordination_token = coordination_token
        self._scheduler_lease_owner = scheduler_lease_owner
        self._live_barrier_holds = live_barrier_holds
        self._resume_checkpoint_id = resume_checkpoint_id
        self._flush_batch = flush_batch
        self._complete_coalesce_fire = complete_coalesce_fire
        self._terminal_coalesce_row_result = terminal_coalesce_row_result
        self._emit_token_completed = emit_token_completed
        self._settle_failed_coalesce_group = settle_failed_coalesce_group
        self._record_group_member_terminals = record_group_member_terminals
        self._take_pending_group_losses = take_pending_group_losses
        self._row_union_executor = row_union_executor
        self._row_union_node_ids: Mapping[RowUnionName, NodeID] = row_union_node_ids or {}
        self._complete_row_union_fire = complete_row_union_fire
        self._released_row_union_items = released_row_union_items
        self._group_bindings = group_bindings
        self._rederive_expand_binding = rederive_expand_binding
        self._collector_executor = collector_executor
        self._collector_node_ids: Mapping[CollectorName, NodeID] = collector_node_ids or {}
        self._require_all_collector_openers: dict[str, str] = {
            str(node_id): binding.closer_name
            for node_id, binding in self._group_bindings.by_opener_node().items()
            if binding.closer_kind is CloserKind.COLLECTOR and binding.policy == "require_all"
        }
        self._complete_collector_fire = complete_collector_fire
        self._route_collector_release = route_collector_release
        self._merged_continuation_cursor = merged_continuation_cursor
        # Restore parks complete rosters for a PluginContext-bearing sweep.
        # This flag tracks that initial sweep; executor pending closes also
        # make fresh cancellation-deferred groups eligible. Outcomes handed
        # over by the executor remain held below until disposition succeeds,
        # independently of the restore flag (22ce94253 review I-1).
        self._collector_restore_sweep_owed: bool = resume_checkpoint_id is not None and collector_executor is not None
        self._coalesce_restore_sweep_owed = resume_checkpoint_id is not None and coalesce_executor is not None
        # Aggregation nodes whose trigger must be observed again before
        # another arrival is adopted: every node after a restore (a restored
        # batch may already satisfy its trigger), and a node whose fire a
        # cooperative stop deferred. Empty for an uninterrupted fresh run,
        # where the post-adoption check is the only evaluation point.
        self._aggregation_fire_owed: set[NodeID] = (
            {NodeID(node_id) for node_id in aggregation_settings} if resume_checkpoint_id is not None else set()
        )
        self._undisposed_sweep_outcomes: list[CollectorOutcome] = []
        # Pending enclosing losses keyed by (closer_name, group_id). Restore
        # recovers both failure verdicts and all-lost best-effort closures.
        self._failed_group_notes: dict[tuple[str, str], _EnclosingLoss] = {}
        self._settlement = GroupSettlementReads(execution=execution, data_flow=data_flow, scheduler=scheduler)
        self._group_failure_repark_owed: bool = resume_checkpoint_id is not None

    def _require_coordination_token(self) -> CoordinationToken:
        """The leader fencing token, REQUIRED for the slice-3 adoption verbs."""
        if not isinstance(self._coordination_token, CoordinationToken):
            raise OrchestrationInvariantError(
                "Journal-first barrier intake requires the leader coordination token (ADR-030 §E.2): "
                "adopt_blocked_barrier_item / adopt_group_losses are fenced verbs with no "
                "unfenced arm. Construct RowProcessor with coordination_token — the orchestrator "
                "binds it at begin_run (epoch 1) or at the resume takeover CAS."
            )
        return self._coordination_token

    def _backdated_accept_monotonic(self, row: TokenWorkItem) -> float:
        """Convert a row's durable ``barrier_blocked_at`` onto the monotonic scale.

        §E.2 backdated accept timing — the EXACT clamped wall->monotonic
        transform the journal restore uses (coalesce restore_from_journal /
        aggregation elapsed_age derivation): trigger latches and coalesce
        arrival anchors are pure functions of durable state + config, hence
        invariant under leader takeover (§H 476). Journal-only rows only: a
        live arrival carries its own exact monotonic witness
        (``_LiveBarrierHold.arrived_monotonic``), and the durable stamp is
        whole-second on SQLite.
        """
        if row.barrier_blocked_at is None:
            raise AuditIntegrityError(
                f"BLOCKED journal row for token {row.token_id!r} (run {self._run_id!r}) has NULL "
                "barrier_blocked_at — the backdated accept instant cannot be derived; journal "
                "corruption (mark_blocked stamps every hold)."
            )
        # ADR-047: the hold's age is Landscape database time minus its
        # database-stamped barrier_blocked_at; only the monotonic offset is
        # this process's.
        now_wall = self._scheduler.database_now()
        return self._clock.monotonic() - max(0.0, (now_wall - row.barrier_blocked_at).total_seconds())

    def _intake_arrival(self, row: TokenWorkItem) -> tuple[TokenInfo, float]:
        """Resolve the TokenInfo and the monotonic arrival instant for one adopted row.

        Live stash first (N=1 parity: the exact post-transform token the old
        in-claim accept used, with its original resume provenance, and this
        process's exact monotonic witness of the arrival). Without a live
        stash, the durable row is still authoritative: fresh leaders use
        offset zero for normal follower handoffs, while resume leaders use the
        audit-derived offset stamped with checkpoint provenance; the arrival
        instant is the durable stamp backdated onto the monotonic scale.
        """
        hold = self._live_barrier_holds.pop(row.token_id, None)
        if hold is not None:
            return hold.token, hold.arrived_monotonic
        arrived_monotonic = self._backdated_accept_monotonic(row)
        if self._resume_checkpoint_id is None:
            return token_from_journal_item(row, attempt_offset=0, resume_checkpoint_id=None), arrived_monotonic
        max_attempts = self._barrier_restore_reads.get_max_node_state_attempts(self._run_id, [row.token_id])
        return (
            token_from_journal_item(
                row,
                attempt_offset=max_attempts.get(row.token_id, -1) + 1,
                resume_checkpoint_id=self._resume_checkpoint_id,
            ),
            arrived_monotonic,
        )

    def run_intake_pass(self, ctx: PluginContext) -> BarrierIntakePassOutcome:
        """One §E.2 intake pass: adopt arrivals, replay losses, fire triggers.

        Runs at the top of every drain iteration (and from the orchestrator's
        EOF loop via ``RowProcessor.run_barrier_intake``). Steps, in design
        order:

        1. owed aggregation fires — after a restore or a cooperative stop,
           a batch whose trigger is already satisfied closes before another
           arrival is adopted (nothing is owed in an uninterrupted fresh run);
        2. arrival intake — every intake-pending BLOCKED barrier row
           (``barrier_adopted_epoch IS NULL``) is adopted via the fenced
           backdated adoption verb and fed into executor memory; coalesce
           adoption runs the executor accept, surfacing merge fires, group
           failures and late-arrival releases (§E.3a) here;
           count/condition triggers fire from the SAME intake step as the
           triggering arrival's adoption (batch composition is preserved
           because the check runs after EACH adoption: accept-then-check);
        3. branch-loss replay (§E.5) — unadopted durable losses are marked
           (journal-first) and replayed through ``notify_branch_lost``
           before the next trigger evaluation; at N=1 this is a structural
           no-op (record-then-notify already ran in-claim).

        Returns the typed dispositions in intake order; flattening their
        results/child_items reproduces the pre-extraction append ordering.
        """
        dispositions: list[BarrierIntakeDisposition] = []
        # Before any stop check: a stop during the resumed run must still see
        # the failures this restore owes as parked work.
        if self._group_failure_repark_owed:
            self._repark_restored_group_failures()
        # A processor with no barrier executor (every follower) has no intake
        # work, so a stop cannot cut its pass.
        if (
            not self._aggregation_settings
            and self._coalesce_executor is None
            and self._row_union_executor is None
            and self._collector_executor is None
        ):
            self._stage_pending_escalations()
            return BarrierIntakePassOutcome(dispositions=(), cut=False)
        if shutdown_requested(ctx.shutdown_event):
            return self._finish_intake_pass(dispositions, ctx)

        # Close a batch whose fire is owed before adopting another arrival:
        # the next arrival belongs to the following batch. Configuration
        # order keeps the pass deterministic.
        if self._aggregation_fire_owed:
            for configured_node_id in self._aggregation_settings:
                owed_node_id = NodeID(configured_node_id)
                if owed_node_id not in self._aggregation_fire_owed:
                    continue
                if shutdown_requested(ctx.shutdown_event):
                    return self._finish_intake_pass(dispositions, ctx)
                ready_disposition = self._fire_ready_aggregation(owed_node_id, ctx)
                if ready_disposition is not None:
                    dispositions.append(ready_disposition)

        # A restored hold can already complete its group. Publish that group's
        # verdict before a later intake-pending member can change its roster.
        if self._coalesce_restore_sweep_owed and self._coalesce_executor is not None:
            for key in self._coalesce_executor.pending_group_keys():
                if shutdown_requested(ctx.shutdown_event):
                    return self._finish_intake_pass(dispositions, ctx)
                outcome = self._coalesce_executor.resolve_restored_group(key, coordination_token=self._require_coordination_token())
                if outcome is not None:
                    dispositions.append(self._dispose_coalesce_verdict(CoalesceName(key[0]), key[1], outcome, restored=True))
                    self._coalesce_executor.acknowledge_restored_verdict(key)
            self._coalesce_restore_sweep_owed = False

        # ADR-030 §E.2 intake scan shape: only intake-pending rows
        # (barrier_adopted_epoch IS NULL).  The SQL predicate avoids
        # materializing adopted rows on every drain iteration — without it a
        # filling count-N batch costs O(N²/2) full-row hydrations (finding 2).
        pending_rows = self._scheduler.list_pending_blocked_barrier_items(run_id=self._run_id)
        if pending_rows:
            coalesce_keys = {str(name) for name in self._coalesce_node_ids}
            row_union_keys = {str(name) for name in self._row_union_node_ids}
            aggregation_keys = {str(node_id) for node_id in self._aggregation_settings}
            collector_names = {str(name) for name in self._collector_node_ids}
            for row in pending_rows:
                if shutdown_requested(ctx.shutdown_event):
                    return self._finish_intake_pass(dispositions, ctx)
                if row.barrier_key in aggregation_keys:
                    disposition = self._adopt_aggregation_row(row, ctx)
                elif row.barrier_key in coalesce_keys:
                    disposition = self._adopt_coalesce_row(row)
                elif row.barrier_key in row_union_keys:
                    disposition = self._adopt_row_union_row(row)
                elif row.collector_name is not None and row.collector_name in collector_names:
                    # A collector row is addressed by its CURSOR, not by a bare
                    # key: one collector spans many concurrent EXPAND groups,
                    # so its barrier_key is the compound
                    # collector:<name>:<group_id> and cannot sit in a name set.
                    disposition = self._adopt_collector_row(row, ctx)
                else:
                    raise AuditIntegrityError(
                        f"Intake-pending BLOCKED row for token {row.token_id!r} (run {self._run_id!r}) carries "
                        f"orphan barrier_key {row.barrier_key!r} (collector_name={row.collector_name!r}): not a "
                        f"configured coalesce ({sorted(coalesce_keys)}), row_union ({sorted(row_union_keys)}), "
                        f"aggregation node ({sorted(aggregation_keys)}), or collector ({sorted(collector_names)})."
                    )
                if disposition is not None:
                    dispositions.append(disposition)

        if shutdown_requested(ctx.shutdown_event):
            return self._finish_intake_pass(dispositions, ctx)
        dispositions.extend(self._replay_group_losses(ctx))
        if shutdown_requested(ctx.shutdown_event):
            return self._finish_intake_pass(dispositions, ctx)
        dispositions.extend(self._flush_restored_collector_groups(ctx))
        if shutdown_requested(ctx.shutdown_event):
            return self._finish_intake_pass(dispositions, ctx)
        self._close_pending_empty_collector_groups(ctx)
        return self._finish_intake_pass(dispositions, ctx)

    def _finish_intake_pass(self, dispositions: Sequence[BarrierIntakeDisposition], ctx: PluginContext) -> BarrierIntakePassOutcome:
        # spec §6.3 (Task 8) — escalation runs AFTER durable-loss replay, in
        # the SAME intake step: a note staged into the ledger THIS pass is
        # picked up by the NEXT pass's replay above (one-pass-per-drain-cycle
        # latency, spec-accepted).
        self._stage_pending_escalations()
        return BarrierIntakePassOutcome(dispositions=tuple(dispositions), cut=shutdown_requested(ctx.shutdown_event))

    def count_owed_group_work(self) -> tuple[int, int]:
        """``(unsettled group losses, pending empty groups)`` from durable state.

        A loss is unsettled while no leader has adopted it, or while its
        collector group has no verdict. A pending empty group is a
        ``require_all`` collector group with no members and no verdict.
        """
        unsettled = len(
            self._scheduler.list_unadopted_group_losses(
                run_id=self._run_id, verify_lineage=True, bindings=self._group_settlement_bindings()
            )
        )
        pending_empty = 0
        if self._collector_executor is not None:
            if not isinstance(self._barrier_restore_reads, BarrierRestoreReadModel):
                raise OrchestrationInvariantError("Collector owed-work accounting requires the barrier restore read model")
            unsettled += len(
                self._barrier_restore_reads.collector_groups_awaiting_verdict(
                    run_id=self._run_id,
                    closers=self._group_bindings.collector_closers(),
                )
            )
            if self._require_all_collector_openers:
                pending_empty = len(
                    self._barrier_restore_reads.pending_empty_expansion_groups(
                        run_id=self._run_id,
                        opener_node_ids=tuple(self._require_all_collector_openers),
                    )
                )
        return unsettled, pending_empty

    def owes_escalation(self) -> bool:
        """Whether an enclosing member loss has not yet reached its closer.

        Two states: a parked note whose roster has durably closed (the
        next intake pass stages its loss against the enclosing member), and a
        durable group loss no intake pass has replayed (the next pass tells
        the enclosing closer). Each nesting level passes through both, one
        intake pass apiece. A parked verdict whose roster is still open is not
        counted: no intake pass can stage it until its members settle.
        """
        if self._scheduler.list_unadopted_group_losses(
            run_id=self._run_id, verify_lineage=True, bindings=self._group_settlement_bindings()
        ):
            return True
        for closer_name, group_id in self._failed_group_notes:
            binding = self._binding_for_closer_name(closer_name)
            if binding is not None and self._group_roster_settled(closer_name=closer_name, group_id=group_id, binding=binding):
                return True
        return False

    def count_parked_group_failures(self) -> int:
        """Parked closures that still owe their enclosing member a loss.

        Open rosters are counted too: the stop-time question is whether
        anything is still owed, not whether the next pass can stage it (that
        is ``owes_escalation``). A verdict owes nothing when its group has no
        enclosing bound frame, or when the enclosing member's loss is already
        on record (the in-claim escalation of a group that consumed members
        writes it before the verdict is ever staged). Counting those would
        record an interruption for a stop that prevented nothing.
        """
        if self._group_failure_repark_owed:
            self._repark_restored_group_failures()
        owed = 0
        for closer_name, group_id in self._failed_group_notes:
            if self._binding_for_closer_name(closer_name) is None:
                continue
            enclosing = self._settlement.enclosing_frame(
                run_id=self._run_id,
                group_id=group_id,
                closer_for_frame=self.registered_closer_for_frame,
            )
            if enclosing is None:
                continue
            frame, enclosing_closer = enclosing
            self._escalated_member_token_id(failed_group_id=group_id, enclosing=frame)
            lost = self._settlement.lost_members(
                run_id=self._run_id, closer_name=enclosing_closer, group_id=frame.group_id, kind=frame.kind
            )
            if frame.member_key not in lost:
                owed += 1
        return owed

    def _close_pending_empty_collector_groups(self, ctx: PluginContext) -> None:
        """Leader-close zero-member groups minted by followers or interrupted openers.

        Such a group has no child journal row to adopt. The durable group
        record and opener node state are the only discovery path; the failure
        marker excludes already closed groups on every later pass and resume.
        Best-effort groups need no failure marker or child disposition.
        """
        if self._collector_executor is None or not self._require_all_collector_openers:
            return
        if not isinstance(self._barrier_restore_reads, BarrierRestoreReadModel):
            raise OrchestrationInvariantError("Collector empty-group intake requires the barrier restore read model")
        pending = self._barrier_restore_reads.pending_empty_expansion_groups(
            run_id=self._run_id,
            opener_node_ids=tuple(self._require_all_collector_openers),
        )
        for group_id, opener_node_id in pending:
            if shutdown_requested(ctx.shutdown_event):
                return
            self._collector_executor.notify_empty_group(self._require_all_collector_openers[opener_node_id], group_id, ctx)

    def _adopt_aggregation_row(self, row: TokenWorkItem, ctx: PluginContext) -> BarrierIntakeDisposition | None:
        """Adopt one aggregation barrier row, then evaluate the node's trigger.

        Ordering by construction (the invariant the executors' "caller
        obligations" prose used to delegate to callers): batch membership
        opens BEFORE the fenced adoption verb, and executor memory is fed
        ONLY on the adopted=True arm.
        """
        if row.barrier_key is None:  # pragma: no cover - excluded by the query contract
            raise AuditIntegrityError(f"Intake aggregation row {row.work_item_id!r} has no barrier_key.")
        node_id = NodeID(row.barrier_key)
        coordination_token = self._require_coordination_token()
        # Resolve the token BEFORE the fenced verb so an invalid journal row is
        # refused with ZERO durable mutation. Valid follower handoffs can be
        # rebuilt from the durable row even without a live stash entry.
        token, arrived_monotonic = self._intake_arrival(row)
        batch_id, ordinal = self._aggregation_executor.open_batch_membership(node_id, coordination_token=coordination_token)
        adoption = self._scheduler.adopt_blocked_barrier_item(
            work_item_id=row.work_item_id,
            token_id=row.token_id,
            barrier_key=row.barrier_key,
            membership=BatchMembershipSpec(batch_id=batch_id, ordinal=ordinal),
            buffered_outcome=BufferedOutcomeSpec(batch_id=batch_id),
            coordination_token=coordination_token,
        )
        if not adoption.adopted:
            # Idempotent success-SKIP: already adopted (a racing duplicate of
            # this leader's own pass). MUST NOT re-feed memory (§C.4 row 6a).
            return None
        self._aggregation_executor.accept_adopted_row(node_id, token, accept_time=arrived_monotonic)
        # This is the single acceptance shared by leader and follower
        # arrivals. A BLOCKED claim alone is not yet a batch member.
        buffered = RowResult(token=token, final_data=token.row_data, outcome=None, path=TerminalPath.BUFFERED)
        disposition = self._fire_ready_aggregation(node_id, ctx)
        if disposition is None:
            return BarrierIntakeDisposition(kind=BarrierIntakeDispositionKind.HELD, results=(buffered,))
        return replace(disposition, results=(buffered, *disposition.results))

    def _fire_ready_aggregation(self, node_id: NodeID, ctx: PluginContext) -> BarrierIntakeDisposition | None:
        """Run one admitted trigger; a fire stopped by shutdown stays owed."""
        if shutdown_requested(ctx.shutdown_event):
            self._aggregation_fire_owed.add(node_id)
            return None

        # Shared trigger evaluation for the owed pass and the post-adoption
        # check (accept-then-check).
        should_flush, trigger_type = self._aggregation_executor.check_flush_status(node_id)
        if not should_flush:
            self._aggregation_fire_owed.discard(node_id)
            return None
        transform = self._nav.resolve_plugin_for_node(node_id)
        # Nominal (negative) dispatch — elspeth-8783933d99: reject the closed
        # container's known non-transform shapes (structural None, GateSettings)
        # by their own defect, then check the batch contract. TransformProtocol
        # conformance is deliberately not measured — a protocol-membership miss
        # must not masquerade as "DAG/config inconsistency".
        if transform is None:
            raise OrchestrationInvariantError(
                f"Aggregation node {node_id!r} fired a {trigger_type} trigger at intake but resolves to "
                "no plugin (structural node). DAG/config inconsistency."
            )
        if isinstance(transform, GateSettings):
            raise OrchestrationInvariantError(
                f"Aggregation node {node_id!r} fired a {trigger_type} trigger at intake but resolves to gate "
                f"{transform.name!r}, not a batch-aware transform. DAG/config inconsistency."
            )
        if not transform.is_batch_aware:
            raise OrchestrationInvariantError(
                f"Aggregation node {node_id!r} fired a {trigger_type} trigger at intake but transform "
                f"{transform.name!r} is not batch-aware. DAG/config inconsistency."
            )
        if shutdown_requested(ctx.shutdown_event):
            self._aggregation_fire_owed.add(node_id)
            return None
        flush_results, flush_child_items = self._flush_batch(
            node_id,
            transform,
            ctx,
            trigger_type if trigger_type is not None else TriggerType.COUNT,
        )
        # The flush refuses its own admission when a stop arrives first, so
        # the trigger is observed again on the next pass in that case.
        if shutdown_requested(ctx.shutdown_event):
            self._aggregation_fire_owed.add(node_id)
        else:
            self._aggregation_fire_owed.discard(node_id)
        return BarrierIntakeDisposition(
            kind=BarrierIntakeDispositionKind.FLUSH_FIRED,
            results=tuple(flush_results),
            child_items=tuple(flush_child_items),
        )

    def _adopt_coalesce_row(self, row: TokenWorkItem) -> BarrierIntakeDisposition | None:
        """Adopt one coalesce barrier row and run the intake-time accept."""
        if row.barrier_key is None:  # pragma: no cover - excluded by the query contract
            raise AuditIntegrityError(f"Intake coalesce row {row.work_item_id!r} has no barrier_key.")
        if self._coalesce_executor is None:  # pragma: no cover - partition guarantees a coalesce key
            raise OrchestrationInvariantError(f"Intake coalesce row for {row.barrier_key!r} but no CoalesceExecutor is configured.")
        coalesce_name = CoalesceName(row.barrier_key)
        coordination_token = self._require_coordination_token()
        # Resolve the token BEFORE the fenced verb (refusal-before-mutation
        # for invalid journal rows — see the aggregation arm).
        token, arrived_monotonic = self._intake_arrival(row)
        adoption = self._scheduler.adopt_blocked_barrier_item(
            work_item_id=row.work_item_id,
            token_id=row.token_id,
            barrier_key=row.barrier_key,
            membership=None,
            buffered_outcome=None,
            coordination_token=coordination_token,
        )
        if not adoption.adopted:
            return None
        outcome = self._coalesce_executor.accept(
            coordination_token=coordination_token,
            token=token,
            coalesce_name=str(coalesce_name),
            arrival_time=arrived_monotonic,
        )

        if outcome.held:
            return BarrierIntakeDisposition(kind=BarrierIntakeDispositionKind.HELD)

        if outcome.late_arrival:
            # §E.3a: the group already completed — release THIS row alone in
            # the same drain iteration, with forensic late-arrival context.
            # The executor no longer records the FAILURE outcome itself
            # (Task 6, spec §6.1) — terminalized below through the
            # settlement channel.
            #
            # Final review F1: a late arrival is a MEMBER terminal against
            # a group whose verdict was already rendered when it closed —
            # it is not a group failure, so it neither parks a FAIL note
            # nor escalates (`group_failed=False`). If the group MERGED, the
            # merged token is carrying the enclosing member forward and an
            # escalated loss against it would be semantically false; if the
            # group FAILED, its own failure arm already parked the note and
            # escalated through its consumed siblings, and the intake pass's
            # `_stage_pending_escalations` settles the roster once this
            # straggler's terminal lands. The producer's own fact
            # (`outcome.late_arrival`) is what selects this arm.
            #
            # Fix round 3 (Ruling 43): the settlement channel runs BEFORE
            # the durable scheduler release (mirroring Ruling 39's sweep-path
            # ordering); with no escalation here the drained group_losses
            # are always empty, but the ordering and the single
            # mark_blocked_barrier_terminal transaction stay the one channel.
            # ADR-042: the executor's late arm always sets a closed-vocabulary
            # reason (`late_arrival_after_merge` after a merge,
            # `scope_group_failed` after a failed closure). A missing reason
            # is an executor contract violation — never default it, because
            # the two flavors are not interchangeable.
            if outcome.failure_reason is None:
                raise OrchestrationInvariantError(
                    f"Late-arrival CoalesceOutcome for token {token.token_id!r} at coalesce {coalesce_name!r} "
                    f"(run {self._run_id!r}) carries no failure_reason; the executor must emit a GroupSettlementReason."
                )
            late_reason: str = outcome.failure_reason
            late_child_items: list[WorkItem] = []
            late_cascaded_results = self._record_group_member_terminals(
                tuple(outcome.consumed_tokens),
                group_id=self._arriving_fork_group_id(closer_name=str(coalesce_name), token=token),
                failure_reason=late_reason,
                child_items=late_child_items,
                group_failed=False,
            )
            late_group_losses = self._take_pending_group_losses()
            released = self._scheduler.mark_blocked_barrier_terminal(
                barrier_key=str(coalesce_name),
                token_ids=(token.token_id,),
                coordination_token=coordination_token,
                release_context={
                    "late_arrival": True,
                    "reason": late_reason,
                    "released_by": self._scheduler_lease_owner,
                    "scope_row_id": row.row_id,
                },
                group_losses=late_group_losses,
            )
            if released != 1:
                raise AuditIntegrityError(
                    f"Late-arrival release for token {token.token_id!r} at coalesce {coalesce_name!r} "
                    f"(run {self._run_id!r}) terminalized {released} rows; expected exactly one."
                )
            self._emit_token_completed(token, outcome=TerminalOutcome.FAILURE, path=TerminalPath.UNROUTED)
            return BarrierIntakeDisposition(
                kind=BarrierIntakeDispositionKind.TERMINAL,
                results=(
                    RowResult(
                        token=token,
                        final_data=token.row_data,
                        outcome=TerminalOutcome.FAILURE,
                        path=TerminalPath.UNROUTED,
                        error=FailureInfo(exception_type="CoalesceFailure", message=late_reason),
                        # A group that failed with zero arrived members wrote
                        # nothing at the barrier; this straggler's FAILED
                        # state is its first failure evidence, so it is the
                        # group's one counted failed barrier (the audit
                        # derive's unit). Every other straggler is not.
                        counts_failed_barrier=outcome.first_failure_evidence,
                    ),
                    *late_cascaded_results,
                ),
                child_items=tuple(late_child_items),
            )

        if outcome.merged_token is not None:
            return self._fire_coalesce_merge(coalesce_name, outcome, scope_row_id=row.row_id)

        if outcome.failure_reason:
            # Group failure completed by this arrival. Every consumed token —
            # the arriving one AND each held sibling; all hold BLOCKED rows —
            # is terminalized and surfaced through the ONE failed-group seam
            # (RowProcessor.settle_failed_coalesce_group): one result per
            # consumed token, so the live counters match the audit derive.
            # Out-of-claim: an escalated loss the settlement walk stages is
            # drained into THIS release's transaction (Ruling 43).
            self._note_coalesce_group_failed_from_token(closer_name=str(coalesce_name), token=token, reason=outcome.failure_reason)
            cascade_child_items: list[WorkItem] = []
            failure_results = self._settle_failed_coalesce_group(
                tuple(outcome.consumed_tokens),
                coalesce_name=coalesce_name,
                group_id=self._arriving_fork_group_id(closer_name=str(coalesce_name), token=token),
                failure_reason=outcome.failure_reason,
                child_items=cascade_child_items,
                losses_ride_claim=False,
            )
            return BarrierIntakeDisposition(
                kind=BarrierIntakeDispositionKind.TERMINAL,
                results=tuple(failure_results),
                child_items=tuple(cascade_child_items),
            )

        raise OrchestrationInvariantError(
            f"CoalesceOutcome for token {token.token_id} in coalesce '{coalesce_name}' is in invalid state: "
            f"held={outcome.held}, merged_token={outcome.merged_token is not None}, "
            f"failure_reason={outcome.failure_reason!r}"
        )

    def _adopt_row_union_row(self, row: TokenWorkItem) -> BarrierIntakeDisposition | None:
        """Adopt one row_union barrier row and run the intake-time accept.

        Mirrors the coalesce arm's fenced adoption and outcome dispatch, with
        the N->N release shape: a completed group emits every ORIGINAL branch
        token as a READY continuation in ONE atomic ``complete_barrier``
        transaction, in declared branch order.
        """
        if row.barrier_key is None:  # pragma: no cover - excluded by the query contract
            raise AuditIntegrityError(f"Intake row_union row {row.work_item_id!r} has no barrier_key.")
        if self._row_union_executor is None:  # pragma: no cover - partition guarantees a row_union key
            raise OrchestrationInvariantError(f"Intake row_union row for {row.barrier_key!r} but no RowUnionExecutor is configured.")
        if self._complete_row_union_fire is None or self._released_row_union_items is None:
            raise OrchestrationInvariantError(f"Intake row_union row for {row.barrier_key!r} but the fire-completion seams are not wired.")
        row_union_name = RowUnionName(row.barrier_key)
        coordination_token = self._require_coordination_token()
        token, arrived_monotonic = self._intake_arrival(row)
        adoption = self._scheduler.adopt_blocked_barrier_item(
            work_item_id=row.work_item_id,
            token_id=row.token_id,
            barrier_key=row.barrier_key,
            membership=None,
            buffered_outcome=None,
            coordination_token=coordination_token,
        )
        if not adoption.adopted:
            return None
        outcome = self._row_union_executor.accept(
            coordination_token=coordination_token,
            token=token,
            row_union_name=str(row_union_name),
            arrival_time=arrived_monotonic,
        )

        if outcome.held:
            return BarrierIntakeDisposition(kind=BarrierIntakeDispositionKind.HELD)

        if outcome.late_arrival:
            self._note_row_union_group_failed_from_token(
                closer_name=str(row_union_name), token=token, reason=outcome.failure_reason or "late_arrival_after_release"
            )
            released = self._scheduler.mark_blocked_barrier_terminal(
                barrier_key=str(row_union_name),
                token_ids=(token.token_id,),
                coordination_token=coordination_token,
                release_context={
                    "late_arrival": True,
                    "reason": outcome.failure_reason,
                    "released_by": self._scheduler_lease_owner,
                    "scope_row_id": row.row_id,
                },
            )
            if released != 1:
                raise AuditIntegrityError(
                    f"Late-arrival release for token {token.token_id!r} at row_union {row_union_name!r} "
                    f"(run {self._run_id!r}) terminalized {released} rows; expected exactly one."
                )
            self._emit_token_completed(token, outcome=TerminalOutcome.FAILURE, path=TerminalPath.UNROUTED)
            return BarrierIntakeDisposition(
                kind=BarrierIntakeDispositionKind.TERMINAL,
                results=(
                    RowResult(
                        token=token,
                        final_data=token.row_data,
                        outcome=TerminalOutcome.FAILURE,
                        path=TerminalPath.UNROUTED,
                        error=FailureInfo(exception_type="RowUnionFailure", message=outcome.failure_reason or "late_arrival_after_release"),
                        # The first straggler of a group closed by a branch
                        # loss before any arrival is that group's one counted
                        # failed barrier (its FAILED state is the first).
                        counts_failed_barrier=outcome.first_failure_evidence,
                    ),
                ),
            )

        if outcome.released_tokens:
            released_items = self._released_row_union_items(
                row_union_name=row_union_name,
                released_tokens=outcome.released_tokens,
            )
            self._complete_row_union_fire(
                row_union_name=row_union_name,
                consumed_tokens=tuple(outcome.consumed_tokens),
                scope_row_id=row.row_id,
                released_items=released_items,
            )
            return BarrierIntakeDisposition(
                kind=BarrierIntakeDispositionKind.READY_CONTINUATION,
                child_items=released_items,
            )

        # No arrival-completed FAILURE arm, by construction: RowUnionExecutor.accept
        # returns only held, a late-arrival failure (above) or a release — a
        # v1 row_union group fails only by timeout/EOF sweep or branch loss,
        # both of which surface one result per consumed token elsewhere. An
        # accept() that ever returned a whole-group failure here is an
        # executor contract break and must not be surfaced as a one-token
        # result: it falls through to the invalid-state raise.
        raise OrchestrationInvariantError(
            f"RowUnionOutcome for token {token.token_id} in row_union '{row_union_name}' is in invalid state: "
            f"held={outcome.held}, released={len(outcome.released_tokens)}, failure_reason={outcome.failure_reason!r}"
        )

    def _adopt_collector_row(self, row: TokenWorkItem, ctx: PluginContext) -> BarrierIntakeDisposition | None:
        """Adopt one collector barrier row and run the intake-time accept (spec §5).

        Coalesce-shaped (no batch membership at arrival, fenced adoption,
        executor memory fed only on the adopted=True arm with the backdated
        arrival) — but ``accept`` takes the intake ``ctx``, because the
        arrival that completes the roster FLUSHES the group through its
        plugin right here. The row's compound ``barrier_key`` must be the
        one ``collector_barrier_key`` derives from its cursor and its own
        EXPAND frame: a cursor/key disagreement is two authorities for one
        fact and fails closed.
        """
        if row.barrier_key is None:  # pragma: no cover - excluded by the query contract
            raise AuditIntegrityError(f"Intake collector row {row.work_item_id!r} has no barrier_key.")
        if row.collector_name is None:  # pragma: no cover - partition guarantees a collector cursor
            raise AuditIntegrityError(f"Intake collector row {row.work_item_id!r} has no collector_name cursor.")
        if self._collector_executor is None:
            raise OrchestrationInvariantError(f"Intake collector row for {row.barrier_key!r} but no CollectorExecutor is configured.")
        # META-38 amendment 1: the row's OWN group frame via the guarded walk
        # (the executor's memoised written-fact predicate) — the same
        # derivation the traversal used to write this row's barrier_key.
        own = innermost_own_frame(row.lineage_path, is_release_group=self._collector_executor.is_release_group)
        frame = None if own is None else own[1]
        if frame is None or frame.kind is not FrameKind.EXPAND:
            raise AuditIntegrityError(
                f"Intake collector row for token {row.token_id!r} (run {self._run_id!r}) has no innermost EXPAND "
                f"frame (lineage_path={row.lineage_path!r}, searched below collector release-group frames); a "
                "collector member always carries its own group's frame."
            )
        expected_key = collector_barrier_key(str(row.collector_name), frame.group_id)
        if row.barrier_key != expected_key:
            raise AuditIntegrityError(
                f"Intake collector row for token {row.token_id!r} (run {self._run_id!r}) carries barrier_key "
                f"{row.barrier_key!r} but its cursor/frame derive {expected_key!r}; journal corruption."
            )
        coordination_token = self._require_coordination_token()
        token, arrived_monotonic = self._intake_arrival(row)
        adoption = self._scheduler.adopt_blocked_barrier_item(
            work_item_id=row.work_item_id,
            token_id=row.token_id,
            barrier_key=row.barrier_key,
            membership=None,
            buffered_outcome=None,
            coordination_token=coordination_token,
        )
        if not adoption.adopted:
            return None
        outcome = self._collector_executor.accept(
            token,
            str(row.collector_name),
            ctx,
            arrival_time=arrived_monotonic,
        )
        return self._dispose_collector_outcome(outcome, scope_row_id=row.row_id)

    def _flush_restored_collector_groups(self, ctx: PluginContext) -> list[BarrierIntakeDisposition]:
        """Close restored or cooperatively deferred complete collector rosters.

        ``CollectorExecutor.flush_restored_complete_groups(ctx)`` closes
        every group the restore parked with an already-complete roster —
        completed by journaled arrivals, by ledger-rebuilt losses, or both —
        and returns their outcomes, which are disposed exactly like a live
        arrival's. Restore-without-sweep is the wedge the WS4 fix-round
        named — a parked group never settles otherwise. The sweep's only
        ordering constraint is that it follows the restore that parked the
        keys: it is independent of the loss replay in the same pass. Replay
        first: the restore rebuilds every restored group's losses from the
        FULL ledger, so the replay dedups those via
        ``has_replayed_member_loss`` and never reaches a parked key. Sweep
        first: the close removes the group from the executor's pending map,
        so that predicate no longer sees it — what makes this order safe is
        ``notify_member_lost``'s opening ``_completed_keys`` /
        ``_check_landscape_for_completion`` short-circuit, whose in-memory
        half is FIFO-evicted at ``_max_completed_keys`` and whose durable
        half (``has_completed_group_for_node``) therefore carries it on a
        busy resume.

        Resumable at both handoffs. Executor -> coordinator (408d48ed4): the
        executor un-parks each key only after its close succeeds and stashes
        the outcomes already produced when a later close raises, so a raise
        from the executor call propagates with nothing disposed here and the
        retry's executor call delivers the stash first. Coordinator ->
        disposition (22ce94253 review I-1): the executor has closed those
        groups DURABLY by the time they are returned, so each outcome is
        held in ``_undisposed_sweep_outcomes`` and dropped only after its
        own disposition succeeds; a raising disposition propagates with the
        failed outcome and every later one still held. The held list keeps
        the next intake eligible even for a fresh run whose restore-owed
        flag is False. The next pass resumes disposing from that list
        without calling the executor again (it returned normally, so it
        holds nothing). The owed flag clears only once the list is empty.
        Clearing it on the executor call alone turned a lease loss inside
        one disposition into groups closed in the Landscape whose member
        terminals were never written and whose continuation never emitted,
        with no retry and no later resume able to see them (a closed group
        is not restored as pending).
        """
        if self._collector_executor is None:
            return []
        if (
            not self._collector_restore_sweep_owed
            and not self._undisposed_sweep_outcomes
            and not self._collector_executor.has_pending_group_closes()
        ):
            return []
        retrying = bool(self._undisposed_sweep_outcomes)
        if not retrying:
            self._undisposed_sweep_outcomes.extend(self._collector_executor.flush_restored_complete_groups(ctx))
        dispositions: list[BarrierIntakeDisposition] = []
        while self._undisposed_sweep_outcomes:
            outcome = self._undisposed_sweep_outcomes[0]
            scope_row_id = outcome.consumed_tokens[0].row_id if outcome.consumed_tokens else ""
            disposition = self._dispose_collector_outcome(outcome, scope_row_id=scope_row_id, retrying=retrying)
            del self._undisposed_sweep_outcomes[0]
            retrying = False  # Only the head could have begun settlement on the previous pass.
            if disposition is not None:
                dispositions.append(disposition)
        if not shutdown_requested(ctx.shutdown_event):
            self._collector_restore_sweep_owed = False
        return dispositions

    def _unterminalized(self, tokens: Sequence[TokenInfo]) -> tuple[TokenInfo, ...]:
        """The subset of ``tokens`` with no completed terminal outcome yet."""
        missing: list[TokenInfo] = []
        for token in tokens:
            existing = self._data_flow.get_token_outcome(token.token_id)
            if existing is None or not existing.completed:
                missing.append(token)
        return tuple(missing)

    def _remaining_collector_survivors(self, survivors: tuple[TokenInfo, ...]) -> tuple[TokenInfo, ...]:
        """A retried sweep may have committed a prefix before losing its acknowledgement."""
        remaining = {member.token_id for member in survivors}
        for terminal in self._data_flow.get_token_outcomes_for_row(self._run_id, survivors[0].row_id):
            if not terminal.completed or terminal.token_id not in remaining:
                continue
            if (
                terminal.outcome is not TerminalOutcome.SUCCESS
                or terminal.path is not TerminalPath.COALESCED
                or terminal.sink_name is not None
                or terminal.batch_id is not None
                or terminal.error_hash is not None
                or terminal.context_json is not None
            ):
                raise AuditIntegrityError(f"Cannot retry collector settlement with conflicting terminal for {terminal.token_id!r}")
            remaining.remove(terminal.token_id)
        return tuple(member for member in survivors if member.token_id in remaining)

    def _dispose_collector_outcome(
        self, outcome: CollectorOutcome, *, scope_row_id: str, retrying: bool = False
    ) -> BarrierIntakeDisposition | None:
        """Turn one ``CollectorOutcome`` (arrival OR replayed loss) into its disposition.

        ``held`` keeps the row BLOCKED — including the executor's post-closure
        same-token skip (M-1's mixed signal): at intake that arm is
        unreachable anyway, because a redelivered claim of an already-adopted
        row is ``adopted=False`` and never reaches ``accept``. A release
        consumes every member's BLOCKED row and emits any continuations in
        ONE ``complete_barrier``; a failure terminalizes the arrived members
        through the settle seam (which also walks their remaining lineage
        for an enclosing bound frame — escalation) and releases their rows.
        A plugin-free close with nothing consumed (all members lost under
        best_effort, or an empty expansion) has no rows to move.
        """
        if outcome.closed_without_plugin == GroupSettlementReason.ALL_MEMBERS_LOST.value:
            if (
                outcome.held
                or outcome.collector_name is None
                or outcome.group_id is None
                or outcome.failure_reason is not None
                or outcome.consumed_tokens
                or outcome.released_tokens
            ):
                raise OrchestrationInvariantError(
                    f"Invalid all_members_lost outcome for collector {outcome.collector_name!r} group {outcome.group_id!r}."
                )
            # No collector failure and no survivor to walk the enclosing
            # lineage. Intake still owes the contribution the opener consumed.
            self._park_enclosing_loss(outcome.collector_name, outcome.group_id, _EnclosingLoss(failure_reason=None))
            return None
        if outcome.held:
            return BarrierIntakeDisposition(kind=BarrierIntakeDispositionKind.HELD)
        if outcome.collector_name is None or outcome.group_id is None:
            raise OrchestrationInvariantError("Non-held CollectorOutcome must carry collector_name and group_id")
        collector_name = CollectorName(outcome.collector_name)
        group_id = outcome.group_id
        barrier_key = collector_barrier_key(str(collector_name), group_id)

        # A successful flush has a surviving representative even when the
        # plugin emitted no children. A nested closer still owes its parent
        # exactly one contribution, as enforced at plugin postflight.
        if outcome.surviving_tokens and outcome.failure_reason is None and outcome.closed_without_plugin is None:
            if len(outcome.released_tokens) != 1:
                if self._collector_executor is None or collector_name not in self._collector_node_ids:
                    raise OrchestrationInvariantError(f"Cannot resolve collector {collector_name!r} in the current graph.")
                if self._collector_executor.is_nested_closer(self._collector_node_ids[collector_name]):
                    raise OrchestrationInvariantError(
                        f"Nested collector {collector_name!r} group {group_id!r} requires exactly one output."
                    )
            if self._complete_collector_fire is None or self._route_collector_release is None:
                raise OrchestrationInvariantError(
                    f"Collector {collector_name!r} released a group but the fire-completion seams are not wired."
                )
            # The mint checked all arrivals under lock and completed exactly
            # the quarantines. Only a retried sweep can have settled survivors.
            survivors = outcome.surviving_tokens
            self._record_group_member_terminals(
                self._remaining_collector_survivors(survivors) if retrying else survivors,
                group_id=group_id,
                failure_reason="",
                child_items=[],
                group_failed=False,
                frame_kind=FrameKind.EXPAND,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.COALESCED,
            )
            release = self._route_collector_release(collector_name=collector_name, released_tokens=outcome.released_tokens)
            self._complete_collector_fire(
                collector_name=collector_name,
                group_id=group_id,
                consumed_tokens=tuple(outcome.consumed_tokens),
                scope_row_id=scope_row_id,
                release=release,
                group_losses=self._take_pending_group_losses(),
            )
            # The executor already wrote each quarantined member's terminal;
            # it reaches the live counters and telemetry only once the fire
            # has committed, so a failed fire publishes nothing.
            quarantine_results = tuple(
                RowResult(
                    token=token,
                    final_data=token.row_data,
                    outcome=TerminalOutcome.FAILURE,
                    path=TerminalPath.QUARANTINED_AT_SOURCE,
                )
                for token in outcome.quarantined_tokens
            )
            for token in outcome.quarantined_tokens:
                self._emit_token_completed(token, outcome=TerminalOutcome.FAILURE, path=TerminalPath.QUARANTINED_AT_SOURCE)
            if not outcome.released_tokens:
                return BarrierIntakeDisposition(kind=BarrierIntakeDispositionKind.TERMINAL, results=quarantine_results)
            if release.sink_results:
                return BarrierIntakeDisposition(
                    kind=BarrierIntakeDispositionKind.PENDING_SINK,
                    results=quarantine_results + tuple(replace(result, scheduler_pending_sink=True) for result in release.sink_results),
                )
            return BarrierIntakeDisposition(
                kind=BarrierIntakeDispositionKind.READY_CONTINUATION,
                results=quarantine_results,
                child_items=release.items,
            )

        if outcome.failure_reason:
            self.note_group_failed(closer_name=str(collector_name), group_id=group_id, reason=outcome.failure_reason)
            consumed_tokens = tuple(outcome.consumed_tokens)
            failure_child_items: list[WorkItem] = []
            # Arrived members of a failed group: (FAILURE, UNROUTED) — the
            # spec §6.3 "survivors terminate scope_group_failed" write — plus
            # ONE escalation walk over their shared remaining lineage (an
            # enclosing bound frame, if any, is staged a group_failed loss).
            # Live, no member holds a prior terminal. Resume completing a
            # RECORDED failure verdict may find some or all of them written
            # by the crashed process (the terminals are separate writes before
            # the journal release): those are skipped and still walked.
            unterminalized = self._unterminalized(consumed_tokens)
            cascaded_results = self._record_group_member_terminals(
                consumed_tokens,
                group_id=group_id,
                failure_reason=outcome.failure_reason,
                child_items=failure_child_items,
                group_failed=True,
                frame_kind=FrameKind.EXPAND,
                already_terminal=frozenset(token.token_id for token in consumed_tokens) - {token.token_id for token in unterminalized},
            )
            if consumed_tokens:
                self._scheduler.mark_blocked_barrier_terminal(
                    barrier_key=barrier_key,
                    token_ids=tuple(token.token_id for token in consumed_tokens),
                    coordination_token=self._require_coordination_token(),
                    release_context={
                        "reason": outcome.failure_reason,
                        "released_by": self._scheduler_lease_owner,
                        "scope_row_id": scope_row_id,
                    },
                    group_losses=self._take_pending_group_losses(),
                )
            failure_results: list[RowResult] = []
            for consumed in consumed_tokens:
                self._emit_token_completed(consumed, outcome=TerminalOutcome.FAILURE, path=TerminalPath.UNROUTED)
                failure_results.append(
                    RowResult(
                        token=consumed,
                        final_data=consumed.row_data,
                        outcome=TerminalOutcome.FAILURE,
                        path=TerminalPath.UNROUTED,
                        error=FailureInfo(exception_type="CollectorGroupFailure", message=outcome.failure_reason),
                    )
                )
            return BarrierIntakeDisposition(
                kind=BarrierIntakeDispositionKind.TERMINAL,
                results=(*failure_results, *cascaded_results),
                child_items=tuple(failure_child_items),
            )

        if outcome.closed_without_plugin == GroupSettlementReason.EMPTY_EXPANSION.value and not outcome.consumed_tokens:
            # The opener's filter disposition already owns this loss.
            return None

        raise OrchestrationInvariantError(
            f"CollectorOutcome for collector '{collector_name}' group {group_id!r} is in invalid state: "
            f"held={outcome.held}, released={len(outcome.released_tokens)}, consumed={len(outcome.consumed_tokens)}, "
            f"failure_reason={outcome.failure_reason!r}, closed_without_plugin={outcome.closed_without_plugin!r}"
        )

    def _fire_coalesce_merge(
        self,
        coalesce_name: CoalesceName,
        outcome: CoalesceOutcome,
        *,
        scope_row_id: str,
    ) -> BarrierIntakeDisposition:
        """Complete an intake-time coalesce merge fire (terminal or not).

        Non-terminal: mirrors ``complete_coalesce_merge``'s shape — the merged
        child's READY continuation is inserted atomically with the consumption
        (F1/D6) and the same WorkItem is handed back for the caller's
        idempotent enqueue.

        Terminal: the COALESCED sink-bound result is emitted as a fresh
        PENDING_SINK row in the SAME atomic completion — the merged output is
        journal-durable the moment its inputs are consumed (the pre-§E.2
        in-claim ride to ``mark_pending_sink`` left it memory-only between the
        consumption and the claim disposition).
        """
        if outcome.merged_token is None:  # pragma: no cover - caller checks
            raise OrchestrationInvariantError("merged_token is None in _fire_coalesce_merge")
        if outcome.join_group_id is None:  # pragma: no cover - CoalesceOutcome invariant
            raise OrchestrationInvariantError("join_group_id is None but merged_token is set in _fire_coalesce_merge")
        coalesce_node_id = self._coalesce_node_ids[coalesce_name]
        if self._nav.resolve_next_node(coalesce_node_id) is None:
            terminal_result = self._terminal_coalesce_row_result(
                outcome.merged_token,
                coalesce_name,
                join_group_id=outcome.join_group_id,
                context=f"intake coalesce fire for token '{outcome.merged_token.token_id}'",
            )
            self._complete_coalesce_fire(
                coalesce_name=coalesce_name,
                consumed_tokens=tuple(outcome.consumed_tokens),
                scope_row_id=scope_row_id,
                merged_sink_result=terminal_result,
            )
            return BarrierIntakeDisposition(
                kind=BarrierIntakeDispositionKind.PENDING_SINK,
                results=(replace(terminal_result, scheduler_pending_sink=True),),
            )
        # Every merge entry point uses the processor's nearest-barrier resolver.
        continuation_coalesce_name, continuation_row_union_name, continuation_collector_name = self._merged_continuation_cursor(
            outcome.merged_token, coalesce_name
        )
        merged_item = self._work_items.create(
            token=outcome.merged_token,
            current_node_id=coalesce_node_id,
            # Flat/unnested: the resolved name is unchanged from the
            # just-completed barrier, so supply coalesce_node_id too —
            # restoring WorkItemFactory.create's mismatch cross-check on
            # this path (elspeth-0bd2cde19a round-2 F4). Nested: only the
            # resolved name is known here; create() re-derives the node id.
            coalesce_node_id=(coalesce_node_id if continuation_coalesce_name == coalesce_name else None),
            coalesce_name=continuation_coalesce_name,
            row_union_name=continuation_row_union_name,
            collector_name=continuation_collector_name,
            join_group_id=outcome.join_group_id,
        )
        self._complete_coalesce_fire(
            coalesce_name=coalesce_name,
            consumed_tokens=tuple(outcome.consumed_tokens),
            scope_row_id=scope_row_id,
            merged_item=merged_item,
        )
        return BarrierIntakeDisposition(
            kind=BarrierIntakeDispositionKind.READY_CONTINUATION,
            child_items=(merged_item,),
        )

    def _row_id_for_loss(self, loss: GroupLoss) -> str:
        """Resolve the row-scoped ``scope_row_id`` for the group-loss replay fires.

        The unified ``group_losses`` ledger row carries no ``row_id``, and
        every executor call in ``_replay_group_losses`` is already keyed on
        ``loss.group_id`` (WS4 re-keyed them; nothing transitional remains).
        The only consumers left are the replay fires' ``scope_row_id`` (one
        per closer-kind arm of ``_replay_group_losses`` — a deliberately
        non-enumerating statement, C1 review M-1) — a genuinely row-scoped
        concept the ledger cannot supply, so this resolves it from the
        token's durable ``tokens`` row (every arm needs it: re-keying one arm
        does not free the shim while another still fires): an intake-path
        DB read (leader, once per unadopted loss), NOT the hot accounting
        path, so the pinned "never a DB query" commitment (§4.1) is
        untouched.
        """
        row_id = self._barrier_restore_reads.row_id_for_token(run_id=self._run_id, token_id=loss.token_id)
        if row_id is None:
            raise AuditIntegrityError(
                f"Group-loss {loss.loss_id!r} names token {loss.token_id!r} with no durable tokens row; "
                "the ledger references a token the audit trail never minted."
            )
        return row_id

    def _replay_group_losses(self, ctx: PluginContext | None) -> list[BarrierIntakeDisposition]:
        """spec §6.2 loss intake: mark unadopted durable losses, replay into memory.

        Journal-first: the fenced cursor mark commits BEFORE the in-memory
        replay — a crash between mark and replay loses nothing because the
        takeover restore derives lost_branches from the FULL loss table. For
        ordinary N=1 claim dispositions the coalesce/row_union replay arms
        are structurally idle: the producer already notified in-claim
        (record-then-notify), so ``has_recorded_branch_loss`` (or the
        executor's completed-keys check) dedups every row. Empty aggregation
        is the deliberate exception: it stages without notifying, commits the
        loss with its own barrier, then calls this intake seam so downstream
        consequences cannot precede the durable loss.

        The COLLECTOR arm is the second such exception, by design: the
        in-claim settle seam carries no ``PluginContext`` and a collector
        loss can complete a roster and flush, so the producer only STAGES
        and this replay — which has ``ctx`` — is the one in-memory notify.
        Its dedup predicate is ``CollectorExecutor.has_replayed_member_loss``
        (in-memory only: a takeover restore rebuilds ``pending.lost`` from
        the FULL ledger, adopted losses included, and this replay must not
        re-notify those) — never ``has_recorded_member_loss``, whose durable
        ledger fallback reports the very loss being replayed as already
        recorded and would make this arm a permanent no-op.
        """
        dispositions: list[BarrierIntakeDisposition] = []
        if self._coalesce_executor is None and self._row_union_executor is None and self._collector_executor is None:
            return dispositions
        losses = self._scheduler.list_unadopted_group_losses(
            run_id=self._run_id, verify_lineage=True, bindings=self._group_settlement_bindings()
        )
        if not losses:
            return dispositions
        if ctx is not None and shutdown_requested(ctx.shutdown_event):
            return dispositions
        coordination_token = self._require_coordination_token()
        collector_names = {str(name) for name in self._collector_node_ids}
        row_union_names = {str(name) for name in self._row_union_node_ids}
        for loss in losses:
            if ctx is not None and shutdown_requested(ctx.shutdown_event):
                return dispositions
            # An intake-staged escalation is replayed after sibling arrivals. A
            # takeover may have interrupted the claim that would have parked a
            # sibling already at this closer. Let that claim reach intake first.
            coalesce_name = CoalesceName(loss.closer_name)
            if (
                loss.reason in _ENCLOSING_LOSS_REASONS
                and coalesce_name in self._coalesce_node_ids
                and self._scheduler.group_losses.has_pending_coalesce_sibling(loss, node_id=self._coalesce_node_ids[coalesce_name])
            ):
                continue
            collector = None
            if loss.closer_name in collector_names:
                collector = self._collector_executor
                if collector is None:
                    raise OrchestrationInvariantError(
                        f"Durable group loss {loss.loss_id!r} targets collector {loss.closer_name!r}, but no collector executor is configured."
                    )
                collector.require_group_owner(loss.closer_name, loss.group_id)
            # Mark only the loss this iteration will notify. Once the mark
            # commits, finish that notification even if shutdown arrived in
            # the transaction; collector close defers its fresh plugin arm.
            # Later losses remain eligible for ordinary intake replay.
            self._scheduler.adopt_group_losses(
                loss_ids=[loss.loss_id],
                coordination_token=coordination_token,
            )
            row_id = self._row_id_for_loss(loss)
            if collector is not None:
                if ctx is None:
                    raise OrchestrationInvariantError(
                        f"Durable group loss {loss.loss_id!r} targets collector {loss.closer_name!r} on a replay path "
                        "with no PluginContext (the empty-aggregation flush); ruling 25 makes an aggregation member "
                        "inside a bound region unbuildable, so this loss should not exist. Engine/builder bug."
                    )
                if collector.has_replayed_member_loss(loss.closer_name, loss.group_id, loss.member_key):
                    continue
                collector_outcome = collector.notify_member_lost(
                    loss.closer_name,
                    loss.group_id,
                    loss.member_key,
                    loss.reason,
                    ctx,
                )
                if collector_outcome is None:
                    continue
                collector_disposition = self._dispose_collector_outcome(collector_outcome, scope_row_id=row_id)
                if collector_disposition is not None:
                    dispositions.append(collector_disposition)
                continue
            if loss.closer_name in row_union_names:
                if self._row_union_executor is None or self._complete_row_union_fire is None:
                    raise OrchestrationInvariantError(
                        f"Durable group loss {loss.loss_id!r} targets row_union {loss.closer_name!r}, "
                        "but no row_union executor/completion seam is configured."
                    )
                if self._row_union_executor.has_recorded_branch_loss(loss.closer_name, loss.group_id, loss.member_key):
                    continue
                row_union_outcome = self._row_union_executor.notify_branch_lost(
                    coordination_token=coordination_token,
                    row_union_name=loss.closer_name,
                    fork_group_id=loss.group_id,
                    lost_branch=loss.member_key,
                    reason=loss.reason,
                )
                if row_union_outcome is None:
                    continue
                if not row_union_outcome.failure_reason:
                    raise OrchestrationInvariantError(f"Replayed row_union group loss {loss.loss_id!r} produced a non-failure outcome.")
                consumed_tokens = tuple(row_union_outcome.consumed_tokens)
                # loss.group_id IS the failed group's own id — no need to
                # re-derive it from a consumed token's lineage.
                self.note_group_failed(closer_name=loss.closer_name, group_id=loss.group_id, reason=row_union_outcome.failure_reason)
                self._complete_row_union_fire(
                    row_union_name=RowUnionName(loss.closer_name),
                    consumed_tokens=consumed_tokens,
                    scope_row_id=row_id,
                )
                for consumed_token in consumed_tokens:
                    self._emit_token_completed(consumed_token, outcome=TerminalOutcome.FAILURE, path=TerminalPath.UNROUTED)
                dispositions.append(
                    BarrierIntakeDisposition(
                        kind=BarrierIntakeDispositionKind.TERMINAL,
                        results=failed_barrier_group_results(
                            consumed_tokens, exception_type="RowUnionFailure", failure_reason=row_union_outcome.failure_reason
                        ),
                    )
                )
                continue
            if self._coalesce_executor is None:
                raise OrchestrationInvariantError(
                    f"Durable group loss {loss.loss_id!r} targets coalesce {loss.closer_name!r}, but no coalesce executor is configured."
                )
            if self._coalesce_executor.has_recorded_branch_loss(loss.closer_name, loss.group_id, loss.member_key):
                continue
            outcome = self._coalesce_executor.notify_branch_lost(
                coordination_token=coordination_token,
                coalesce_name=loss.closer_name,
                fork_group_id=loss.group_id,
                lost_branch=loss.member_key,
                reason=loss.reason,
            )
            if outcome is None:
                self.note_loss_at_coalesce(coalesce_name=loss.closer_name, group_id=loss.group_id)
                continue
            dispositions.append(self._dispose_coalesce_verdict(CoalesceName(loss.closer_name), loss.group_id, outcome))
        return dispositions

    def _dispose_coalesce_verdict(
        self, coalesce_name: CoalesceName, group_id: str, outcome: CoalesceOutcome, *, restored: bool = False
    ) -> BarrierIntakeDisposition:
        """Publish one restored or loss-triggered group verdict through the normal settlement channel."""
        if outcome.merged_token is not None:
            return self._fire_coalesce_merge(coalesce_name, outcome, scope_row_id=outcome.merged_token.row_id)
        if not outcome.failure_reason:
            raise OrchestrationInvariantError(f"Coalesce {coalesce_name!r} group {group_id!r} produced no merge or failure verdict")
        self.note_group_failed(closer_name=str(coalesce_name), group_id=group_id, reason=outcome.failure_reason)
        child_items: list[WorkItem] = []
        results = self._settle_failed_coalesce_group(
            tuple(outcome.consumed_tokens),
            coalesce_name=coalesce_name,
            group_id=group_id,
            failure_reason=outcome.failure_reason,
            child_items=child_items,
            losses_ride_claim=False,
            resume_recorded_terminals=restored,
        )
        return BarrierIntakeDisposition(kind=BarrierIntakeDispositionKind.TERMINAL, results=tuple(results), child_items=tuple(child_items))

    def replay_durable_group_losses(self, ctx: PluginContext | None = None) -> tuple[BarrierIntakeDisposition, ...]:
        """Replay committed loss-ledger entries after their producer commits.

        The one caller without a ``ctx`` is the empty-aggregation flush
        (``RowProcessor._complete_aggregation_flush``): ruling 25 bans an
        aggregation inside any bound region, so its members carry no bound
        frame and it can stage no collector loss — the collector arm below
        fails closed if that ever stops being true, rather than flushing
        with a context it does not have.
        """
        return tuple(self._replay_group_losses(ctx))

    # ─────────────────────────────────────────────────────────────────────
    # Escalation — intake-only, verdicts wait for settlement (spec §6.3, Task 8)
    # ─────────────────────────────────────────────────────────────────────

    def note_group_failed(self, *, closer_name: str, group_id: str, reason: str) -> None:
        """Park a closer FAIL verdict for intake-time escalation (spec §6.3).

        Idempotent in-memory park. A verdict that no intake pass has staged
        is lost with the process; the first intake pass after a restore parks
        it again from the audit record (``_repark_restored_group_failures``).
        Escalation staging is idempotent on the ledger's natural key."""
        self._park_enclosing_loss(closer_name, group_id, _EnclosingLoss(failure_reason=reason))

    def note_loss_at_coalesce(self, *, coalesce_name: str, group_id: str) -> None:
        """Park the group's failure again if the loss reached a group that had already failed.

        A claim can fail its group, and commit that, before its own loss
        commits. If the worker stops in between, the record shows a failed
        group and no loss, so a restore cannot tell that the enclosing member
        is owed one. The claim runs again and reports the same loss here. In
        an uninterrupted run the verdict is still parked, because it waits
        for the roster that this loss completes.
        """
        if self._coalesce_executor is not None and self._coalesce_executor.closed_by_failure(coalesce_name, group_id):
            self.note_group_failed(closer_name=coalesce_name, group_id=group_id, reason=_RESTORED_GROUP_FAILURE_REASON)

    def _park_enclosing_loss(self, closer_name: str, group_id: str, note: _EnclosingLoss) -> None:
        # Restored evidence and live loss replay may describe the same close.
        # Preserve the original note and reject a contradictory disposition.
        key = (closer_name, group_id)
        if key not in self._failed_group_notes:
            self._failed_group_notes[key] = note
            return
        previous = self._failed_group_notes[key]
        if previous.ledger_reason != note.ledger_reason:
            raise AuditIntegrityError(
                f"Group {group_id!r} at {closer_name!r} has conflicting enclosing losses "
                f"{previous.ledger_reason!r} and {note.ledger_reason!r}."
            )

    def _repark_restored_group_failures(self) -> None:
        """Recover enclosing losses owed by failed groups and all-lost best-effort collectors.

        Runs once, at first intake or at the owed-work count if shutdown
        comes first. The candidates are read from the audit record.
        ``_finish_intake_pass`` then stages each one through the usual roster,
        opener and natural-key checks. A verdict the
        coalesce restore sweep parks as well lands on the same key.
        """
        self._group_failure_repark_owed = False
        bindings = self._group_settlement_bindings()
        if not isinstance(self._barrier_restore_reads, BarrierRestoreReadModel):
            if not bindings.escalation_candidate_closers():
                return
            raise OrchestrationInvariantError("Re-parking restored group failures requires the barrier restore read model")
        failed = self._settlement.failed_groups(
            run_id=self._run_id,
            bindings=bindings,
            restore=self._barrier_restore_reads,
        )
        for group in failed:
            if group.all_members_lost:
                self._park_enclosing_loss(group.closer_name, group.group_id, _EnclosingLoss(failure_reason=None))
            else:
                self.note_group_failed(closer_name=group.closer_name, group_id=group.group_id, reason=_RESTORED_GROUP_FAILURE_REASON)

    def _group_settlement_bindings(self) -> GroupBindingView:
        if self._settlement_bindings is None:
            self._settlement_bindings = group_binding_view_from_bindings(self._group_bindings.bindings)
        return self._settlement_bindings

    def _note_coalesce_group_failed_from_token(self, *, closer_name: str, token: TokenInfo, reason: str) -> None:
        """Park a FAIL verdict keyed on the arriving/consumed token's innermost
        FORK frame (spec §6.3) — a SEARCH via ``path_fork_group_id``, never
        ``[-1]``. Until META-38 this indexed ``[-1]`` on the argument that a
        coalesce closer's own frame is always the token's innermost frame
        (coalesce and fork are LIFO-nested). That is FALSE for a collector
        RELEASE arriving from inside the branch: it carries its own
        release-group EXPAND frame innermost, so ``[-1]`` parked the verdict
        under the release group — a group no closer owns — and the
        escalation staged against a phantom key. The same search
        `_note_row_union_group_failed_from_token` uses (and the same one
        ``truncate_at_closer_frame`` anchors on through
        ``innermost_fork_frame``) resolves the branch's FORK frame wherever
        it sits. Empty ``lineage_path`` is unreachable in production (every
        fork child mints one) — tolerated as a silent no-op here only
        because dispatch-only synthetic test fixtures build lineage-free
        tokens on purpose, mirroring `_record_group_member_terminals`'s own
        empty-input tolerance; a non-empty path with NO FORK frame at all
        is lineage corruption and fails closed."""
        if not token.lineage_path:
            return
        self.note_group_failed(
            closer_name=closer_name, group_id=self._arriving_fork_group_id(closer_name=closer_name, token=token), reason=reason
        )

    def _arriving_fork_group_id(self, *, closer_name: str, token: TokenInfo) -> str:
        """The FORK group a token arriving at (or consumed by) coalesce
        ``closer_name`` belongs to — its innermost FORK frame, SEARCHED via
        ``path_fork_group_id`` (META-38: a collector release inside the
        branch carries its release-group EXPAND frame above the FORK frame).
        This is the closer's own group id, handed to the settle seam and to
        the FAIL-verdict park. No FORK frame anywhere is lineage corruption
        — a token cannot reach a coalesce closer without one."""
        group_id = path_fork_group_id(token.lineage_path)
        if group_id is None:
            raise OrchestrationInvariantError(
                f"coalesce closer {closer_name!r}: token {token.token_id!r} carries no FORK frame anywhere in its "
                f"lineage_path ({token.lineage_path!r}); a token cannot reach a coalesce closer without one — "
                "lineage corruption."
            )
        return group_id

    def _note_row_union_group_failed_from_token(self, *, closer_name: str, token: TokenInfo, reason: str) -> None:
        """Park a FAIL verdict using the token's innermost FORK frame (spec
        §6.3) — a SEARCH, never ``[-1]``. Unlike coalesce, row_union does
        not strictly LIFO-nest with an intervening multi-row transform: a
        row-multiplying transform inside the branch (e.g. an expand) can
        legally stack an EXPAND frame on top of the branch's FORK frame
        before the token reaches the union (elspeth-a5b86149d4,
        `pop_fork_frame`'s own docstring,
        tests/integration/pipeline/test_row_union_branch_cardinality.py) —
        the same reason `pop_fork_frame` searches for its FORK frame
        "wherever it sits" rather than popping the innermost one.
        `path_fork_group_id` performs that same innermost-first search. A
        token that reached a row_union closer always carries SOME FORK
        frame (that is how it got routed here); a lineage with no FORK
        frame at all is lineage corruption, not a legal shape — this fails
        closed rather than silently discarding the verdict."""
        group_id = path_fork_group_id(token.lineage_path)
        if group_id is None:
            raise OrchestrationInvariantError(
                f"row_union closer {closer_name!r} FAIL verdict for token {token.token_id!r} carries no FORK "
                f"frame anywhere in its lineage_path ({token.lineage_path!r}); a token cannot reach a "
                "row_union closer without one — lineage corruption."
            )
        self.note_group_failed(closer_name=closer_name, group_id=group_id, reason=reason)

    def _binding_for_closer_name(self, closer_name: str) -> GroupBinding | None:
        """The binding for a closer (spec §7 rule 1: a closer closes at
        most one group, so ``closer_name`` resolves at most one binding).
        ``None`` means this build's registry carries no binding for the
        closer at all — a bare legacy processor wired only through
        ``branch_to_coalesce``/``branch_to_row_union`` (no ``group_bindings``),
        never a real built graph (``build_group_binding_registry`` mints a
        binding for every coalesce/row_union node a bound fork actually
        routes to). Treated as inert by the caller, matching
        ``GroupBindingRegistry.binding_for``'s own "no binding = nothing
        tracked" contract (spec §2) rather than raising."""
        for binding in self._group_bindings.bindings:
            if binding.closer_name == closer_name:
                return binding
        return None

    def _group_roster_settled(self, *, closer_name: str, group_id: str, binding: GroupBinding) -> bool:
        """Whether every minted member of the failed group has durably closed
        (spec §6.3 item 2); the shared read is
        :meth:`GroupSettlementReads.roster_settled`. FORK rosters are the
        binding's static `member_roster` (the config roster authority)."""
        return self._settlement.roster_settled(
            run_id=self._run_id, closer_name=closer_name, group_id=group_id, kind=binding.kind, fork_roster=binding.member_roster
        )

    def registered_closer_for_frame(self, frame: LineageFrame) -> str | None:
        """Recover a missing EXPAND registration before walking past a collector."""
        binding = self._group_bindings.binding_for(frame)
        if binding is None and frame.kind is FrameKind.EXPAND and self._rederive_expand_binding is not None:
            binding = self._rederive_expand_binding(frame)
        return None if binding is None else binding.closer_name

    def _escalated_member_token_id(self, *, failed_group_id: str, enclosing: LineageFrame) -> str:
        """The ONE token identity an escalated loss is recorded against
        (final review F1): the LIVE token at the enclosing frame, resolved by
        the same `resolve_group_member_token` the in-claim escalated walk
        uses (`RowProcessor._resolve_member_token_id`, Ruling 42) — so the
        two escalation write sites cannot disagree on a natural key and trip
        `record_group_loss`'s same-key-different-token Tier-1 check.

        Cross-checked against `group_records.opener_token_id` (spec §6.3
        item 4): the failed group's opener IS the enclosing member it
        consumed, and a group that FAILED minted no successor, so the two
        must coincide. A mismatch means a successor was minted at that frame
        by a group the ledger says failed — lineage corruption, fail closed.
        The shared read is :meth:`GroupSettlementReads.escalated_member_token`."""
        return self._settlement.escalated_member_token(run_id=self._run_id, failed_group_id=failed_group_id, enclosing=enclosing)

    def _stage_escalation_loss(self, spec: GroupLossSpec, *, frame_kind: FrameKind, binding: GroupBinding) -> None:
        """Durable escalation write (spec §6.3): authenticate against the
        roster authority, then append — inside the fenced adoption
        transaction (no claimed token exists at intake time, so this
        substitutes for the in-claim claim-guard `_stage_group_loss` uses).
        The staged row is picked up by the NEXT intake pass's
        `_replay_group_losses` (which notifies the enclosing executor) —
        that is the one-pass-per-drain-cycle latency the spec accepts."""
        coordination_token = self._require_coordination_token()
        self._scheduler.stage_escalation_loss(
            spec=spec,
            frame_kind=frame_kind,
            declared_roster=binding.member_roster if frame_kind is FrameKind.FORK else None,
            recorded_by=self._scheduler_lease_owner,
            coordination_token=coordination_token,
        )

    def _stage_pending_escalations(self) -> None:
        """Leader-only escalation pass, run once per intake iteration AFTER
        durable-loss replay: for each parked closure whose roster has
        durably closed, stage ONE loss against the enclosing bound frame in
        the adoption transaction, authenticated against the roster
        authority, then notify the enclosing closer via the normal replay
        machinery on the next pass.

        A best-effort close uses "all_members_lost". A failure uses
        the bare category token "group_failed" (spec §6.3 item 5)
        — NEVER conflated with "row_union_group_failed" (a direct row-union
        closure): "group_failed" names an ESCALATED loss, where an inner
        group's failure consumed the outer member; "row_union_group_failed"
        names a row-union group's OWN direct closure. Consumers key routing
        decisions on this distinction.
        """
        for (closer_name, group_id), note in list(self._failed_group_notes.items()):
            failed_binding = self._binding_for_closer_name(closer_name)
            if failed_binding is None:
                # No roster authority for this closer at all (see
                # _binding_for_closer_name) — cannot authenticate or even
                # check settlement; discard rather than crash a run over a
                # test-harness/legacy-wiring gap that never arises from a
                # real built graph: build_group_binding_registry guarantees a
                # binding for every executable coalesce/row_union/collector
                # closer (collector closers are reachable here since the
                # integration lift; archived issue elspeth-c00a82bf97).
                del self._failed_group_notes[(closer_name, group_id)]
                continue
            if not self._group_roster_settled(closer_name=closer_name, group_id=group_id, binding=failed_binding):
                continue
            enclosing = self._settlement.enclosing_frame(
                run_id=self._run_id,
                group_id=group_id,
                closer_for_frame=self.registered_closer_for_frame,
            )
            if enclosing is None:
                del self._failed_group_notes[(closer_name, group_id)]
                continue  # outermost: declared terminal handling already ran (ruling 19)
            frame, enclosing_closer = enclosing
            binding = self._binding_for_closer_name(enclosing_closer)
            if binding is None:
                raise OrchestrationInvariantError(f"Enclosing closer {enclosing_closer!r} has no group binding.")
            spec = GroupLossSpec(
                closer_name=binding.closer_name,
                group_id=frame.group_id,
                member_key=frame.member_key,
                token_id=self._escalated_member_token_id(failed_group_id=group_id, enclosing=frame),
                reason=note.ledger_reason,
            )
            self._stage_escalation_loss(spec, frame_kind=frame.kind, binding=binding)
            del self._failed_group_notes[(closer_name, group_id)]


class BarrierRecoveryCoordinator:
    """F1 resume restore: rebuild barrier state from journal + audit tables."""

    def __init__(
        self,
        *,
        run_id: str,
        scheduler: TokenSchedulerRepository,
        barrier_restore_reads: BarrierRestoreReadModel,
        execution: ExecutionRepository,
        aggregation_executor: AggregationExecutor,
        coalesce_executor: CoalesceExecutor | None,
        clock: Clock,
        aggregation_settings: Mapping[NodeID, AggregationSettings],
        coalesce_node_ids: Mapping[CoalesceName, NodeID],
        coordination_token: CoordinationToken,
        scheduler_lease_owner: str,
        row_union_executor: RowUnionExecutor | None = None,
        row_union_node_ids: Mapping[RowUnionName, NodeID] | None = None,
        released_row_union_items: Callable[..., tuple[WorkItem, ...]] | None = None,
        complete_row_union_fire: Callable[..., None] | None = None,
        emit_token_completed: Callable[..., None] | None = None,
        complete_committed_aggregation_residual: Callable[[CommittedAggregationResidual, Sequence[TokenWorkItem]], None] | None = None,
        prepare_committed_aggregation_output: (
            Callable[[CommittedAggregationOutputReceipt, Sequence[TokenWorkItem]], _PreparedAggregationRoute] | None
        ) = None,
        complete_committed_aggregation_output: Callable[[_PreparedAggregationRoute], None] | None = None,
        prepare_recorded_aggregation_failure: (
            Callable[[RecordedAggregationFailure, Sequence[TokenWorkItem]], _FailedFlushDisposition] | None
        ) = None,
        complete_recorded_aggregation_failure: Callable[[_FailedFlushDisposition], object] | None = None,
        complete_committed_coalesce_residual: Callable[[CommittedCoalesceResidual, Sequence[TokenWorkItem]], None] | None = None,
        prepare_committed_collector_release: Callable[[CommittedCollectorResidual], CollectorRelease] | None = None,
        complete_committed_collector_residual: (
            Callable[[CommittedCollectorResidual, tuple[TokenInfo, ...], CollectorRelease], None] | None
        ) = None,
        closer_for_frame: Callable[[LineageFrame], str | None] | None = None,
        collector_executor: CollectorExecutor | None = None,
        collector_node_ids: Mapping[CollectorName, NodeID] | None = None,
    ) -> None:
        self._run_id = run_id
        self._scheduler = scheduler
        self._barrier_restore_reads = barrier_restore_reads
        self._closer_for_frame = closer_for_frame
        self._collector_executor = collector_executor
        self._collector_node_ids: Mapping[CollectorName, NodeID] = collector_node_ids or {}
        self._execution = execution
        self._aggregation_executor = aggregation_executor
        self._coalesce_executor = coalesce_executor
        self._clock = clock
        self._aggregation_settings = aggregation_settings
        self._coalesce_node_ids = coalesce_node_ids
        self._coordination_token = coordination_token
        self._scheduler_lease_owner = scheduler_lease_owner
        self._row_union_executor = row_union_executor
        self._row_union_node_ids: Mapping[RowUnionName, NodeID] = row_union_node_ids or {}
        self._released_row_union_items = released_row_union_items
        self._complete_row_union_fire = complete_row_union_fire
        self._emit_token_completed = emit_token_completed
        self._complete_committed_aggregation_residual = complete_committed_aggregation_residual
        self._prepare_committed_aggregation_output = prepare_committed_aggregation_output
        self._complete_committed_aggregation_output = complete_committed_aggregation_output
        self._prepare_recorded_aggregation_failure = prepare_recorded_aggregation_failure
        self._complete_recorded_aggregation_failure = complete_recorded_aggregation_failure
        self._complete_committed_coalesce_residual = complete_committed_coalesce_residual
        self._prepare_committed_collector_release = prepare_committed_collector_release
        self._complete_committed_collector_residual = complete_committed_collector_residual

    def _require_coordination_token(self) -> CoordinationToken:
        if not isinstance(self._coordination_token, CoordinationToken):
            raise OrchestrationInvariantError("Barrier recovery requires the admitted leader token")
        return self._coordination_token

    def restore_from_journal(self, restore: BarrierJournalRestoreContext) -> None:
        """Rebuild aggregation buffers and coalesce pendings from journal BLOCKED rows.

        F1 resume path. The journal (token_work_items BLOCKED rows with a
        non-NULL barrier_key) is authoritative for buffered/held token
        payloads; counters, batch membership, hold state ids and attempt
        offsets derive from audit tables; the checkpoint contributes only
        the underivable scalars (``restore.barrier_scalars``).

        Discipline: ALL derivations complete (and raise, if they must) before
        any executor restore call mutates executor memory. The coalesce restore
        is a single all-or-nothing call (its contract — a second call would
        discard the first); aggregation restores run per node afterwards, each
        internally validate-before-mutate. That covers memory, not the journal:
        the coalesce, row_union and collector pre-hold resets are durable,
        leader-fenced, idempotent journal writes, each committed before its
        executor's strict restore. If that restore, or a later one, then
        refuses, the resume fails with those rows already back at
        intake-pending; the next resume reads them as intake-pending and the
        journal-first intake adopts them again.

        BLOCKED rows manufactured by the pre-epoch-20 blob-materialization
        restore path lacked ``barrier_blocked_at``; that writer is deleted and
        the epoch-20 delete-the-DB policy retired its rows, so the executors'
        NULL-means-corruption assert is honest — no live DB carries them.

        Raises:
            AuditIntegrityError: On any journal/audit disagreement (orphan
                barrier_key, missing/foreign batch ids, membership mismatch,
                NULL barrier_blocked_at, missing hold state ...).
        """
        # ADR-047: every hold age this restore derives is measured as Landscape
        # database time minus the row's database-stamped barrier_blocked_at,
        # so a leader whose process clock has drifted cannot fire or starve a
        # timeout by the size of its drift. The monotonic clock still paces
        # the restored triggers.
        now = self._scheduler.database_now()
        # ADR-030 §E.4 belt: one run-wide duplicate-acceptance sweep at restore
        # entry. token_outcomes has NO non-terminal uniqueness — the adoption
        # CAS is the structural guard; >1 live BUFFERED rows for a token means
        # a deposed leader's unfenced intake wrote a second acceptance.
        duplicate_acceptances = self._barrier_restore_reads.find_duplicate_live_buffered_acceptances(self._run_id)
        if duplicate_acceptances:
            details = ", ".join(f"{token_id} ({count} live BUFFERED)" for token_id, count in duplicate_acceptances)
            raise AuditIntegrityError(
                f"Barrier journal restore for run {self._run_id!r} (resume checkpoint "
                f"{restore.resume_checkpoint_id!r}) found duplicate live BUFFERED acceptances: {details}. "
                "A deposed leader's unfenced intake wrote a second acceptance — refusing silent latest-wins."
            )
        items = self._scheduler.list_blocked_barrier_items(run_id=self._run_id)
        # Spec §4.3 codec-vs-table bidirectional check: each journal row's
        # decoded lineage_path must equal its token_lineage_frames rows
        # exactly, before any executor restore call mutates state.
        self._barrier_restore_reads.verify_lineage_journal_consistency(self._run_id, items)
        scalars = restore.barrier_scalars if restore.barrier_scalars is not None else BarrierScalars(aggregation={}, coalesce={})

        # ---- Partition (design D1) ----------------------------------------
        # A BLOCKED row's barrier KIND is decided by its barrier_key ONLY:
        # barrier_key == coalesce_name        -> coalesce barrier
        # barrier_key == str(aggregation node_id) -> aggregation barrier
        # NEVER partition on node_id (a BLOCKED row's node_id is the
        # enqueue-time cursor, not the barrier owner) and NEVER on
        # coalesce_name (aggregation rows may carry non-NULL coalesce_name
        # LINEAGE for tokens that will coalesce after the flush).
        coalesce_keys: set[str] = {str(name) for name in self._coalesce_node_ids}
        row_union_keys: set[str] = {str(name) for name in self._row_union_node_ids}
        aggregation_keys: set[str] = {str(node_id) for node_id in self._aggregation_settings}
        ambiguous = (coalesce_keys & aggregation_keys) | (row_union_keys & aggregation_keys) | (coalesce_keys & row_union_keys)
        if ambiguous:
            raise OrchestrationInvariantError(
                f"Barrier-key namespace collision among coalesce names, row_union names and aggregation node ids: {sorted(ambiguous)}. "
                "The journal restore partition cannot disambiguate BLOCKED rows for these keys."
            )

        collector_names: set[str] = {str(name) for name in self._collector_node_ids}
        collector_node_by_name: dict[str, str] = {str(name): str(node_id) for name, node_id in self._collector_node_ids.items()}
        # Each collector row's (own collector node, own group id), derived ONCE
        # here by the same frame the barrier_key check below accepts, so the
        # pre-hold partition can never key a row differently from this check.
        collector_scope_by_work_item: dict[str, tuple[str, str]] = {}
        unadopted_collector_groups: set[str] = set()
        agg_items_by_node: dict[NodeID, list[TokenWorkItem]] = {}
        coalesce_items: list[TokenWorkItem] = []
        row_union_items: list[TokenWorkItem] = []
        collector_items: list[TokenWorkItem] = []
        intake_pending_count = 0
        for item in items:
            if item.barrier_key is None:  # pragma: no cover - excluded by the query contract
                raise AuditIntegrityError(
                    f"list_blocked_barrier_items returned a row without barrier_key "
                    f"(work_item_id={item.work_item_id!r}, run {self._run_id!r})."
                )
            # A collector row is recognised by its CURSOR (its compound
            # collector:<name>:<group_id> key cannot sit in a name set), and
            # the key must agree with that cursor plus the row's own EXPAND
            # frame — the same two-authority check the live intake applies.
            is_collector_row = item.collector_name is not None and item.collector_name in collector_names
            if is_collector_row:
                if self._collector_executor is None:
                    raise OrchestrationInvariantError(
                        f"BLOCKED collector journal row for token {item.token_id!r} (run {self._run_id!r}) names collector "
                        f"{item.collector_name!r} but no CollectorExecutor is configured."
                    )
                own = innermost_own_frame(item.lineage_path, is_release_group=self._collector_executor.is_release_group)
                frame = None if own is None else own[1]
                expected_key = (
                    collector_barrier_key(str(item.collector_name), frame.group_id)
                    if frame is not None and frame.kind is FrameKind.EXPAND
                    else None
                )
                # A missing frame derives no key, so it fails the comparison
                # too; naming it first only narrows ``frame`` for the record.
                if frame is None or item.barrier_key != expected_key:
                    raise AuditIntegrityError(
                        f"BLOCKED collector journal row for token {item.token_id!r} (run {self._run_id!r}) carries "
                        f"barrier_key {item.barrier_key!r} but its cursor {item.collector_name!r} and lineage "
                        f"{item.lineage_path!r} derive {expected_key!r}; journal corruption — refusing to resume."
                    )
                collector_scope_by_work_item[item.work_item_id] = (collector_node_by_name[str(item.collector_name)], frame.group_id)
                if item.barrier_adopted_epoch is None:
                    unadopted_collector_groups.add(frame.group_id)
            elif (
                item.barrier_key not in coalesce_keys
                and item.barrier_key not in row_union_keys
                and item.barrier_key not in aggregation_keys
            ):
                raise AuditIntegrityError(
                    f"BLOCKED journal row for token {item.token_id!r} (run {self._run_id!r}, resume "
                    f"checkpoint {restore.resume_checkpoint_id!r}) carries orphan barrier_key "
                    f"{item.barrier_key!r} (collector_name={item.collector_name!r}): not a configured coalesce "
                    f"({sorted(coalesce_keys)}), row_union ({sorted(row_union_keys)}), aggregation node "
                    f"({sorted(aggregation_keys)}), or collector ({sorted(collector_names)}). The journal references a "
                    "barrier this pipeline no longer has — refusing to resume."
                )
            if item.barrier_adopted_epoch is None:
                # ADR-030 §E.2/§E.4: an intake-pending row was deposited but
                # never adopted (crash between mark_blocked and adoption, or a
                # mid-adoption rollback). It has NO batch_members/BUFFERED
                # rows and NO executor memory to restore — the legitimate
                # disposition is the next drain iteration's journal-first
                # intake, which adopts it under THIS leader's epoch.
                intake_pending_count += 1
                continue
            if is_collector_row:
                collector_items.append(item)
            elif item.barrier_key in coalesce_keys:
                coalesce_items.append(item)
            elif item.barrier_key in row_union_keys:
                row_union_items.append(item)
            else:
                agg_items_by_node.setdefault(NodeID(item.barrier_key), []).append(item)
        if intake_pending_count:
            logger.info(
                "barrier journal restore: %d intake-pending BLOCKED row(s) left for the journal-first intake (run %s)",
                intake_pending_count,
                self._run_id,
            )
        # Adopted rows only from here down: derivations (attempt offsets,
        # batch ids, hold state ids) cover restored memory, not intake-pending
        # rows.
        items = [
            *coalesce_items,
            *row_union_items,
            *collector_items,
            *(item for node_items in agg_items_by_node.values() for item in node_items),
        ]
        if collector_items and self._collector_executor is None:
            raise OrchestrationInvariantError(
                f"Journal has {len(collector_items)} adopted BLOCKED collector rows but no CollectorExecutor is configured."
            )
        if coalesce_items and self._coalesce_executor is None:
            raise OrchestrationInvariantError(
                f"Journal has {len(coalesce_items)} BLOCKED coalesce rows but no CoalesceExecutor is configured."
            )
        if row_union_items and self._row_union_executor is None:
            raise OrchestrationInvariantError(
                f"Journal has {len(row_union_items)} adopted BLOCKED row_union rows but no RowUnionExecutor is configured."
            )

        # ---- Audit derivations (no mutation yet) ---------------------------
        # Attempt offsets: max node_states attempt per journal token, + 1.
        # Derived here with ONE focused query over exactly the journal tokens
        # this restore re-drives.
        token_ids = [item.token_id for item in items]
        max_attempts = self._barrier_restore_reads.get_max_node_state_attempts(self._run_id, token_ids) if token_ids else {}
        attempt_offsets: dict[str, int] = {
            token_id: (max_attempts[token_id] if token_id in max_attempts else -1) + 1 for token_id in token_ids
        }

        # Per-node batch metadata for every configured aggregation node.
        agg_plans: list[_AggregationRestorePlan] = []
        committed_aggregation_plans: list[tuple[CommittedAggregationResidual, tuple[TokenWorkItem, ...]]] = []
        committed_aggregation_output_plans: list[_PreparedAggregationRoute] = []
        recorded_failure_plans: list[_FailedFlushDisposition] = []
        committed_coalesce_plans: list[tuple[CommittedCoalesceResidual, tuple[TokenWorkItem, ...]]] = []
        failed_coalesce_plans: list[tuple[tuple[str, str], str, tuple[TokenInfo, ...]]] = []
        if self._aggregation_settings:
            members_by_batch: dict[str, list[str]] = {}
            for member in self._execution.get_all_batch_members_for_run(self._run_id):
                members_by_batch.setdefault(member.batch_id, []).append(member.token_id)
            batches_by_node: dict[str, list[Batch]] = {}
            for batch in self._execution.get_batches(self._run_id):
                batches_by_node.setdefault(str(batch.aggregation_node_id), []).append(batch)

            for node_id in sorted(self._aggregation_settings, key=str):
                node_items = agg_items_by_node[node_id] if node_id in agg_items_by_node else []
                # Reconciliation join (configured nodes against audit batches): a
                # configured node with no batches yet (batches are created
                # lazily on first row arrival) legitimately has zero rows, so
                # absence is an empty bucket, not Tier-1 corruption.
                node_batches = batches_by_node[str(node_id)] if str(node_id) in batches_by_node else []
                # COUNT(DISTINCT token_id), not raw COUNT: retry_batch COPIES
                # members into the retry batch, and handle_incomplete_batches
                # runs BEFORE this derivation on resume — a raw count would
                # double-count every member of a retried batch.
                accepted_count_total = len(
                    {
                        member_token
                        for node_batch in node_batches
                        for member_token in (members_by_batch[node_batch.batch_id] if node_batch.batch_id in members_by_batch else ())
                    }
                )
                completed_flush_count = sum(1 for node_batch in node_batches if node_batch.status is BatchStatus.COMPLETED)
                node_scalars = (
                    scalars.aggregation[str(node_id)] if str(node_id) in scalars.aggregation else AggregationNodeScalars(None, None)
                )
                # ---- ADR-030 §E.3a aggregation reconcile (elspeth-55546a6fd6) ---
                # A flush whose cross-check raises a Tier-1 declaration-contract
                # violation records terminal FAILURE/UNROUTED token_outcomes for
                # every buffered token (RowProcessor._record_flush_violation) and
                # the run then dies before any journal release. That strands
                # durable BLOCKED rows whose tokens are
                # already terminally failed: they carry NO live BUFFERED outcome,
                # so _derive_restored_batch_id below would refuse loudly and
                # brick EVERY resume attempt. Mirror the coalesce §E.3a holdless
                # path: the tokens are done — journal-release their orphaned
                # BLOCKED rows here (under this leader's coordination token) and
                # drop them from the restore set so the deriver sees only live
                # tokens. A fully-reconciled node then falls through to the
                # counter-only branch below ("flushes all FAILED" — exactly the
                # state that branch already anticipates).
                #
                # A FAILED flush that returned its error has no such window
                # since operator ruling B3: a discarded batch's
                # (FAILURE, QUARANTINED_AT_SOURCE) terminals ride the same
                # complete_barrier transaction that consumes its BLOCKED rows,
                # and a batch routed to its on_error sink writes no
                # processor-side terminal. So the reconcile stays scoped to
                # (FAILURE, UNROUTED) and never needs the discard pair.
                #
                # A successful transform-mode flush may have committed its
                # batch result and expanded children before complete_barrier.
                # Rebuild that continuation from the durable expansion receipt
                # first; the processor callback publishes it with the exact
                # BLOCKED membership through strict complete_barrier.
                if node_items:
                    committed_residuals = self._barrier_restore_reads.list_committed_aggregation_residuals(
                        self._run_id,
                        aggregation_node_id=str(node_id),
                        blocked_token_ids=[item.token_id for item in node_items],
                    )
                    for aggregation_residual in committed_residuals:
                        if self._complete_committed_aggregation_residual is None:
                            raise OrchestrationInvariantError(
                                "Committed aggregation residual recovery requires the processor continuation callback"
                            )
                        member_ids = frozenset(aggregation_residual.member_token_ids)
                        residual_items = tuple(item for item in node_items if item.token_id in member_ids)
                        if len(residual_items) != len(aggregation_residual.member_token_ids):
                            raise AuditIntegrityError(
                                f"Committed aggregation residual {aggregation_residual.batch_id!r} at node {node_id!r} "
                                "does not match its exact BLOCKED journal snapshot"
                            )
                        committed_aggregation_plans.append((aggregation_residual, residual_items))
                        node_items = [item for item in node_items if item.token_id not in member_ids]

                if node_items:
                    output_receipts = self._barrier_restore_reads.list_committed_aggregation_output_receipts(
                        self._run_id,
                        aggregation_node_id=str(node_id),
                        blocked_token_ids=[item.token_id for item in node_items],
                    )
                    for output_receipt in output_receipts:
                        if self._prepare_committed_aggregation_output is None or self._complete_committed_aggregation_output is None:
                            raise OrchestrationInvariantError(
                                "Committed aggregation output recovery requires prepare and completion callbacks"
                            )
                        member_ids = frozenset(output_receipt.member_token_ids)
                        residual_items = tuple(item for item in node_items if item.token_id in member_ids)
                        if len(residual_items) != len(output_receipt.member_token_ids):
                            raise AuditIntegrityError(
                                f"Committed aggregation output {output_receipt.batch_id!r} at node {node_id!r} "
                                "does not match its exact BLOCKED journal snapshot"
                            )
                        prepared_route = self._prepare_committed_aggregation_output(output_receipt, residual_items)
                        committed_aggregation_output_plans.append(prepared_route)
                        node_items = [item for item in node_items if item.token_id not in member_ids]

                # A batch whose FAILED verdict was recorded (atomically, by
                # complete_aggregation_failure) before the crash keeps its
                # members BLOCKED until their disposition's complete_barrier.
                # The verdict is final: complete that disposition from the
                # recorded reason and destination — never re-run the flush
                # (operator ruling 2026-09-23: crash timing must not change the
                # outcome). handle_incomplete_batches never retried it, so no
                # retry batch exists for these members to resolve into.
                if node_items:
                    recorded_failures = self._barrier_restore_reads.list_recorded_aggregation_failures(
                        self._run_id,
                        aggregation_node_id=str(node_id),
                        blocked_token_ids=[item.token_id for item in node_items],
                    )
                    for recorded_failure in recorded_failures:
                        if self._prepare_recorded_aggregation_failure is None or self._complete_recorded_aggregation_failure is None:
                            raise OrchestrationInvariantError(
                                "Recorded aggregation failure recovery requires prepare and completion callbacks"
                            )
                        member_ids = frozenset(recorded_failure.member_token_ids)
                        failure_items = tuple(item for item in node_items if item.token_id in member_ids)
                        recorded_failure_plans.append(self._prepare_recorded_aggregation_failure(recorded_failure, failure_items))
                        node_items = [item for item in node_items if item.token_id not in member_ids]

                # Scoped to (FAILURE, UNROUTED): this has no output receipt;
                # the already-terminal failed inputs are simply released.
                if node_items:
                    failed_terminal_ids = self._barrier_restore_reads.find_failed_unrouted_terminal_token_ids(
                        self._run_id, [item.token_id for item in node_items]
                    )
                    if failed_terminal_ids:
                        reconciled = [item for item in node_items if item.token_id in failed_terminal_ids]
                        released = self._scheduler.mark_blocked_barrier_terminal(
                            barrier_key=str(node_id),
                            token_ids=tuple(item.token_id for item in reconciled),
                            coordination_token=self._coordination_token,
                            release_context={
                                "reason": "failed_flush_crash_reconcile",
                                "released_by": self._scheduler_lease_owner,
                                "restore_reconcile": True,
                            },
                        )
                        if released != len(reconciled):
                            raise AuditIntegrityError(
                                f"Restore §E.3a aggregation reconcile: FAILED-flush release at aggregation node "
                                f"{node_id!r} (run {self._run_id!r}, resume checkpoint {restore.resume_checkpoint_id!r}) "
                                f"terminalized {released} rows; expected exactly {len(reconciled)} orphaned "
                                "terminally-failed BLOCKED row(s)."
                            )
                        logger.info(
                            "barrier journal restore: §E.3a aggregation reconcile released %d orphaned BLOCKED row(s) "
                            "with terminal FAILURE/UNROUTED outcomes at node %s (run %s)",
                            len(reconciled),
                            node_id,
                            self._run_id,
                        )
                        node_items = [item for item in node_items if item.token_id not in failed_terminal_ids]
                if node_items:
                    batch_id = self._derive_restored_batch_id(node_id, node_items, restore)
                    agg_plans.append(
                        _AggregationRestorePlan(
                            node_id=node_id,
                            items=node_items,
                            member_order=(members_by_batch[batch_id] if batch_id in members_by_batch else []),
                            batch_id=batch_id,
                            accepted_count_total=accepted_count_total,
                            completed_flush_count=completed_flush_count,
                            scalars=node_scalars,
                        )
                    )
                elif completed_flush_count > 0 or accepted_count_total > 0 or str(node_id) in scalars.aggregation:
                    # Counter-only node: nothing buffered, but the audit trail
                    # shows prior activity — completed flushes, accepted rows
                    # (a node whose flushes all FAILED has accepted > 0 with
                    # zero COMPLETED batches and an empty buffer), or a stale
                    # scalars entry. Restore the derived counters so post-flush
                    # pagination metadata survives the resume.
                    agg_plans.append(
                        _AggregationRestorePlan(
                            node_id=node_id,
                            items=[],
                            member_order=[],
                            batch_id=None,
                            accepted_count_total=accepted_count_total,
                            completed_flush_count=completed_flush_count,
                            scalars=node_scalars,
                        )
                    )

        # Coalesce hold state ids: the OPEN node_state written at accept()
        # time at the coalesce node (the executor calls it the PENDING hold).
        coalesce_state_ids: Mapping[str, str] = {}
        if coalesce_items:
            coalesce_state_ids = self._barrier_restore_reads.get_open_node_state_ids(
                self._run_id,
                node_ids=[str(node_id) for node_id in self._coalesce_node_ids.values()],
                token_ids=[item.token_id for item in coalesce_items],
            )

        row_union_state_ids: Mapping[str, str] = {}
        row_union_holdless_items: list[TokenWorkItem] = []
        row_union_released_groups: list[list[TokenWorkItem]] = []
        if row_union_items:
            # F-1 (elspeth-14660ce1c0): the holdless-reconcile below groups by
            # fork_group_id, not row_id — two sibling fork groups can share a
            # row_id at one row_union node (spec §5, arch-M1, ruled authorable
            # ahead of this fix), and a row-keyed grouping would let a
            # released sibling group misclassify a still-pending sibling's
            # holdless item. TokenWorkItem carries lineage_path directly (no
            # derived accessor the way TokenInfo does), so this dict is
            # computed once and every "group identity" comparison below reads
            # from it — never `item.row_id` (that stays reserved for
            # `scope_row_id`, a genuinely different, row-scoped concept).
            fork_group_id_by_token_id: dict[str, str] = {}
            for item in row_union_items:
                group_id = path_fork_group_id(item.lineage_path)
                if group_id is None:
                    raise AuditIntegrityError(
                        f"Restore reconcile: row_union journal item for token {item.token_id!r} at "
                        f"{item.barrier_key!r} (run {self._run_id!r}) has no innermost FORK frame — "
                        "only forked branch tokens block at a row_union barrier; journal corruption."
                    )
                fork_group_id_by_token_id[item.token_id] = group_id

            row_union_state_ids = self._barrier_restore_reads.get_open_node_state_ids(
                self._run_id,
                node_ids=[str(node_id) for node_id in self._row_union_node_ids.values()],
                token_ids=[item.token_id for item in row_union_items],
            )
            holdless = [item for item in row_union_items if item.token_id not in row_union_state_ids]
            if holdless:
                node_id_to_row_union_name = {str(node_id): str(name) for name, node_id in self._row_union_node_ids.items()}
                # Released-only read: a group failed closed by _fail_pending
                # (timeout / EOF-incomplete / branch loss) has FAILED node
                # states with completed_at set, but it never released —
                # reconcile_released_group would refuse it and wedge the
                # resume. Failed-closure holdless rows fall through to the
                # intake-pending reset below and fail closed as late arrivals
                # on re-accept.
                released_pairs = self._barrier_restore_reads.get_released_group_ids_for_nodes(
                    self._run_id,
                    frozenset(node_id_to_row_union_name),
                )
                released_group_keys = {
                    (node_id_to_row_union_name[node_id], group_id)
                    for node_id, group_id in released_pairs
                    if node_id in node_id_to_row_union_name
                }
                released_candidates = [
                    item for item in holdless if (str(item.barrier_key), fork_group_id_by_token_id[item.token_id]) in released_group_keys
                ]
                # Token-scoped membership (§E.3a residuals): release evidence
                # proves the KEY released, not that THIS token was in the
                # released group. A surplus branch token that failed late
                # AFTER the release shares the row id, but its own closure at
                # the union node is FAILED — grouping it here would hand
                # reconcile_released_group an incomplete branch set and wedge
                # the resume. Only tokens the release itself completed
                # (status-COMPLETED state at the union node) reconstruct the
                # group; everything else under a released key is a stranded
                # late-arrival residual. Scoped per candidate's OWN barrier
                # node: released tokens keep their token ids downstream, so a
                # residual at a later union in a chained-union pipeline still
                # holds a COMPLETED state at the earlier union and must not
                # borrow membership from it.
                member_token_ids: set[str] = set()
                candidates_by_node: dict[str, list[TokenWorkItem]] = {}
                for item in released_candidates:
                    node_id_str = str(self._row_union_node_ids[RowUnionName(str(item.barrier_key))])
                    candidates_by_node.setdefault(node_id_str, []).append(item)
                for node_id_str in sorted(candidates_by_node):
                    member_token_ids.update(
                        self._barrier_restore_reads.find_released_node_state_token_ids(
                            self._run_id,
                            node_ids=[node_id_str],
                            token_ids=[item.token_id for item in candidates_by_node[node_id_str]],
                        )
                    )
                residuals = [item for item in released_candidates if item.token_id not in member_token_ids]
                residual_token_ids = {item.token_id for item in residuals}
                residual_terminal_ids: frozenset[str] = frozenset()
                if residuals:
                    residual_terminal_ids = self._barrier_restore_reads.find_failed_unrouted_terminal_token_ids(
                        self._run_id, [item.token_id for item in residuals]
                    )
                for item in residuals:
                    if item.token_id not in residual_terminal_ids:
                        continue
                    # The residual's audit trail is already terminal
                    # (_fail_late_arrival committed the FAILED state and the
                    # FAILURE/UNROUTED outcome); only its BLOCKED journal row
                    # survived the crash. Journal-release it under this
                    # leader's coordination token, mirroring the live arm.
                    released = self._scheduler.mark_blocked_barrier_terminal(
                        barrier_key=str(item.barrier_key),
                        token_ids=(item.token_id,),
                        coordination_token=self._coordination_token,
                        release_context={
                            "late_arrival": True,
                            "reason": "late_arrival_after_release",
                            "released_by": self._scheduler_lease_owner,
                            "scope_row_id": item.row_id,
                            "restore_reconcile": True,
                        },
                    )
                    if released != 1:
                        raise AuditIntegrityError(
                            f"Restore §E.3a row_union reconcile: late-arrival release for token {item.token_id!r} "
                            f"at row_union {item.barrier_key!r} (run {self._run_id!r}) terminalized "
                            f"{released} rows; expected exactly one."
                        )
                    logger.info(
                        "barrier journal restore: §E.3a reconcile released late-arrival residual token %s at row_union %s/%s (run %s)",
                        item.token_id,
                        item.barrier_key,
                        item.row_id,
                        self._run_id,
                    )
                member_keys = {
                    (str(item.barrier_key), fork_group_id_by_token_id[item.token_id])
                    for item in released_candidates
                    if item.token_id in member_token_ids
                }
                released_members: dict[tuple[str, str], list[TokenWorkItem]] = {key: [] for key in member_keys}
                surviving_row_union_items: list[TokenWorkItem] = []
                for item in row_union_items:
                    member_key = (str(item.barrier_key), fork_group_id_by_token_id[item.token_id])
                    if member_key in released_members:
                        if item.token_id not in residual_token_ids:
                            released_members[member_key].append(item)
                    elif item.token_id in row_union_state_ids:
                        surviving_row_union_items.append(item)
                row_union_released_groups.extend(released_members[key] for key in sorted(released_members))
                row_union_items = surviving_row_union_items
                # A residual without a recorded terminal outcome (crash before
                # record_token_outcome, or adoption committed but accept()
                # never ran) has an incomplete audit trail: reset it to
                # intake-pending with the other holdless non-members so the
                # live late-arrival arm replays state + outcome + release on
                # re-accept.
                row_union_holdless_items = [
                    item
                    for item in holdless
                    if (str(item.barrier_key), fork_group_id_by_token_id[item.token_id]) not in released_group_keys
                    or (item.token_id in residual_token_ids and item.token_id not in residual_terminal_ids)
                ]

            if row_union_holdless_items:
                # ---- ADR-030 §E.3a row_union failed-closure reconcile -------
                # (elspeth-e18928f7cb) A holdless row whose token already
                # carries a terminal (FAILURE, UNROUTED) outcome is the crash
                # suffix of a committed group failure: _fail_pending wrote the
                # FAILED state and the terminal outcome, and the process died
                # before mark_blocked_barrier_terminal released the BLOCKED
                # journal row. Resetting it to intake-pending would re-drive
                # accept() at the closed key, whose late-arrival arm records a
                # SECOND terminal outcome — an ix_token_outcomes_terminal_unique
                # IntegrityError on every subsequent resume attempt. Journal-
                # release these rows here (aggregation §E.3a mirror); only rows
                # with no recorded outcome fall through to the intake reset.
                terminal_ids = self._barrier_restore_reads.find_failed_unrouted_terminal_token_ids(
                    self._run_id, [item.token_id for item in row_union_holdless_items]
                )
                if terminal_ids:
                    for item in [i for i in row_union_holdless_items if i.token_id in terminal_ids]:
                        released = self._scheduler.mark_blocked_barrier_terminal(
                            barrier_key=str(item.barrier_key),
                            token_ids=(item.token_id,),
                            coordination_token=self._coordination_token,
                            release_context={
                                "reason": "row_union_failed_closure_crash_reconcile",
                                "released_by": self._scheduler_lease_owner,
                                "scope_row_id": item.row_id,
                                "restore_reconcile": True,
                            },
                        )
                        if released != 1:
                            raise AuditIntegrityError(
                                f"Restore §E.3a row_union reconcile: failed-closure release for token "
                                f"{item.token_id!r} at row_union {item.barrier_key!r} (run {self._run_id!r}) "
                                f"terminalized {released} rows; expected exactly one."
                            )
                        logger.info(
                            "barrier journal restore: §E.3a reconcile released terminally-failed holdless "
                            "row_union token %s at %s/%s (run %s)",
                            item.token_id,
                            item.barrier_key,
                            item.row_id,
                            self._run_id,
                        )
                    row_union_holdless_items = [i for i in row_union_holdless_items if i.token_id not in terminal_ids]

        # ---- ADR-030 §E.3a/§E.4 crash-window reconcile (findings 1 & 3) -----
        # Adopted coalesce rows with no OPEN state_id are in a crash window:
        # the adoption CAS committed (barrier_adopted_epoch non-NULL) but
        # accept() never wrote the PENDING hold node_state (the leader died
        # between steps 1 and 2 of the coalesce intake adoption).
        #
        # First recover a committed merge receipt or a failed group whose
        # recorded member roster is still BLOCKED. Both precede late-row
        # classification: the group's own members must finish its disposition.
        # The remaining rows have two sub-cases, identified by whether the group's (coalesce_name,
        # fork_group_id) key is Landscape-completed via
        # get_completed_group_ids_for_nodes — re-keyed (elspeth-14660ce1c0,
        # F-1): the a195a3512 checkpoint report flagged this classification
        # as still row_id-keyed and exposed to arch-M1 (two sibling fork
        # groups sharing one row_id, a completed sibling misclassifying a
        # still-pending sibling's holdless item). Authorability of that
        # shared-row_id sibling-group shape was adjudicated (comment on the
        # ticket) as YES — real, builder-validated topology, not a
        # theoretical concern — so the ruling is re-key, not pin-as-safe.
        #
        # a. Key completed (late-arrival crash §E.3a): the group already
        #    resolved; journal-release the row here at restore exactly like the
        #    live §E.3a path (mark_blocked_barrier_terminal with late_arrival
        #    context), using the new leader's coordination token.
        #
        # b. Key NOT completed (normal adoption crash §E.3): accept() never ran
        #    — re-run it after restore_from_journal populates executor state,
        #    writing the missing hold node_state under a fresh attempt offset.
        #    The row was already adopted, so the intake IS-NULL filter won't
        #    pick it up; this post-restore accept is the only recovery path.
        #
        # This replaces the old hard-refusal in restore_from_journal's
        # state_ids check, which fired on both reachable crash states.
        coalesce_holdless_items: list[TokenWorkItem] = []
        if coalesce_items:
            recovered_coalesce_member_ids: set[str] = set()
            # Sibling forks may share a source row. Partition by the same
            # closer and fork identity used by the durable receipt lookup.
            groups_by_node: dict[str, dict[str, list[TokenWorkItem]]] = {str(name): {} for name in self._coalesce_node_ids}
            coalesce_fork_group_id_by_token_id: dict[str, str] = {}
            for item in coalesce_items:
                group_id = path_fork_group_id(item.lineage_path)
                if group_id is None:
                    raise AuditIntegrityError(
                        f"Restore reconcile: coalesce journal item for token {item.token_id!r} at "
                        f"{item.barrier_key!r} (run {self._run_id!r}) has no innermost FORK frame — "
                        "only forked branch tokens block at a coalesce barrier; journal corruption."
                    )
                coalesce_fork_group_id_by_token_id[item.token_id] = group_id
                node_groups = groups_by_node[str(item.barrier_key)]
                if group_id not in node_groups:
                    node_groups[group_id] = []
                node_groups[group_id].append(item)
            for coalesce_name, coalesce_node_id in self._coalesce_node_ids.items():
                node_groups = groups_by_node[str(coalesce_name)]
                for group_id in sorted(node_groups):
                    group_items = node_groups[group_id]
                    coalesce_residual = self._barrier_restore_reads.get_committed_coalesce_residual(
                        self._run_id,
                        coalesce_node_id=str(coalesce_node_id),
                        coalesce_name=str(coalesce_name),
                        group_id=group_id,
                        blocked_token_ids=tuple(item.token_id for item in group_items),
                    )
                    if coalesce_residual is None:
                        if any(item.token_id not in coalesce_state_ids for item in group_items):
                            failure = self._barrier_restore_reads.get_recorded_coalesce_failure(
                                self._run_id, str(coalesce_node_id), group_items
                            )
                            if failure is not None:
                                reason, member_items = failure
                                members = tuple(
                                    token_from_journal_item(
                                        item,
                                        attempt_offset=attempt_offsets[item.token_id],
                                        resume_checkpoint_id=restore.resume_checkpoint_id,
                                    )
                                    for item in member_items
                                )
                                failed_coalesce_plans.append(((str(coalesce_name), group_id), reason, members))
                                recovered_coalesce_member_ids.update(item.token_id for item in member_items)
                        continue
                    if self._complete_committed_coalesce_residual is None:
                        raise OrchestrationInvariantError(
                            "Committed coalesce residual recovery requires the processor continuation callback"
                        )
                    member_ids = frozenset(coalesce_residual.member_token_ids)
                    residual_items = tuple(item for item in group_items if item.token_id in member_ids)
                    if len(residual_items) != len(member_ids):
                        raise AuditIntegrityError(
                            f"Committed coalesce residual {coalesce_residual.effect_id!r} does not match its BLOCKED journal snapshot"
                        )
                    committed_coalesce_plans.append((coalesce_residual, residual_items))
                    recovered_coalesce_member_ids.update(member_ids)
            if recovered_coalesce_member_ids:
                coalesce_items = [item for item in coalesce_items if item.token_id not in recovered_coalesce_member_ids]

            holdless = [item for item in coalesce_items if item.token_id not in coalesce_state_ids]
            if holdless:
                # Resolve the Landscape completed set once for all holdless groups.
                node_id_to_coalesce_name: dict[str, str] = {str(nid): str(name) for name, nid in self._coalesce_node_ids.items()}
                completed_pairs = self._barrier_restore_reads.get_completed_group_ids_for_nodes(
                    self._run_id,
                    frozenset(node_id_to_coalesce_name.keys()),
                )
                completed_keys_set: frozenset[tuple[str, str]] = frozenset(
                    (node_id_to_coalesce_name[node_id_str], group_id)
                    for node_id_str, group_id in completed_pairs
                    if node_id_str in node_id_to_coalesce_name
                )
                # ADR-042 flavor discriminator: the RELEASED subset of the
                # completed set (status-COMPLETED closure at the coalesce
                # node). A key completed but not released FAILED closed, so
                # its straggler carries `scope_group_failed`, never
                # `late_arrival_after_merge` — same released-only read the
                # row_union holdless reconcile above uses.
                released_pairs_for_coalesce = self._barrier_restore_reads.get_released_group_ids_for_nodes(
                    self._run_id,
                    frozenset(node_id_to_coalesce_name.keys()),
                )
                released_keys_set: frozenset[tuple[str, str]] = frozenset(
                    (node_id_to_coalesce_name[node_id_str], group_id)
                    for node_id_str, group_id in released_pairs_for_coalesce
                    if node_id_str in node_id_to_coalesce_name
                )
                for item in holdless:
                    coalesce_name_str = item.coalesce_name or item.barrier_key
                    key = (str(coalesce_name_str), coalesce_fork_group_id_by_token_id[item.token_id])
                    if key in completed_keys_set:
                        # §E.3a at restore: adopted-but-unreleased late row
                        # against a completed key — journal-release it now.
                        reconcile_reason = (
                            GroupSettlementReason.LATE_ARRIVAL_AFTER_MERGE.value
                            if key in released_keys_set
                            else GroupSettlementReason.SCOPE_GROUP_FAILED.value
                        )
                        released = self._scheduler.mark_blocked_barrier_terminal(
                            barrier_key=str(coalesce_name_str),
                            token_ids=(item.token_id,),
                            coordination_token=self._coordination_token,
                            release_context={
                                "late_arrival": True,
                                "reason": reconcile_reason,
                                "released_by": self._scheduler_lease_owner,
                                "scope_row_id": item.row_id,
                                "restore_reconcile": True,
                            },
                        )
                        if released != 1:
                            raise AuditIntegrityError(
                                f"Restore §E.3a reconcile: late-arrival release for token {item.token_id!r} "
                                f"at coalesce {coalesce_name_str!r} (run {self._run_id!r}) terminalized "
                                f"{released} rows; expected exactly one."
                            )
                        logger.info(
                            "barrier journal restore: §E.3a reconcile released adopted-holdless late-arrival "
                            "token %s at coalesce %s/%s (run %s)",
                            item.token_id,
                            coalesce_name_str,
                            item.row_id,
                            self._run_id,
                        )
                    else:
                        # Normal adoption crash: accept() never ran — collect for
                        # post-restore accept (after restore_from_journal populates
                        # completed_keys so the executor can do late-arrival detection).
                        coalesce_holdless_items.append(item)
                # Remove ALL holdless items from the restore list; reconciled ones
                # are journal-released above, deferred ones handled post-restore.
                coalesce_items = [item for item in coalesce_items if item.token_id in coalesce_state_ids]

        # spec §6.2/§E.4: the durable group_losses ledger is the restore
        # source of truth for lost_branches across takeover — read the FULL
        # table regardless of adopted_epoch (stated requirement); the D3
        # checkpoint scalar is retained as a cross-check (the ledger wins
        # on a reason disagreement). Intake owns delivery of an escalation
        # whose adoption has not committed.
        # A coalesce can itself be inside a collector. Read both possible
        # parent kinds with their own lineage checks, never row-union history.
        loss_kinds = {**dict.fromkeys(coalesce_keys, FrameKind.FORK), **dict.fromkeys(collector_names, FrameKind.EXPAND)}
        durable_group_losses = (
            self._scheduler.list_group_losses(
                run_id=self._run_id,
                closer_names=frozenset(loss_kinds),
                verify_lineage=True,
                frame_kind=loss_kinds if collector_names else FrameKind.FORK,
            )
            if self._coalesce_executor is not None
            else []
        )
        effective_coalesce_scalars: dict[tuple[str, str], CoalescePendingScalars] = dict(scalars.coalesce)
        escalated_members: dict[str, tuple[str, LineageFrame]] = {}
        if self._coalesce_executor is not None:
            for loss in durable_group_losses:
                # A staged loss is evidence for the group its token opened
                # even when intake still owes delivery to the parent.
                if loss.reason == GROUP_FAILED_REASON:
                    if loss.token_id in escalated_members:
                        raise AuditIntegrityError(f"Multiple enclosing losses for opener {loss.token_id!r}.")
                    frame = LineageFrame(kind=loss_kinds[loss.closer_name], group_id=loss.group_id, member_key=loss.member_key)
                    escalated_members[loss.token_id] = (loss.closer_name, frame)
                if loss.closer_name in collector_names:
                    continue
                # Seeding an undelivered escalation could close the group in
                # the restore sweep before intake adopts a scheduled sibling.
                if loss.reason in _ENCLOSING_LOSS_REASONS and loss.adopted_epoch is None:
                    continue
                # WS4 Task 9 (C-2): keyed directly on loss.group_id — the
                # durable group_losses ledger already carries the group id
                # (group_losses.py:51), so no row_id translation is needed
                # here any more. This key must agree with what Task 8's
                # get_barrier_scalars() emits (fork_group_id-keyed) and what
                # Task 10's CoalesceJournalRestorer groups journal items by
                # (innermost FORK frame's group_id) — a mismatch on any one
                # of the three silently drops a checkpointed/durable loss.
                key = (loss.closer_name, loss.group_id)
                existing = effective_coalesce_scalars[key] if key in effective_coalesce_scalars else None
                lost_branches = dict(existing.lost_branches) if existing is not None else {}
                checkpoint_reason = lost_branches[loss.member_key] if loss.member_key in lost_branches else None
                if checkpoint_reason is not None and checkpoint_reason != loss.reason:
                    logger.warning(
                        "coalesce restore: checkpoint lost-branch reason %r for %s/%s/%s disagrees with the durable "
                        "loss ledger %r; the ledger wins",
                        checkpoint_reason,
                        loss.closer_name,
                        loss.group_id,
                        loss.member_key,
                        loss.reason,
                    )
                lost_branches[loss.member_key] = loss.reason
                effective_coalesce_scalars[key] = CoalescePendingScalars(lost_branches=lost_branches)

        # A successful collector may have minted every output before the
        # scheduler consumed its inputs. Check the entire verdict and reopen
        # every payload before recording even the first missing terminal.
        committed_collectors: list[tuple[CommittedCollectorResidual, tuple[TokenInfo, ...], CollectorRelease]] = []
        history = None
        if collector_scope_by_work_item:
            history = self._barrier_restore_reads.get_collector_adoption_history(
                run_id=self._run_id,
                node_ids=frozenset(collector_node_by_name.values()),
                collector_names=frozenset(collector_node_by_name),
                token_ids=tuple(item.token_id for item in collector_items),
                group_ids=frozenset(group for _, group in collector_scope_by_work_item.values()),
            )
            if history.released_group_ids:
                if unadopted_collector_groups & history.released_group_ids:
                    raise AuditIntegrityError("A committed collector release has unadopted BLOCKED members")
                if self._prepare_committed_collector_release is None or self._complete_committed_collector_residual is None:
                    raise OrchestrationInvariantError("Committed collector residual recovery requires the processor continuation callback")
                if self._collector_executor is None:
                    raise OrchestrationInvariantError("Committed collector residual recovery requires the collector executor")
                released_collectors: dict[tuple[str, str], list[TokenWorkItem]] = {}
                pending_collectors: list[TokenWorkItem] = []
                for item in collector_items:
                    scope = collector_scope_by_work_item[item.work_item_id]
                    if scope[1] in history.released_group_ids:
                        released_collectors.setdefault(scope, []).append(item)
                    else:
                        pending_collectors.append(item)
                collector_items = pending_collectors
                for (node, closed_group_id), arrivals in released_collectors.items():
                    name = str(arrivals[0].collector_name)
                    self._collector_executor.require_group_owner(name, closed_group_id)
                    receipt = self._barrier_restore_reads.get_committed_collector_residual(
                        run_id=self._run_id, collector_node_id=node, collector_name=name, group_id=closed_group_id, items=arrivals
                    )
                    by_token = {arrival.token_id: arrival for arrival in arrivals}
                    if (
                        (receipt.collector_node_id, receipt.collector_name, receipt.group_id) != (node, name, closed_group_id)
                        or len(by_token) != len(arrivals)
                        or len(receipt.member_token_ids) != len(arrivals)
                        or set(receipt.member_token_ids) != by_token.keys()
                    ):
                        raise AuditIntegrityError(
                            f"Committed collector {name!r} group {closed_group_id!r} disagrees with its BLOCKED membership"
                        )
                    if self._collector_executor.is_nested_closer(NodeID(node)) and len(receipt.children) != 1:
                        raise AuditIntegrityError(f"Nested collector {name!r} group {closed_group_id!r} requires exactly one output")
                    consumed = tuple(
                        token_from_journal_item(
                            by_token[member_id],
                            attempt_offset=attempt_offsets[member_id],
                            resume_checkpoint_id=restore.resume_checkpoint_id,
                        )
                        for member_id in receipt.member_token_ids
                    )
                    committed_collectors.append((receipt, consumed, self._prepare_committed_collector_release(receipt)))

        # ---- Mutate ---------------------------------------------------------
        # Apply committed-result continuations only after every barrier's
        # journal/audit derivation has succeeded. A corrupt later barrier must
        # not allow an earlier valid residual to publish successor work.
        for aggregation_residual, residual_items in committed_aggregation_plans:
            if self._complete_committed_aggregation_residual is None:  # pragma: no cover - checked while planning
                raise OrchestrationInvariantError("Committed aggregation residual recovery requires the processor continuation callback")
            self._complete_committed_aggregation_residual(aggregation_residual, residual_items)
        for prepared_route in committed_aggregation_output_plans:
            if self._complete_committed_aggregation_output is None:  # pragma: no cover - checked while planning
                raise OrchestrationInvariantError("Committed aggregation output recovery requires the completion callback")
            self._complete_committed_aggregation_output(prepared_route)
        for failure_disposition in recorded_failure_plans:
            if self._complete_recorded_aggregation_failure is None:  # pragma: no cover - checked while planning
                raise OrchestrationInvariantError("Recorded aggregation failure recovery requires the completion callback")
            self._complete_recorded_aggregation_failure(failure_disposition)
        for coalesce_residual, residual_items in committed_coalesce_plans:
            if self._complete_committed_coalesce_residual is None:  # pragma: no cover - checked while planning
                raise OrchestrationInvariantError("Committed coalesce residual recovery requires the processor continuation callback")
            self._complete_committed_coalesce_residual(coalesce_residual, residual_items)
        for receipt, consumed, release in committed_collectors:
            if self._complete_committed_collector_residual is None:
                raise OrchestrationInvariantError("Committed collector residual recovery requires the processor continuation callback")
            self._complete_committed_collector_residual(receipt, consumed, release)

        # Coalesce first: ONE call for the whole executor (a second call would
        # discard this one — see CoalesceExecutor.restore_from_journal's caller
        # obligations). Called whenever a coalesce executor exists so completed
        # keys are reconstructed from the Landscape even with nothing pending,
        # and stale lost-branch scalars are dropped-with-log.
        if self._coalesce_executor is not None:
            # ---- §E.3 crash-window recovery: reset holdless non-completed rows ---
            # Adopted BLOCKED coalesce rows with no OPEN state_id whose key is NOT
            # completed are in the crash window between adopt_blocked_barrier_item
            # commit and CoalesceExecutor.accept() — accept() never wrote the hold.
            # Resetting barrier_adopted_epoch to NULL re-classifies them as
            # intake-pending: the first drain iteration's journal-first intake adopts
            # them afresh and runs the full accept + trigger path (merge, failure,
            # late-arrival), which the restore phase cannot safely produce (accept()
            # may fire a merge whose RowResult the __init__ path cannot commit to the
            # journal).  The reset is leader-fenced on this coordinator's seat.
            # It is NOT made safe by any takeover CAS: that CAS guards adoption,
            # a different verb, and our own committed long before this restore.
            # A single takeover that deposed us mid-restore is enough to make
            # this write land under a live successor, so the fence refuses it
            # here (RunLeadershipLostError) with zero mutation of the markers —
            # see reset_adoption_marker_to_pending's docstring.
            if coalesce_holdless_items:
                reset_count = self._scheduler.reset_adoption_marker_to_pending(
                    work_item_ids=[item.work_item_id for item in coalesce_holdless_items],
                    coordination_token=self._coordination_token,
                )
                if reset_count != len(coalesce_holdless_items):
                    logger.warning(
                        "barrier journal restore: §E.3 crash-window reset expected %d rows but "
                        "reset %d (run %s); the intake will re-classify any missed rows",
                        len(coalesce_holdless_items),
                        reset_count,
                        self._run_id,
                    )
                else:
                    logger.info(
                        "barrier journal restore: §E.3 crash-window reset %d holdless-non-completed "
                        "BLOCKED coalesce row(s) to intake-pending (run %s)",
                        reset_count,
                        self._run_id,
                    )
            self._coalesce_executor.restore_from_journal(
                items=coalesce_items,
                scalars=effective_coalesce_scalars,
                escalated_members=escalated_members,
                closer_for_frame=self._closer_for_frame,
                state_ids=coalesce_state_ids,
                attempt_offsets=attempt_offsets,
                resume_checkpoint_id=restore.resume_checkpoint_id,
                now=now,
            )
            for key, reason, members in failed_coalesce_plans:
                self._coalesce_executor.retain_recorded_failure(key, reason, members)

        if self._row_union_executor is not None:
            from elspeth.engine.row_union_executor import RowUnionRestoreEntry

            if row_union_holdless_items:
                reset_count = self._scheduler.reset_adoption_marker_to_pending(
                    work_item_ids=[item.work_item_id for item in row_union_holdless_items],
                    coordination_token=self._coordination_token,
                )
                if reset_count != len(row_union_holdless_items):
                    raise AuditIntegrityError(
                        f"Row_union restore reset {reset_count} adopted holdless rows; expected {len(row_union_holdless_items)}."
                    )

            now_monotonic = self._clock.monotonic()
            for group in row_union_released_groups:
                group_entries: list[RowUnionRestoreEntry] = []
                for item in group:
                    if item.barrier_blocked_at is None:
                        raise AuditIntegrityError(f"BLOCKED row_union journal row for token {item.token_id!r} has NULL barrier_blocked_at.")
                    group_entries.append(
                        RowUnionRestoreEntry(
                            token=token_from_journal_item(
                                item,
                                attempt_offset=attempt_offsets[item.token_id],
                                resume_checkpoint_id=restore.resume_checkpoint_id,
                            ),
                            row_union_name=str(item.barrier_key),
                            state_id=row_union_state_ids.get(item.token_id),
                            arrival_time=now_monotonic - max(0.0, (now - item.barrier_blocked_at).total_seconds()),
                        )
                    )
                release_outcome = self._row_union_executor.reconcile_released_group(
                    entries=tuple(group_entries), coordination_token=self._require_coordination_token()
                )
                self._commit_restored_row_union_outcome(release_outcome)

            restore_entries: list[RowUnionRestoreEntry] = []
            for item in row_union_items:
                if item.barrier_blocked_at is None:
                    raise AuditIntegrityError(f"BLOCKED row_union journal row for token {item.token_id!r} has NULL barrier_blocked_at.")
                restore_entries.append(
                    RowUnionRestoreEntry(
                        token=token_from_journal_item(
                            item,
                            attempt_offset=attempt_offsets[item.token_id],
                            resume_checkpoint_id=restore.resume_checkpoint_id,
                        ),
                        row_union_name=str(item.barrier_key),
                        state_id=row_union_state_ids[item.token_id],
                        arrival_time=now_monotonic - max(0.0, (now - item.barrier_blocked_at).total_seconds()),
                    )
                )
            outcomes = self._row_union_executor.restore_from_journal(
                entries=restore_entries, coordination_token=self._require_coordination_token()
            )
            for outcome in outcomes:
                self._commit_restored_row_union_outcome(outcome)

        if collector_items and self._collector_executor is not None:
            # Adoption and accept are separate commits. A row without any
            # collector accept or closure evidence can be re-adopted by the
            # next journal-first intake; a holdless row with history, or in a
            # group with an adopted loss and no OPEN hold, remains on the
            # executor's strict restore path.
            # The executor rebuilds each group's losses from the FULL ledger
            # itself (WS4 fix-round #2) and parks any roster that is already
            # complete; BarrierIntakeCoordinator._flush_restored_collector_groups
            # closes those on the first intake pass after this restore
            # (META-31). Published residuals have already left this input.
            if history is None:
                raise OrchestrationInvariantError("Collector restore requires the adoption history of its BLOCKED inputs")
            collector_state_ids = self._barrier_restore_reads.get_open_node_state_ids(
                self._run_id,
                node_ids=[str(node_id) for node_id in self._collector_node_ids.values()],
                token_ids=[item.token_id for item in collector_items],
            )
            # The groups the executor restores below: those with an OPEN hold
            # in this restore's input. Only their losses are rebuilt from the
            # full ledger; intake opens any other group without reading it.
            open_hold_scopes = {
                collector_scope_by_work_item[item.work_item_id] for item in collector_items if item.token_id in collector_state_ids
            }
            pre_hold_items: list[TokenWorkItem] = []
            for item in collector_items:
                # Group evidence counts only at the row's OWN collector node:
                # an enclosing group's frame rides on every nested member, so
                # an inner collector's completion is not this group settling.
                scope = collector_scope_by_work_item[item.work_item_id]
                # A loss a leader already adopted is never replayed again, so
                # a group with one and no OPEN hold would be reopened at intake
                # without it and could never settle: such a row stays on the
                # strict restore path, which refuses it.
                adopted_loss_scope = (str(item.collector_name), scope[1])
                if (
                    item.token_id not in collector_state_ids
                    and item.token_id not in history.state_token_ids
                    and item.token_id not in history.terminal_token_ids
                    and scope not in history.settled_groups
                    and scope not in history.failed_groups
                    and (scope in open_hold_scopes or adopted_loss_scope not in history.adopted_loss_groups)
                ):
                    pre_hold_items.append(item)
            if pre_hold_items:
                # The exact count is checked inside the reset's own fenced
                # transaction, so a mismatch rolls back and resets nothing.
                self._scheduler.reset_adoption_marker_to_pending(
                    work_item_ids=[item.work_item_id for item in pre_hold_items],
                    coordination_token=self._require_coordination_token(),
                    expected_count=len(pre_hold_items),
                )
                pre_hold_ids = {item.work_item_id for item in pre_hold_items}
                collector_items = [item for item in collector_items if item.work_item_id not in pre_hold_ids]
            self._collector_executor.restore_from_journal(
                items=collector_items,
                state_ids=collector_state_ids,
                attempt_offsets=attempt_offsets,
                resume_checkpoint_id=restore.resume_checkpoint_id,
            )
        elif self._collector_executor is not None:
            # No journal row names a collector group, but the loss ledger can:
            # the executor rebuilds a group it alone knows.
            self._collector_executor.restore_from_journal(
                items=(),
                state_ids={},
                attempt_offsets=attempt_offsets,
                resume_checkpoint_id=restore.resume_checkpoint_id,
            )

        for plan in agg_plans:
            self._aggregation_executor.restore_from_journal(
                node_id=plan.node_id,
                items=plan.items,
                member_order=plan.member_order,
                batch_id=plan.batch_id,
                accepted_count_total=plan.accepted_count_total,
                completed_flush_count=plan.completed_flush_count,
                scalars=plan.scalars,
                attempt_offsets=attempt_offsets,
                resume_checkpoint_id=restore.resume_checkpoint_id,
                now=now,
            )

    def _commit_restored_row_union_outcome(self, outcome: RowUnionOutcome) -> None:
        """Commit a release or durable-loss failure reconstructed at resume."""
        if self._complete_row_union_fire is None or outcome.row_union_name is None or not outcome.consumed_tokens:
            raise OrchestrationInvariantError(
                "Row_union restore produced an outcome without a configured completion seam or consumed tokens."
            )
        row_union_name = RowUnionName(outcome.row_union_name)
        consumed_tokens = tuple(outcome.consumed_tokens)
        if outcome.failure_reason:
            if outcome.released_tokens or not outcome.outcomes_recorded:
                raise OrchestrationInvariantError("Row_union restore produced an invalid failure outcome.")
            self._complete_row_union_fire(
                row_union_name=row_union_name,
                consumed_tokens=consumed_tokens,
                scope_row_id=consumed_tokens[0].row_id,
            )
            if self._emit_token_completed is not None:
                for token in consumed_tokens:
                    self._emit_token_completed(
                        token,
                        outcome=TerminalOutcome.FAILURE,
                        path=TerminalPath.UNROUTED,
                    )
            return

        if self._released_row_union_items is None or not outcome.released_tokens:
            raise OrchestrationInvariantError("Row_union restore produced an invalid release outcome.")
        released_items = self._released_row_union_items(
            row_union_name=row_union_name,
            released_tokens=outcome.released_tokens,
        )
        self._complete_row_union_fire(
            row_union_name=row_union_name,
            consumed_tokens=consumed_tokens,
            scope_row_id=outcome.released_tokens[0].row_id,
            released_items=released_items,
        )

    def _derive_restored_batch_id(
        self,
        node_id: NodeID,
        node_items: Sequence[TokenWorkItem],
        restore: BarrierJournalRestoreContext,
    ) -> str:
        """Resolve the in-progress batch id for one aggregation node's BLOCKED rows.

        Source of truth: each buffered token's BUFFERED token_outcome carries
        the batch_id it was accepted into (written by the fenced adoption
        verb since ADR-030 §E.2), resolved through the
        ``handle_incomplete_batches`` old->retry edges to the END of the retry
        chain (``resolve_retry_chain``): the audit outcomes keep the original
        acceptance batch id however many resumes have retried it since.

        Raises:
            AuditIntegrityError: If any token lacks a BUFFERED outcome with a
                batch_id, the group's tokens disagree on the resolved
                batch_id, the retry chain is cyclic, the batch row is
                missing, the batch belongs to a different aggregation node,
                or the resolved batch is already terminal.
        """
        batch_id: str | None = None
        first_token_id: str | None = None
        first_outcome_batch_id: str | None = None
        for item in node_items:
            live_buffered = self._barrier_restore_reads.list_live_buffered_outcomes(
                TokenRef(token_id=item.token_id, run_id=self._run_id), aggregation_node_id=str(node_id)
            )
            if len(live_buffered) > 1:
                # ADR-030 §C.4 row 6a / §E.4: token_outcomes has no non-terminal
                # uniqueness; >1 live BUFFERED rows means a deposed leader's
                # unfenced intake wrote a second acceptance. Refuse loudly —
                # never the historical silent latest-wins.
                duplicates = "; ".join(
                    f"outcome_id={o.outcome_id!r} batch_id={o.batch_id!r} "
                    f"recorded_at={o.recorded_at.isoformat()} context={o.context_json!r}"
                    for o in live_buffered
                )
                raise AuditIntegrityError(
                    f"BLOCKED journal row for token {item.token_id!r} at aggregation node {node_id!r} "
                    f"(run {self._run_id!r}, resume checkpoint {restore.resume_checkpoint_id!r}) has "
                    f"{len(live_buffered)} live BUFFERED token_outcomes — duplicate acceptances; a deposed "
                    "leader's unfenced intake wrote a second acceptance; refusing silent latest-wins. "
                    f"{duplicates}"
                )
            outcome = live_buffered[0] if live_buffered else None
            if outcome is None or outcome.batch_id is None:
                raise AuditIntegrityError(
                    f"BLOCKED journal row for token {item.token_id!r} at aggregation node {node_id!r} "
                    f"(run {self._run_id!r}, resume checkpoint {restore.resume_checkpoint_id!r}) has no "
                    f"matching BUFFERED token_outcome with a batch_id (got {outcome!r}) — the journal "
                    "and the audit trail disagree about this token being buffered."
                )
            resolved = resolve_retry_chain(restore.batch_id_remap, outcome.batch_id)[-1]
            if batch_id is None:
                batch_id = resolved
                first_token_id = item.token_id
                first_outcome_batch_id = outcome.batch_id
            elif resolved != batch_id:
                raise AuditIntegrityError(
                    f"BLOCKED journal rows at aggregation node {node_id!r} (run {self._run_id!r}, resume "
                    f"checkpoint {restore.resume_checkpoint_id!r}) split across batches: token "
                    f"{first_token_id!r} resolves batch_id={batch_id!r} but token {item.token_id!r} "
                    f"resolves batch_id={resolved!r}. One node has exactly one in-progress batch."
                )
        if batch_id is None or first_outcome_batch_id is None:  # pragma: no cover - callers pass non-empty node_items
            raise AuditIntegrityError(f"_derive_restored_batch_id called with no journal rows for node {node_id!r}.")
        batch = self._execution.get_batch(batch_id)
        if batch is None:
            raise AuditIntegrityError(
                f"Restored batch_id {batch_id!r} for aggregation node {node_id!r} (run {self._run_id!r}) "
                "has no batches row — audit data corruption."
            )
        if str(batch.aggregation_node_id) != str(node_id):
            raise AuditIntegrityError(
                f"Restored batch_id {batch_id!r} belongs to aggregation node "
                f"{batch.aggregation_node_id!r}, but the journal BLOCKED rows carry barrier_key "
                f"{str(node_id)!r} (run {self._run_id!r}) — journal/audit disagreement."
            )
        if batch.status in (BatchStatus.COMPLETED, BatchStatus.FAILED):
            # The BLOCKED rows are still held, so their batch must still be
            # able to flush. A terminal tip means the retry chain ends at an
            # attempt that already finished: flushing it would only die later
            # on the immutable-terminal-batch transition, after the restore
            # had adopted every member into it. The two legitimate terminal
            # tips never reach here: a COMPLETED receipt and a recorded FAILED
            # verdict are dispositioned (and their members removed) by the
            # restore arms before this derivation, and every FAILED batch
            # WITHOUT a verdict was retried by handle_incomplete_batches.
            chain = " -> ".join(resolve_retry_chain(restore.batch_id_remap, first_outcome_batch_id))
            raise AuditIntegrityError(
                f"Restored batch for aggregation node {node_id!r} (run {self._run_id!r}, resume checkpoint "
                f"{restore.resume_checkpoint_id!r}) resolves through the retry chain {chain} to batch "
                f"{batch_id!r} with terminal status {batch.status.value!r}; the BLOCKED rows need a live "
                "(draft) batch to flush into."
            )
        return batch_id
