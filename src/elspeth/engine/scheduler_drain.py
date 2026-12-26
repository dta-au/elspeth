"""Durable scheduler claim/drain subsystem extracted from RowProcessor.

The SchedulerDrainCoordinator owns the claim -> process -> disposition loop
over the durable token scheduler (elspeth-c49f33d6e4, component 3): lease
claims and their heartbeat, the per-iteration journal-first barrier intake
ordering, the four disposition arms (BLOCKED / PENDING_SINK / FAILED /
TERMINAL) with their membership-fence identities, pending-sink crash
recovery, scheduler maintenance cadence, and READY work-item persistence.

Boundary rules (mirrors engine/barrier_coordination.py):

- The coordinator holds the drain-only mutable state
  (``_active_claim_work_item_id`` / ``_last_heartbeat_at`` /
  ``_scheduler_drains_since_maintenance``) and SHARES two mutable objects by
  reference with the processor and the barrier subsystem:
  ``live_barrier_holds`` (also injected into BarrierIntakeCoordinator) and
  ``pending_group_losses`` (appended by the processor's loss-staging path,
  consumed by both this drain's dispositions and the flush path). Copying
  either would silently break §E.2 intake parity / §E.5 loss-riding
  transactions.
- Token processing itself stays behind the ``SchedulerDrainHost`` port and is
  resolved at CALL time (``self._processor._process_single_token``), not
  bound at construction: the traversal engine is component (4) of the same
  split and the existing test net patches ``_process_single_token`` on the
  processor instance.
- RowProcessor keeps thin delegates for the load-bearing private names
  (``_drain_scheduler_claims`` is called by the ADR-030 invariant-guard
  tests). orchestrator/follower.py enters through the PUBLIC follower
  surface (``RowProcessor.drain_follower_ready_work``), which fences on the
  explicit :class:`ProcessorMode` stored at construction.
"""

from __future__ import annotations

import enum
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.exc import InterfaceError, OperationalError

from elspeth.contracts import RowResult, TokenInfo
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import (
    AuditIntegrityError,
    OrchestrationInvariantError,
    RunLeadershipLostError,
    RunMembershipLostError,
    RunWorkerEvictedError,
    SchedulerLeaseLostError,
)
from elspeth.contracts.pending_decision import PendingDecisionKind
from elspeth.contracts.plugin_context import plugin_context_scope
from elspeth.contracts.results import FailureInfo
from elspeth.contracts.scheduler import (
    BARRIER_EMISSION_ATTEMPT,
    FollowerResultFact,
    GroupLossSpec,
    RemainingWork,
    TokenWorkItem,
    TokenWorkStatus,
)
from elspeth.core.landscape.data_flow.serialization import restore_recorded_reason
from elspeth.core.landscape.held_locks import LockStillHeld, LockWaitStopped
from elspeth.core.landscape.lease_deadlines import LeaseDeadlineExpiredError
from elspeth.core.landscape.scheduler.work_items import work_item_id
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine._tier_1_chain import raise_keeping_own_links, tier_1_error_in_chain
from elspeth.engine.admission import AdmissionPermit, StartedWorkHandedBack, WorkPrevented, admit_work, shutdown_requested

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime
    from typing import TypeIs

    from elspeth.contracts.coordination import WorkerMembershipToken
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.contracts.types import CoalesceName, CollectorName, NodeID, RowUnionName
    from elspeth.core.landscape.execution_repository import ExecutionRepository
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.core.landscape.scheduler import BarrierRestoreReadModel
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.engine.answered_beats import AnsweredBeats
    from elspeth.engine.barrier_coordination import _LiveBarrierHold
    from elspeth.engine.clock import Clock
    from elspeth.engine.scheduler_work_codec import SchedulerWorkCodec
    from elspeth.engine.spans import SpanFactory
    from elspeth.engine.work_items import WorkItem

# How many iterations a drain runs before it must show progress in the journal,
# and between later checks. It limits no run: work of any size that moves
# forward passes every check. Only a loop that does not is ended.
MAX_WORK_QUEUE_ITERATIONS = 100_000
SCHEDULER_MAINTENANCE_INTERVAL = 64
# While a recovery claims waiting sink rows: far below the lease of a claim, so a dead worker's row waits little longer than its lease.
PENDING_SINK_SWEEP_SECONDS = 5.0
logger = logging.getLogger(__name__)


def _raise_tier_1_error_in_chain(coordination_signal: BaseException) -> None:
    """Raise a Tier-1 error carried in a coordination signal's chain as itself.

    A claim deadline refusal or loss of lease, membership or leadership
    during processing can carry the original error in its cause or context chain.
    A Tier-1 error found there leaves with its own links, the signal noted on
    it. With none in the chain this returns and the caller handles the signal.
    """
    tier_1_error = tier_1_error_in_chain(coordination_signal)
    if tier_1_error is None:
        return
    tier_1_error.add_note(
        f"claim coordination raised while this error was propagating: {type(coordination_signal).__name__}: {coordination_signal}"
    )
    raise_keeping_own_links(tier_1_error)


class _DrainProgressGuard:
    """Ends a drain that keeps iterating while the work left in the journal does not go down.

    The journal is read halfway to the limit, at the limit, and then once per
    limit, so a drain that ends before half the limit never reads it.
    """

    def __init__(self, scheduler: TokenSchedulerRepository, *, run_id: str, caller_owner: str, message: str) -> None:
        self._scheduler = scheduler
        self._run_id = run_id
        self._caller_owner = caller_owner
        self._message = message
        self._limit = MAX_WORK_QUEUE_ITERATIONS
        self._iterations = 0
        self._next_check = self._limit // 2 + 1
        self._last: RemainingWork | None = None

    def next_iteration(self) -> int:
        """Count one iteration and return its number; raise if the drain has stopped advancing."""
        self._iterations += 1
        if self._iterations < self._next_check:
            return self._iterations
        remaining = self._scheduler.reads.remaining_work(run_id=self._run_id, caller_owner=self._caller_owner)
        if self._last is None:
            self._next_check = self._limit + 1
        elif remaining.advanced_since(self._last):
            self._next_check += self._limit
        else:
            raise RuntimeError(self._message.format(limit=self._limit))
        self._last = remaining
        return self._iterations


class RowResultError(Exception):
    """Handled row result whose authoritative disposition is a failure."""


class UnstartedWorkInterrupted(Exception):
    """Cooperative shutdown before this claim entered an executable operation."""


class ClaimProgress(enum.Enum):
    """How far one traversal has run when a transform is about to be attempted.

    One value decides both outcomes of a user's stop for that transform: an
    ``UNSTARTED`` claim is handed back undecided, and a ``STARTED`` traversal
    fails the row as cancelled after partial work, because resume would
    repeat the gate or transform that already ran. A host's stop hands the
    claim back in either state (``StartedWorkHandedBack``): the run goes on
    afterwards, and the repeat is the price of not losing the row.
    """

    UNCLAIMED = "unclaimed"  # no scheduler claim, nothing run yet
    UNSTARTED = "unstarted"  # scheduler claim, nothing run yet
    STARTED = "started"  # a gate or transform has already run


class ProcessorMode(enum.Enum):
    """Explicit processor role for the mode-gated drain policy (elspeth-577179bba1).

    Replaces the old triple-None inference (``coordination_token is None and
    run_coordination is None and scheduler_lease_owner_registered``) that
    reverse-derived "is this a follower" from constructor sentinels — an
    invisible-default hazard: any future change to the None-sentinel meaning
    would have silently flipped a follower into leader maintenance.

    LEADER (the default) is the production maintenance role. Lease recovery
    always requires ``coordination_token`` and uses the strict fenced API;
    ``run_coordination`` presence only controls whether the §C.2 dead-member
    eviction sweep precedes recovery. All writes require registered authority.

    FOLLOWER is drain-only (ADR-030 §C.3): ``claim_ready`` only, never
    pending-sink recovery, never the §C.2 housekeeping sweep, never
    ``recover_expired_leases`` — lease recovery and eviction are the
    leader's responsibility. RowProcessor validates the FOLLOWER wiring
    invariants fail-closed at construction.
    """

    LEADER = "leader"
    FOLLOWER = "follower"


def _is_result_tuple(result: RowResult | tuple[RowResult, ...]) -> TypeIs[tuple[RowResult, ...]]:
    """Narrow a scheduler result to its fan-out tuple form.

    A ``TypeIs`` guard (PEP 742) so mypy narrows BOTH branches: callers that
    fall through get ``RowResult``, not the unnarrowed union. Strict
    ``type() is`` on purpose — a tuple subclass here would be a framework bug.
    """
    return type(result) is tuple


def is_buffered_scheduler_result(result: RowResult | tuple[RowResult, ...] | None) -> bool:
    """Return whether a scheduler result is an active aggregation buffer."""
    if result is None:
        return False
    if _is_result_tuple(result):
        return bool(result) and all(item.outcome is None and item.path is TerminalPath.BUFFERED for item in result)
    return result.outcome is None and result.path is TerminalPath.BUFFERED


def scheduler_result_failed_claimed_token(result: RowResult | tuple[RowResult, ...] | None, claimed_token_id: str) -> bool:
    """Return whether the claimed scheduler token itself reached FAILURE."""
    if result is None:
        return False
    result_items = result if _is_result_tuple(result) else (result,)
    return any(item.token.token_id == claimed_token_id and item.outcome is TerminalOutcome.FAILURE for item in result_items)


def is_scheduler_sink_bound_result(result: RowResult) -> bool:
    """Return whether a result carries a sink-bound terminal for handoff."""
    return result.sink_name is not None and result.path in {
        TerminalPath.DEFAULT_FLOW,
        TerminalPath.GATE_ROUTED,
        TerminalPath.ON_ERROR_ROUTED,
        TerminalPath.COALESCED,
    }


def follower_result_fact(result: RowResult | tuple[RowResult, ...] | None, claimed: TokenWorkItem) -> FollowerResultFact | None:
    """Account only the claimed token. A sink handoff is counted later by the leader.

    A fork or expansion returns its parent result. Each emitted child gets
    its own future claim and must not be counted with that parent.
    """
    if result is None or (_is_result_tuple(result) and len(result) != 1):
        raise OrchestrationInvariantError(f"Expected one follower result for work_item_id={claimed.work_item_id!r}")
    item = result[0] if _is_result_tuple(result) else result
    if item.token.token_id != claimed.token_id or item.token.row_id != claimed.row_id:
        raise OrchestrationInvariantError(f"Follower result does not match work_item_id={claimed.work_item_id!r}")
    if is_scheduler_sink_bound_result(item):
        return None
    if item.outcome is None or item.counts_failed_barrier or item.sink_name is not None or item.scheduler_pending_sink:
        raise OrchestrationInvariantError(f"Unexpected follower disposition for work_item_id={claimed.work_item_id!r}")
    try:
        return FollowerResultFact(item.outcome, item.path)
    except (TypeError, ValueError) as exc:
        raise OrchestrationInvariantError(f"Unsupported follower result for work_item_id={claimed.work_item_id!r}") from exc


def scheduler_sink_bound_result_for_claimed_token(
    result: RowResult | tuple[RowResult, ...] | None,
    claimed_token_id: str,
) -> RowResult | None:
    """Return the claimed token's sink-bound result, if any."""
    if result is None:
        return None
    result_items = result if _is_result_tuple(result) else (result,)
    for item in result_items:
        if item.token.token_id != claimed_token_id:
            continue
        if is_scheduler_sink_bound_result(item):
            return item
    return None


def with_scheduler_pending_sink_handoffs(
    result: RowResult | tuple[RowResult, ...] | None,
    token_ids: frozenset[str],
) -> RowResult | tuple[RowResult, ...]:
    """Mark every requested token result as scheduler pending-sink backed."""
    if result is None:
        raise OrchestrationInvariantError(
            f"Cannot mark scheduler pending-sink handoffs for token_ids={sorted(token_ids)!r}: result is None."
        )
    if not token_ids:
        return result
    if _is_result_tuple(result):
        tagged: list[RowResult] = []
        matched_token_ids: set[str] = set()
        for item in result:
            if item.token.token_id in token_ids:
                tagged.append(replace(item, scheduler_pending_sink=True))
                matched_token_ids.add(item.token.token_id)
            else:
                tagged.append(item)
        missing_token_ids = token_ids - matched_token_ids
        if missing_token_ids:
            raise OrchestrationInvariantError(
                f"Cannot mark scheduler pending-sink handoffs: token_ids={sorted(missing_token_ids)!r} were not present in tuple result."
            )
        return tuple(tagged)
    if result.token.token_id not in token_ids:
        raise OrchestrationInvariantError(
            "Cannot mark scheduler pending-sink handoff: "
            f"token_ids={sorted(token_ids)!r} do not include result token {result.token.token_id!r}."
        )
    return replace(result, scheduler_pending_sink=True)


def with_scheduler_pending_sink_handoff(
    result: RowResult | tuple[RowResult, ...] | None,
    claimed_token_id: str,
) -> RowResult | tuple[RowResult, ...]:
    """Mark only the claimed token result as scheduler pending-sink backed."""
    return with_scheduler_pending_sink_handoffs(result, frozenset((claimed_token_id,)))


def require_scheduler_sink_name(result: RowResult) -> str:
    """Return the sink name a sink-bound result must carry."""
    if result.sink_name is None:
        raise OrchestrationInvariantError(f"Scheduler sink-bound result missing sink_name for token {result.token.token_id!r}")
    return result.sink_name


def require_scheduler_outcome(result: RowResult) -> TerminalOutcome:
    """Return the terminal outcome a sink-bound result must carry."""
    if result.outcome is None:
        raise OrchestrationInvariantError(f"Scheduler sink-bound result missing terminal outcome for token {result.token.token_id!r}")
    return result.outcome


def scheduler_error_hash(result: RowResult) -> str | None:
    """Return the audited error hash for an ON_ERROR_ROUTED handoff."""
    if result.path is not TerminalPath.ON_ERROR_ROUTED:
        return None
    if result.error is None:
        raise OrchestrationInvariantError(f"Scheduler ON_ERROR_ROUTED result missing error for token {result.token.token_id!r}")
    return compute_error_hash(result.error.message, exception_type=result.error.exception_type)


def scheduler_error_message(result: RowResult) -> str | None:
    """Return the audited error message for an ON_ERROR_ROUTED handoff."""
    if result.path is not TerminalPath.ON_ERROR_ROUTED:
        return None
    if result.error is None:
        raise OrchestrationInvariantError(f"Scheduler ON_ERROR_ROUTED result missing error for token {result.token.token_id!r}")
    return result.error.message


class SchedulerDrainHost(Protocol):
    """The RowProcessor surface the drain drives, resolved at call time.

    Attribute lookup happens per call (``self._processor.<seam>``) so tests
    that patch these methods on the processor instance keep working, and so
    component (4) of the split (the token traversal engine) can replace
    ``_process_single_token`` without rewiring this coordinator.
    """

    def _process_single_token(
        self,
        token: TokenInfo,
        ctx: PluginContext,
        current_node_id: NodeID | None,
        coalesce_node_id: NodeID | None = None,
        coalesce_name: CoalesceName | None = None,
        on_success_sink: str | None = None,
        row_union_node_id: NodeID | None = None,
        row_union_name: RowUnionName | None = None,
        collector_name: CollectorName | None = None,
        *,
        attempt_offset: int,
    ) -> tuple[RowResult | tuple[RowResult, ...] | None, list[WorkItem]]: ...

    def _run_barrier_intake_pass(self, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]: ...

    def resolve_sink_step(self) -> int: ...

    def _queue_key_for_blocked_item(self, item: WorkItem) -> str | None: ...


class SchedulerDrainCoordinator:
    """Owns the durable scheduler claim/drain loop for one RowProcessor."""

    def __init__(
        self,
        *,
        processor: SchedulerDrainHost,
        mode: ProcessorMode,
        run_id: str,
        scheduler: TokenSchedulerRepository,
        work_codec: SchedulerWorkCodec,
        barrier_restore_reads: BarrierRestoreReadModel | ExecutionRepository,
        clock: Clock,
        span_factory: SpanFactory,
        run_coordination: RunCoordinationRepository | None,
        answered_beats: AnsweredBeats | None,
        coordination_token: CoordinationToken | None,
        member_token: WorkerMembershipToken,
        scheduler_lease_owner: str,
        scheduler_lease_seconds: int,
        scheduler_heartbeat_seconds: int,
        item_stall_seconds: float,
        resume_checkpoint_id: str | None,
        live_barrier_holds: dict[str, _LiveBarrierHold],
        pending_group_losses: list[GroupLossSpec],
        work_prevented: WorkPrevented,
        sink_ids: Mapping[str, str],
        edge_ids: Mapping[tuple[str, str], str],
    ) -> None:
        self._processor = processor
        self._sink_ids = sink_ids
        self._edge_ids = edge_ids
        self._work_prevented = work_prevented
        # Explicit role decided at construction (elspeth-577179bba1): the
        # maintenance skip below keys on THIS, never on re-deriving
        # follower-ness from the coordination sentinels.
        self._mode = mode
        self._run_id = run_id
        self._scheduler = scheduler
        self._work_codec = work_codec
        self._barrier_restore_reads = barrier_restore_reads
        self._clock = clock
        self._spans = span_factory
        if (run_coordination is None) is not (answered_beats is None):
            raise OrchestrationInvariantError("The sweep for dead workers needs the run's record of answered beats")
        self._run_coordination = run_coordination
        self._answered_beats = answered_beats
        self._coordination_token = coordination_token
        self._member_token = member_token
        if member_token.run_id != run_id or member_token.worker_id != scheduler_lease_owner:
            raise OrchestrationInvariantError("Scheduler drain membership must match its run and lease owner")
        self._scheduler_lease_owner = scheduler_lease_owner
        self._scheduler_lease_seconds = scheduler_lease_seconds
        self._scheduler_heartbeat_seconds = scheduler_heartbeat_seconds
        self._item_stall_seconds = item_stall_seconds
        self._resume_checkpoint_id = resume_checkpoint_id
        # SHARED references (never copy): the live-token stash is written by
        # the processor's block-deciding producers and read by both the
        # barrier intake and this drain; the group-loss stage is appended by
        # the processor's loss-staging path and consumed by this drain's
        # dispositions and the processor's flush path.
        self._live_barrier_holds = live_barrier_holds
        self._pending_group_losses = pending_group_losses
        # Active scheduler claim state for in-loop heartbeat refresh
        # (ADR-026 RC6 multi-worker, archived issue elspeth-ddde8144b6). These
        # fields are non-None only inside ``drain_claims`` between
        # ``claim_ready``/``claim_pending_sink`` and the terminal ``mark_*``.
        # ``_process_single_token`` calls the processor's
        # ``_heartbeat_active_claim`` delegate on each node-iteration
        # boundary; the drain also validates once after traversal returns or
        # raises so a terminal plugin cannot reach a stale disposition. The
        # drain is single-threaded per row, so this instance state has no
        # concurrent access.
        self._active_claim_work_item_id: str | None = None
        self._last_heartbeat_at: datetime | None = None
        self._scheduler_drains_since_maintenance = 0

    # ─────────────────────────────────────────────────────────────────────────
    # Maintenance cadence
    # ─────────────────────────────────────────────────────────────────────────

    def _require_coordination_token(self) -> CoordinationToken:
        if not isinstance(self._coordination_token, CoordinationToken):
            raise OrchestrationInvariantError("Scheduler leader maintenance requires the admitted leader token")
        return self._coordination_token

    def run_maintenance(self) -> int:
        """Evict dead members then recover expired peer leases (§C.2 path 1).

        Ordering: evict-before-reap (§C.2 :232) ensures that when we rotate
        an expired item lease the owner's registry row already carries
        status='evicted' (arm b of owner_registry_dead), so the reap is
        silent (no worker_stalled emitted for already-evicted workers).

        The stall-arm reap (item_stall_budget) is the documented exception:
        it may rotate BEFORE eviction for a live-heartbeat-but-wedged-drain
        worker, and emits worker_stalled in the same transaction (§A.5 :145).

        ADR-030 §C.2/§C.3 (slice 5): followers run NO maintenance at all —
        the explicit ``ProcessorMode.FOLLOWER`` stored at construction
        (elspeth-577179bba1) returns 0 up front.  Followers must not run
        ``recover_expired_leases``: the strict API now refuses their missing
        token before any transaction, and the explicit mode guard preserves
        the stronger policy that followers do not attempt maintenance at all.
        Followers are drain-only workers; lease recovery and eviction are the
        leader's responsibility (§C.2 path 1, §C.3: "followers drain what is
        claimable, then idle/exit").

        Within LEADER mode the token is required before either maintenance
        write; no write can select an unfenced path from an optional token.
        """
        if self._mode is ProcessorMode.FOLLOWER:
            # Identical to the old post-evict-sweep skip: a follower's
            # coordination_token/run_coordination are None (validated
            # fail-closed by RowProcessor), so the evict sweep below was
            # already unreachable for it.
            self._scheduler_drains_since_maintenance = 0
            return 0

        coordination_token = self._require_coordination_token()

        # §C.2 path 1: leader evicts dead non-leader members before reaping.
        # Individual, not bulk — one evict_worker call per dead member (§B.4,
        # §C.2 :233). evict_worker is idempotent (benign skip on CAS miss).
        if self._run_coordination is not None and self._answered_beats is not None:
            from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS

            grace = DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
            if not self._answered_beats.silence_proves_death(window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, grace_seconds=grace):
                # Nobody's beats were answered, the leader's own included.
                # The next pass sweeps, one grace period later at the latest.
                return 0
            dead_members = self._run_coordination.dead_non_leader_workers(
                run_id=self._run_id,
                leader_worker_id=coordination_token.worker_id,
                grace_seconds=grace,
            )
            for target_worker_id in dead_members:
                self._run_coordination.evict_worker(
                    token=coordination_token,
                    target_worker_id=target_worker_id,
                    grace_seconds=grace,
                    window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                )

        recovered = self._scheduler.recover_expired_leases(
            coordination_token=coordination_token,
            stall_budget_seconds=self._item_stall_seconds,
        )
        self._scheduler_drains_since_maintenance = 0
        return recovered

    def _maintenance_due(self, *, recover_pending_sinks: bool) -> bool:
        """Return whether this drain should run scheduler maintenance up front."""
        if recover_pending_sinks:
            return True
        self._scheduler_drains_since_maintenance += 1
        return self._scheduler_drains_since_maintenance >= SCHEDULER_MAINTENANCE_INTERVAL

    # ─────────────────────────────────────────────────────────────────────────
    # The claim/drain loop
    # ─────────────────────────────────────────────────────────────────────────

    def drain_claims(
        self,
        *,
        ctx: PluginContext,
        pending_items: dict[str, WorkItem],
        recover_pending_sinks: bool,
        drain_all_ready: bool = False,
        preclaimed_items: list[TokenWorkItem] | None = None,
        before_claim: Callable[[], None] | None = None,
    ) -> list[RowResult]:
        """Claim and advance scheduler work until no READY work remains.

        At EOF, ``drain_all_ready`` keeps claiming after the local pending
        map empties. A peer may have published READY children unknown to
        this processor. Pending-sink recovery remains a separate decision.

        When ``recover_pending_sinks=True`` (the resume entry point), any
        PENDING_SINK rows left durable by a prior crashed worker are drained
        up front via ``claim_pending_sink`` BEFORE the main claim_ready loop
        runs. This is the only path that re-claims PENDING_SINK rows inside
        a drain.

        PENDING_SINK rows produced by the main loop itself (via
        ``mark_pending_sink`` after a transform success at sink handoff) are
        NOT re-claimed by this drain — their RowResult is already in
        ``results`` from the ``claim_ready`` path that produced them, and
        their durable scheduler row is terminalized later by
        ``mark_sink_bound_scheduler_terminal`` via the sink-write callback
        (``_make_checkpoint_after_sink_factory`` in orchestrator/core.py).
        Re-claiming them here would emit a duplicate
        ``row_result_from_pending_sink`` for the same token_id. See
        archived issue elspeth-5c5e88b071 (G3).

        Note: if a prior worker's lease on a sink-bound row is still active
        (not yet expired), ``claim_pending_sink`` won't find it (status is
        LEASED, not PENDING_SINK) and ``recover_expired_leases`` won't touch
        it (lease not yet expired). It will be stranded until the lease
        ages out, at which point a subsequent ``drain_scheduled_work`` call
        from a later resume attempt recovers it. That is correct behavior:
        the prior worker may still be alive and finishing the sink write.
        Forcing recovery here would race against an in-flight sink writer
        and risk duplicate sink emission.
        """
        if ctx.require_member_token() != self._member_token:
            raise OrchestrationInvariantError("Scheduler drain context must carry the drain's registered membership")
        if ctx.work_item is not None:
            raise OrchestrationInvariantError("Scheduler drain cannot enter with an existing work-item claim")
        results: list[RowResult] = []

        if recover_pending_sinks:
            self._drain_preexisting_pending_sinks(results)

        guard = _DrainProgressGuard(
            self._scheduler,
            run_id=self._run_id,
            caller_owner=self._scheduler_lease_owner,
            message="Work queue exceeded {limit} iterations and its remaining work is not going down. Possible infinite loop in pipeline.",
        )
        maintenance_iteration = 0
        preclaimed_queue = list(preclaimed_items or ())

        if self._maintenance_due(recover_pending_sinks=recover_pending_sinks):
            self.run_maintenance()

        while True:
            iterations = guard.next_iteration()
            if before_claim is not None:
                before_claim()

            # A source emission claimed at ingest must reach its fenced
            # disposition below, even when no operation has started. Other
            # claims and barrier intake stop here after shutdown.
            # Accepted results and durable READY/BLOCKED work survive together;
            # the caller flushes results and checkpoints the remaining work.
            if not preclaimed_queue and shutdown_requested(ctx.shutdown_event):
                self._record_work_left_behind(pending_items)
                break

            # Ruling 44 (R2): the intake pass's arms drain staged escalations
            # via take_pending_group_losses(), which — unlike
            # take_claim_group_losses() — has no frame authentication against
            # a claimed token; it is safe only because nothing is staged
            # when an out-of-claim arm runs. That has been true by
            # construction three times over (Rulings 38/39/42/43) but was
            # never actually asserted, and this exact class of gap (a staged
            # spec surviving past its intended drain point) is what each of
            # those rounds fixed. Assert it here, at the one place every
            # iteration passes through before any arm can drain: a non-empty
            # buffer means an IN-claim path (take_claim_group_losses, or the
            # empty-batch-flush drain at complete_barrier) left a staged spec
            # behind instead of draining and committing it in its own
            # transaction.
            if self._pending_group_losses:
                raise OrchestrationInvariantError(
                    f"Barrier-intake pass entry found {len(self._pending_group_losses)} "
                    "group loss(es) already staged before any out-of-claim arm ran "
                    f"({self._pending_group_losses!r}). take_pending_group_losses() drains "
                    "with no frame authentication (it trusts the buffer is empty on entry); "
                    "an in-claim path must have staged a spec without draining it before "
                    "releasing its claim. Processor/scheduler-drain bug."
                )

            # ADR-030 §E.2 (slice 3): per-iteration journal-first intake —
            # adopt intake-pending BLOCKED barrier rows into executor memory,
            # replay durable branch losses (§E.5), release late arrivals
            # (§E.3a) and evaluate count/condition triggers over post-intake
            # memory, ALL before this iteration's claim. Flush/merge outputs
            # append to the drain's results. Remember the live payloads of
            # continuations published atomically by complete_barrier.
            intake_results, intake_child_items = self._processor._run_barrier_intake_pass(ctx)
            results.extend(intake_results)
            for intake_child in intake_child_items:
                self.retain_barrier_child(intake_child, pending_items)

            # Every scheduler decision and stamp is Landscape database time
            # (ADR-047): claim_ready decides availability on it, the intake's
            # enqueues and the dispositions stamp it; no process instant is
            # handed to the repository.
            if iterations - maintenance_iteration >= SCHEDULER_MAINTENANCE_INTERVAL:
                self.run_maintenance()
                maintenance_iteration = iterations

            # Intake may run a plugin that requests shutdown. Its committed
            # outputs above still belong in results; its READY continuations
            # must wait for the next resume rather than enter RetryManager's
            # pre-attempt interruption conversion.
            if not preclaimed_queue and shutdown_requested(ctx.shutdown_event):
                self._record_work_left_behind(pending_items)
                break

            claimed: TokenWorkItem | None
            if preclaimed_queue:
                claimed = preclaimed_queue.pop(0)
            else:
                permit = admit_work(ctx.shutdown_event)
                if permit is None:
                    self._record_work_left_behind(pending_items)
                    break
                claimed = self._claim_ready(permit)
            if claimed is None:
                if recover_pending_sinks or drain_all_ready:
                    recovered = self.run_maintenance()
                    if recovered:
                        continue
                if pending_items:
                    # Only release the live payloads once every pending identity
                    # has a matching journal handoff. A peer can already have
                    # parked or finished the claim by the time we get here.
                    pending = {
                        work_item_id: (item.token.token_id, item.token.row_id, item.current_node_id)
                        for work_item_id, item in pending_items.items()
                    }
                    if self._scheduler.reads.can_relinquish_pending(
                        run_id=self._run_id, caller_owner=self._scheduler_lease_owner, pending=pending
                    ):
                        logger.info(
                            "Relinquishing %d pending continuation(s) claimed by peer workers "
                            "(run_id=%r, work_item_ids=%r, observed_statuses=%r)",
                            len(pending_items),
                            self._run_id,
                            list(pending),
                            self._scheduler.summarize_active_work(run_id=self._run_id),
                        )
                        pending_items.clear()
                        break
                    stranded = ", ".join(f"{item.token.token_id}@{item.current_node_id}" for item in pending_items.values())
                    active = "; ".join(self._scheduler.summarize_active_work(run_id=self._run_id)) or "<none>"
                    raise OrchestrationInvariantError(
                        f"Scheduler has {len(pending_items)} in-memory continuations for run {self._run_id!r} "
                        f"but no READY work item could be claimed. Stranded: {stranded}. Active journal work: {active}."
                    )
                break

            # No claim starts after the stop, whatever its route: a source
            # emission claimed at ingest is handed back undecided here too,
            # before it can reach a hold or a sink.
            if shutdown_requested(ctx.shutdown_event):
                self._preserve_unstarted_claim(claimed)
                break

            if claimed.work_item_id in pending_items:
                item = pending_items.pop(claimed.work_item_id)
            else:
                item = self._work_codec.work_item_from_scheduler(claimed)
            claimed_lease_owner = self._claimed_scheduler_lease_owner(claimed)
            # Mark this claim active so ``_process_single_token``'s per-node
            # heartbeat refreshes the right lease (archived issue elspeth-ddde8144b6).
            # Initial last_heartbeat_at is now: claim_ready just set
            # lease_expires_at = now + lease_seconds, so the first heartbeat
            # only needs to fire once heartbeat_seconds has elapsed.
            self._active_claim_work_item_id = claimed.work_item_id
            self._last_heartbeat_at = self._clock.now_utc()
            with (
                plugin_context_scope(ctx, work_item=claimed),
                self._spans.row_span(
                    item.token.row_id,
                    item.token.token_id,
                    run_id=self._run_id,
                ) as row_span,
            ):
                try:
                    try:
                        try:
                            result, child_items = self._processor._process_single_token(
                                token=item.token,
                                ctx=ctx,
                                current_node_id=item.current_node_id,
                                coalesce_node_id=item.coalesce_node_id,
                                coalesce_name=item.coalesce_name,
                                on_success_sink=item.on_success_sink,
                                attempt_offset=self.claim_attempt_offset(claimed, item.token),
                                row_union_node_id=item.row_union_node_id,
                                row_union_name=item.row_union_name,
                                collector_name=item.collector_name,
                            )
                        except (
                            SchedulerLeaseLostError,
                            RunLeadershipLostError,
                            RunMembershipLostError,
                            RunWorkerEvictedError,
                            LeaseDeadlineExpiredError,
                        ):
                            # A traversal-boundary heartbeat already refused.
                            # Do not issue a duplicate heartbeat.
                            raise
                        except Exception:
                            # A plugin exception may arrive after recovery rotated
                            # the claim. Validate before failure bookkeeping.
                            self.heartbeat_active_claim()
                            raise
                        else:
                            # A terminal plugin has no following node boundary at
                            # which traversal can observe lease loss. Validate
                            # before its result or disposition becomes visible.
                            self.heartbeat_active_claim()
                    except SchedulerLeaseLostError as exc:
                        # The lease was reaped by a peer mid-processing. The
                        # original ``work_item_id`` no longer exists (peer rewrote
                        # it under a bumped attempt) or no longer carries this
                        # worker's ``lease_owner``. Issuing ``mark_failed`` would
                        # CAS-fail and cascade into Tier-1 AuditIntegrityError —
                        # the exact failure mode this primitive exists to
                        # eliminate. Abandon the in-flight work, do NOT emit the
                        # (lost) result, and return the results that were already
                        # proven before this lease was lost. The caller's
                        # post-sink scheduler invariant check will refuse run
                        # completion if active work remains. Staged §E.5 loss
                        # records are discarded with the abandoned claim (the
                        # peer's re-drive re-stages them with its own disposition).
                        self._discard_claim_state(claimed)
                        exc.add_note("scheduler lease lost during row processing; in-flight token result was abandoned")
                        # A Tier-1 error the processing raised before the lease
                        # loss was found leaves the drain as itself, still
                        # without any disposition for the abandoned claim.
                        _raise_tier_1_error_in_chain(exc)
                        self._spans.mark_error(row_span, exc)
                        return results
                    except (RunLeadershipLostError, RunMembershipLostError, RunWorkerEvictedError) as exc:
                        # Membership loss is a coordination signal, not a plugin
                        # processing failure.  Propagate it directly: the generic
                        # arm below performs mark_failed bookkeeping, which would
                        # either mutate the abandoned lease through the lenient
                        # N=0 disposition fence or mask this signal behind an
                        # AuditIntegrityError when another member remains.
                        self._discard_claim_state(claimed)
                        exc.add_note("worker membership lost during row processing; in-flight token result was abandoned")
                        # A Tier-1 error the processing raised before the loss
                        # was found leaves the drain as itself.
                        _raise_tier_1_error_in_chain(exc)
                        raise
                    except LeaseDeadlineExpiredError as exc:
                        # The heartbeat transaction rolled back for insufficient
                        # completion reserve. This does not establish membership
                        # or generation loss and cannot authorize a disposition
                        # or a replay of the plugin's possible external effect.
                        self._discard_claim_state(claimed)
                        exc.add_note("scheduler lease completion refused; in-flight token result was abandoned")
                        _raise_tier_1_error_in_chain(exc)
                        raise
                    except UnstartedWorkInterrupted:
                        self._preserve_unstarted_claim(claimed)
                        return results
                    except StartedWorkHandedBack:
                        # As after a process death, only what the claim
                        # committed stands; what it staged goes with it.
                        self._discard_claim_state(claimed)
                        self._return_claim_undecided(claimed)
                        return results
                    except LockWaitStopped as stopped_exc:
                        # The same for a stop that ended a wait for a lock. The
                        # lock may still be held, so it is asked for once: here,
                        # or before by the write that ended the attempt.
                        self._discard_claim_state(claimed)
                        try:
                            if not stopped_exc.lock_still_held:
                                self._return_claim_undecided(claimed, one_try=True)
                        except LockStillHeld:
                            stopped_exc.lock_still_held = True
                        except (OperationalError, InterfaceError) as failed:
                            stopped_exc.add_note(f"the claim of this row ends with its lease: {type(failed.orig).__name__}")
                        if stopped_exc.lock_still_held:
                            stopped_exc.add_note("the lock is still held; the claim of this row ends with its lease")
                        raise
                    except Exception as processing_exc:
                        # As after a process death, only what the claim committed
                        # stands. A member's own loss committed with its outcome.
                        # A staged loss whose group did not finish failing must
                        # not reach the ledger as applied: resume would apply it
                        # and then derive it a second time.
                        self._discard_claim_state(claimed)
                        try:
                            self._scheduler.mark_failed(
                                work_item_id=claimed.work_item_id,
                                expected_lease_owner=claimed_lease_owner,
                                group_losses=(),
                                member_token=self._member_token,
                            )
                        except SchedulerLeaseLostError as exc:
                            # The leader can rotate the claim between its final
                            # heartbeat and failure bookkeeping. A verified
                            # handoff cannot turn this into a failed audit write.
                            self._discard_claim_state(claimed)
                            _raise_tier_1_error_in_chain(exc)
                            self._spans.mark_error(row_span, exc)
                            return results
                        except (RunMembershipLostError, RunWorkerEvictedError) as evicted_exc:
                            # The membership fence refused the failure bookkeeping:
                            # this worker was evicted mid-processing, so the peer
                            # reap path owns the item now. Propagate the eviction
                            # signal (followers exit on it) instead of wrapping it
                            # as an audit-integrity crash.
                            self._discard_claim_state(claimed)
                            evicted_exc.add_note(
                                f"processing exception {type(processing_exc).__name__} was superseded by the eviction refusal"
                            )
                            # A Tier-1 processing error is not superseded: it
                            # leaves the drain as itself.
                            _raise_tier_1_error_in_chain(evicted_exc)
                            raise
                        except Exception as scheduler_exc:
                            raise AuditIntegrityError(
                                f"Scheduler failed to mark work_item_id={claimed.work_item_id!r} failed after original "
                                f"processing exception {type(processing_exc).__name__}: {processing_exc}. "
                                f"The scheduler failure write raised {type(scheduler_exc).__name__}: {scheduler_exc}."
                            ) from scheduler_exc
                        raise
                finally:
                    self._active_claim_work_item_id = None
                    self._last_heartbeat_at = None

                try:
                    # A loss can release a sibling through complete_barrier.
                    # Retain that published identity separately from the new
                    # children that still need the parent's fenced disposition.
                    barrier_arrival = result is None and not child_items
                    if child_items:
                        unpublished: list[WorkItem] = []
                        for child in child_items:
                            if child.published_by_barrier:
                                self.retain_barrier_child(child, pending_items)
                            else:
                                unpublished.append(child)
                        child_items = unpublished

                    if result is not None and is_buffered_scheduler_result(result):
                        for child_item in child_items:
                            self.enqueue_work_item(child_item, pending_items)
                        self._mark_claimed_scheduler_work_blocked(claimed, item, hold=self.live_barrier_hold(claimed.token_id))
                        # Count the acceptance only when the leader adopts the
                        # durable arrival, just as it does for a peer's holds.
                        # §E.2: ALWAYS take another iteration — the next iteration's
                        # journal-first intake adopts the row just marked BLOCKED (and
                        # fires any count/condition trigger it satisfies) before the
                        # drain may exit.
                        continue

                    if barrier_arrival:
                        # A barrier arrival (coalesce / row_union / collector, or a
                        # follower's aggregation hold) was recorded by the processor;
                        # anything else is a structural queue hold.
                        self._mark_claimed_scheduler_work_blocked(
                            claimed,
                            item,
                            hold=self._live_barrier_holds[claimed.token_id] if claimed.token_id in self._live_barrier_holds else None,
                        )
                        # §E.2: ALWAYS take another iteration (see the buffered arm).
                        continue

                    fact = follower_result_fact(result, claimed) if self._mode is ProcessorMode.FOLLOWER else None
                    if (sink_bound_result := scheduler_sink_bound_result_for_claimed_token(result, claimed.token_id)) is not None:
                        row_payload_json = self._scheduler.serialize_row_payload(sink_bound_result.token.row_data)
                        sink_name = require_scheduler_sink_name(sink_bound_result)
                        outcome = require_scheduler_outcome(sink_bound_result).value
                        path = sink_bound_result.path.value
                        error_hash = scheduler_error_hash(sink_bound_result)
                        error_message = scheduler_error_message(sink_bound_result)
                        group_losses = self.take_claim_group_losses(claimed)
                        if child_items:
                            _, scheduled_children = self._scheduler.mark_pending_sink_with_ready_children(
                                work_item_id=claimed.work_item_id,
                                emitted_ready=tuple(self._work_codec.ready_emission(child_item) for child_item in child_items),
                                row_payload_json=row_payload_json,
                                sink_name=sink_name,
                                outcome=outcome,
                                path=path,
                                error_hash=error_hash,
                                error_message=error_message,
                                pending_decision=sink_bound_result.pending_decision,
                                expected_lease_owner=claimed_lease_owner,
                                group_losses=group_losses,
                                member_token=self._member_token,
                            )
                            self._retain_scheduled_children(child_items, scheduled_children, pending_items)
                        else:
                            self._scheduler.mark_pending_sink(
                                work_item_id=claimed.work_item_id,
                                row_payload_json=row_payload_json,
                                sink_name=sink_name,
                                outcome=outcome,
                                path=path,
                                error_hash=error_hash,
                                error_message=error_message,
                                pending_decision=sink_bound_result.pending_decision,
                                expected_lease_owner=claimed_lease_owner,
                                group_losses=group_losses,
                                member_token=self._member_token,
                            )
                        if sink_bound_result.outcome is TerminalOutcome.FAILURE:
                            self._spans.mark_error(row_span, RowResultError())
                        result = with_scheduler_pending_sink_handoff(result, claimed.token_id)
                    elif scheduler_result_failed_claimed_token(result, claimed.token_id):
                        group_losses = self.take_claim_group_losses(claimed)
                        if child_items:
                            _, scheduled_children = self._scheduler.mark_failed_with_ready_children(
                                follower_result=fact,
                                work_item_id=claimed.work_item_id,
                                emitted_ready=tuple(self._work_codec.ready_emission(child_item) for child_item in child_items),
                                expected_lease_owner=claimed_lease_owner,
                                group_losses=group_losses,
                                member_token=self._member_token,
                            )
                            self._retain_scheduled_children(child_items, scheduled_children, pending_items)
                        else:
                            self._scheduler.mark_failed(
                                follower_result=fact,
                                work_item_id=claimed.work_item_id,
                                expected_lease_owner=claimed_lease_owner,
                                group_losses=group_losses,
                                member_token=self._member_token,
                            )
                        self._spans.mark_error(row_span, RowResultError())
                    else:
                        group_losses = self.take_claim_group_losses(claimed)
                        if child_items:
                            _, scheduled_children = self._scheduler.mark_terminal_with_ready_children(
                                follower_result=fact,
                                work_item_id=claimed.work_item_id,
                                emitted_ready=tuple(self._work_codec.ready_emission(child_item) for child_item in child_items),
                                expected_lease_owner=claimed_lease_owner,
                                group_losses=group_losses,
                                member_token=self._member_token,
                            )
                            self._retain_scheduled_children(child_items, scheduled_children, pending_items)
                        else:
                            self._scheduler.mark_terminal(
                                follower_result=fact,
                                work_item_id=claimed.work_item_id,
                                expected_lease_owner=claimed_lease_owner,
                                group_losses=group_losses,
                                member_token=self._member_token,
                            )

                    if result is not None:
                        if _is_result_tuple(result):
                            results.extend(result)
                        else:
                            results.append(result)
                except SchedulerLeaseLostError as exc:
                    # The disposition writer verified the leader's recovery
                    # event after rollback. The replacement owns this result.
                    self._discard_claim_state(claimed)
                    _raise_tier_1_error_in_chain(exc)
                    self._spans.mark_error(row_span, exc)
                    return results

            if not recover_pending_sinks and not drain_all_ready and not pending_items:
                break

        return results

    def _discard_claim_state(self, claimed: TokenWorkItem) -> None:
        """The replacement reconstructs its own losses and barrier arrival."""
        self._pending_group_losses.clear()
        if claimed.token_id in self._live_barrier_holds:
            del self._live_barrier_holds[claimed.token_id]

    def _claim_ready(self, permit: AdmissionPermit) -> TokenWorkItem | None:
        permit.consume()
        return self._scheduler.claim_ready(
            member_token=self._member_token,
            lease_owner=self._scheduler_lease_owner,
            lease_seconds=self._scheduler_lease_seconds,
        )

    def _record_work_left_behind(self, pending_items: dict[str, WorkItem]) -> None:
        """Record that a stop ended this drain with claimable work still waiting."""
        if pending_items or self._scheduler.count_unquiesced_work(run_id=self._run_id) > 0:
            self._work_prevented.record()

    def _preserve_unstarted_claim(self, claimed: TokenWorkItem) -> None:
        """Keep an unstarted claim undecided for ordinary immediate resume.

        FAILED without a token outcome retains the payload and is requeued by
        resume. No plugin ran, so this writes neither a node failure nor a
        terminal outcome or group loss. The normal owner/member fence remains
        authoritative if cancellation races with eviction or lease loss.
        """
        if self._pending_group_losses:
            raise OrchestrationInvariantError("An unstarted scheduler claim cannot carry staged group losses")
        self._return_claim_undecided(claimed)

    def _return_claim_undecided(self, claimed: TokenWorkItem, *, one_try: bool = False) -> None:
        """Mark a claim FAILED without a token outcome, and record that the stop prevented its work.

        Resume requeues such an item and drives it again from the first node
        of its stretch, under attempt numbers above all that were used.
        ``one_try`` asks once for a lock that is held.
        """
        try:
            self._scheduler.mark_failed(
                work_item_id=claimed.work_item_id,
                expected_lease_owner=self._claimed_scheduler_lease_owner(claimed),
                group_losses=(),
                member_token=self._member_token,
                one_try=one_try,
            )
        except SchedulerLeaseLostError as exc:
            # A verified rotation already left the replacement READY.
            self._discard_claim_state(claimed)
            _raise_tier_1_error_in_chain(exc)
        self._work_prevented.record()

    def _drain_preexisting_pending_sinks(self, results: list[RowResult]) -> None:
        """Re-emit PENDING_SINK rows left durable by a prior crashed worker.

        Called once at the top of a recovery drain (``recover_pending_sinks=True``).
        Each claim transitions a PENDING_SINK row to LEASED under this worker's
        lease_owner and appends a reconstructed RowResult to ``results``;
        terminalization happens later via the sink-write callback
        (``mark_sink_bound_scheduler_terminal``).

        ``recover_expired_leases`` runs before the first claim, then at most
        every ``PENDING_SINK_SWEEP_SECONDS``, and once more when no row is left
        and one was claimed or repaired since the last sweep. So a prior worker's
        sink-bound lease that expires up to the last of them is recovered as PENDING_SINK and
        picked up in the same drain pass, whatever ends the run afterwards.
        A sweep visits every expired lease of this worker, and in a pass longer
        than a lease those are most of the rows it has claimed, so a sweep per
        claim would cost the square of their number.
        Every claim checks this worker's leadership itself.
        Any number of stranded pending sinks is recovered. The
        progress guard ends the loop only if the number left does not go down,
        as when some other code path keeps recreating PENDING_SINK rows behind us.

        The repair of rows whose token already has a terminal outcome reads
        every waiting row, so it runs until it finds none and again only after
        a sweep returned expired work. Nothing else can add such a row here:
        this leader records the outcomes of waiting rows, after this loop, and
        a deposed leader's sink write is fenced. A dead worker's lease can
        expire while the loop runs, with the outcome recorded and the row not.

        Only the resume entry point (``drain_scheduled_work``) calls into this
        path. Inside the main claim_ready loop, PENDING_SINK rows produced by
        ``mark_pending_sink`` MUST NOT be re-claimed here — see
        ``drain_claims`` docstring.
        """
        coordination_token = self._require_coordination_token()
        guard = _DrainProgressGuard(
            self._scheduler,
            run_id=self._run_id,
            caller_owner=self._scheduler_lease_owner,
            message="Pending-sink recovery exceeded {limit} iterations and its remaining work is not going down. "
            "Possible infinite loop in PENDING_SINK recovery.",
        )
        repair_due = True
        next_sweep = self._clock.monotonic()
        found_since_sweep = no_row_left = False
        while True:
            guard.next_iteration()

            if no_row_left or self._clock.monotonic() >= next_sweep:
                if self._scheduler.recover_expired_leases(
                    coordination_token=coordination_token,
                    stall_budget_seconds=self._item_stall_seconds,
                ):
                    repair_due = True
                elif no_row_left:
                    return
                next_sweep = self._clock.monotonic() + PENDING_SINK_SWEEP_SECONDS
                found_since_sweep = no_row_left = False
            if repair_due:
                repaired = self._scheduler.terminalize_pending_sinks_with_terminal_outcomes(
                    caller_owner=self._scheduler_lease_owner,
                    coordination_token=coordination_token,
                    sink_ids=self._sink_ids,
                    edge_ids=self._edge_ids,
                )
                if repaired:
                    found_since_sweep = True
                    continue
                repair_due = False
            pending_sink = self._scheduler.claim_pending_sink(
                coordination_token=coordination_token,
                lease_owner=self._scheduler_lease_owner,
                lease_seconds=self._scheduler_lease_seconds,
                sink_ids=self._sink_ids,
                edge_ids=self._edge_ids,
            )
            if pending_sink is None:
                if not found_since_sweep:
                    return
                no_row_left = True
                continue
            found_since_sweep = True
            results.append(self.row_result_from_pending_sink(pending_sink))

    def claim_attempt_offset(self, claimed: TokenWorkItem, token: TokenInfo) -> int:
        """The node_state attempt base for a READY claim, derived from the Tier-1 record.

        The executors write ``token.resume_attempt_offset + offset + i``, where
        ``i`` is the RetryManager's index inside this ONE claim. The two attempt
        axes move independently: a retry adds node_states without touching the
        scheduler attempt, and a lease rotation adds exactly one to the
        scheduler attempt however many node_states the lost claim wrote. So the
        scheduler attempt is only a lower bound. A re-claim (``claimed.attempt >
        1``) whose lost claim retried must start above what that claim
        recorded, or it re-inserts an attempt already on
        ``UNIQUE(token_id, step_index, attempt)``, raises Tier-1 and strands the
        token with no outcome.

        **A later claim of the token starts above everything it recorded.**
        The same holds for the first claim of a later work item of that token
        (``claimed.earlier_claim_lost``): a claim that did not finish may have
        taken another route and written at the steps this item runs, and the
        token reaches them again behind a hold. Whoever reads the highest
        attempt at a step as the last claim's relies on this order.

        **Token scope, not step scope.** One claim runs the token through
        every node up to its next hand-off, and the lost claim may have written
        at several of them. A single base for the whole re-drive is collision
        free only if it is above the token's maximum over ALL steps; a base read
        at one node collides at another (retries at N, lease lost at M). The
        price is attempt-number fidelity: the attempt can jump past numbers at
        nodes the lost claim never reached. Uniqueness wins that trade here.
        The pending-sink re-drive (:meth:`row_result_from_pending_sink`) makes
        the opposite choice because it writes at ONE step, the sink, where a
        step-scoped maximum is already collision free.

        **One total base.** A restored token already carries
        ``resume_attempt_offset = recorded max + 1``, so the recorded maximum
        is compared against the TOTAL base and only the shortfall is added
        here; a token restored with nothing written since keeps the plain
        rotation offset. A first claim (``claimed.attempt == 1``) of a token
        none of whose work items was claimed twice has nothing to rise above:
        the token's attempts at earlier nodes (the source's attempt 0 among
        them) are at other steps. It reads nothing.

        Each node_state names the base of its claim (``claim_first_attempt``),
        so a reader tells a row taken up again from a retried one.

        Reclaim provenance needs no resume checkpoint: the rotation is
        already recorded by the ``recover_expired_lease`` scheduler event, or
        by ``resume_requeue_failed`` when resume returns a FAILED item whose
        token has no outcome (a claim that died on an exception) to READY.
        """
        rotation_offset = max(claimed.attempt - 1, 0)
        if claimed.attempt <= 1 and not claimed.earlier_claim_lost:
            return rotation_offset
        recorded = self._barrier_restore_reads.get_max_node_state_attempts(self._run_id, [claimed.token_id])
        if claimed.token_id not in recorded:
            return rotation_offset
        return max(rotation_offset, recorded[claimed.token_id] + 1 - token.resume_attempt_offset)

    def row_result_from_pending_sink(self, scheduled: TokenWorkItem) -> RowResult:
        """Rebuild a sink-bound row result without re-running its producer node."""
        if scheduled.pending_sink_name is None or scheduled.pending_outcome is None or scheduled.pending_path is None:
            raise AuditIntegrityError(f"Scheduler pending sink work_item_id={scheduled.work_item_id!r} is missing sink outcome metadata.")
        # Attempt-offset derivation: if the original run already opened a SINK
        # node_state for this token (the sink write itself crashed after
        # opening attempt 0), the re-driven sink write must run at the bumped
        # attempt or its node_state insert collides with audited history.
        # Scoped to the sink step — the only step a pending-sink re-drive
        # writes; producer-node attempts must not inflate the offset. (A READY
        # re-claim is token-scoped instead; claim_attempt_offset states why.)
        max_attempts = self._barrier_restore_reads.get_max_node_state_attempts(
            self._run_id,
            [scheduled.token_id],
            step_index=self._processor.resolve_sink_step(),
        )
        if scheduled.token_id in max_attempts:
            attempt_offset = max_attempts[scheduled.token_id] + 1
        else:
            # No sink node_state exists yet: pending sinks are routinely parked
            # before their sink write ever opens attempt 0, so absence is the
            # normal first-attempt case, not corruption. The provenance guard
            # below still rejects offset > 0 without a resume checkpoint.
            attempt_offset = 0
        # This provenance guard covers the pending-sink re-drive only. A READY
        # re-claim after a lease rotation legitimately starts above attempt 0
        # with no checkpoint: its provenance is the recover_expired_lease event.
        if attempt_offset > 0 and self._resume_checkpoint_id is None:
            raise AuditIntegrityError(
                f"Scheduler pending sink token {scheduled.token_id!r} (run {self._run_id!r}) already has "
                f"node_states up to attempt {attempt_offset - 1} but this processor has no resume checkpoint "
                "provenance; re-driving without a resume_checkpoint_id would write an unattributed retry attempt."
            )
        token = TokenInfo(
            row_id=scheduled.row_id,
            token_id=scheduled.token_id,
            row_data=self._scheduler.deserialize_row_payload(scheduled.row_payload_json),
            lineage_path=scheduled.lineage_path,
            resume_attempt_offset=attempt_offset,
            resume_checkpoint_id=self._resume_checkpoint_id if attempt_offset > 0 else None,
        )
        path = TerminalPath(scheduled.pending_path)
        is_on_error_routed = path is TerminalPath.ON_ERROR_ROUTED
        # Error-carrying handoffs: a routed transform failure and a source
        # quarantine. Both were parked with the error hash the audit recorded
        # when the failure happened, and both replay THAT hash — never a
        # recomputed one (archived issue elspeth-d74d19f901). A source
        # quarantine carries no FailureInfo, live or replayed.
        carries_error = is_on_error_routed or path is TerminalPath.QUARANTINED_AT_SOURCE
        if carries_error and not scheduled.pending_error_hash:
            # The parking writers always persist the originating error hash
            # for these paths, so its absence is audit corruption.
            raise AuditIntegrityError(
                f"Scheduler pending sink work_item_id={scheduled.work_item_id!r} is {scheduled.pending_path} but carries no "
                "pending_error_hash; the replayed outcome cannot preserve the originally-audited error hash."
            )
        decision = scheduled.pending_decision
        failure = None
        if is_on_error_routed:
            if scheduled.pending_error_message is None or decision is None:
                raise AuditIntegrityError("Missing error decision on pending sink re-drive")
            if decision.kind in (PendingDecisionKind.TRANSFORM_ERROR, PendingDecisionKind.TRANSFORM_EXCEPTION, PendingDecisionKind.BATCH):
                failure = FailureInfo.from_resumed_recorded(restore_recorded_reason(scheduled.pending_error_message))
            else:
                failure = FailureInfo(exception_type="ResumedPendingSink", message=scheduled.pending_error_message)
        return RowResult(
            token=token,
            final_data=token.row_data,
            outcome=TerminalOutcome(scheduled.pending_outcome),
            path=path,
            sink_name=scheduled.pending_sink_name,
            error=failure,
            pending_decision=decision,
            scheduler_pending_sink=True,
            authoritative_error_hash=scheduled.pending_error_hash if carries_error else None,
            # A merged token keeps its merge identity even if a later node chose the sink.
            join_group_id=scheduled.join_group_id if path is TerminalPath.COALESCED else None,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Dispositions and fence identities
    # ─────────────────────────────────────────────────────────────────────────

    def _mark_claimed_scheduler_work_blocked(
        self,
        claimed: TokenWorkItem,
        item: WorkItem,
        *,
        hold: _LiveBarrierHold | None,
    ) -> None:
        """Persist BLOCKED state, recording the token exactly as it is held.

        A barrier hold takes its barrier_key AND its row from the arrival the
        processor recorded (``hold``): the claim may have run transforms since
        the item was enqueued, and every barrier restore, takeover intake and
        follower hand-off rebuilds the arriving token from this row. The
        claim-start ``item`` would hand them the pre-traversal row. A queue
        hold is taken where the claim starts (a structural queue node), so the
        claimed row is already the held row.

        On a follower no intake ever consumes the recorded arrival — the
        leader adopts this row instead — so the follower drops it once the
        row is durable.
        """
        if hold is not None:
            self._scheduler.mark_blocked(
                work_item_id=claimed.work_item_id,
                queue_key=None,
                barrier_key=hold.barrier_key,
                row_payload_json=self._scheduler.serialize_row_payload(hold.token.row_data),
                expected_lease_owner=self._claimed_scheduler_lease_owner(claimed),
                member_token=self._member_token,
            )
            if self._mode is ProcessorMode.FOLLOWER:
                del self._live_barrier_holds[claimed.token_id]
            return
        queue_key = self._processor._queue_key_for_blocked_item(item)
        if queue_key is None:
            raise OrchestrationInvariantError(
                f"Work item {claimed.work_item_id!r} (token={item.token.token_id!r}, node={item.current_node_id!r}) "
                "produced no result and no children, but has no queue or barrier key (no barrier arrival was "
                "recorded); cannot be unblocked. This is a processor bug."
            )
        self._scheduler.mark_blocked(
            work_item_id=claimed.work_item_id,
            queue_key=queue_key,
            barrier_key=None,
            row_payload_json=claimed.row_payload_json,
            expected_lease_owner=self._claimed_scheduler_lease_owner(claimed),
            member_token=self._member_token,
        )

    @staticmethod
    def _claimed_scheduler_lease_owner(claimed: TokenWorkItem) -> str:
        """Return the proven lease owner for a claimed scheduler item."""
        if claimed.lease_owner is None:
            raise AuditIntegrityError(
                f"Scheduler claimed work_item_id={claimed.work_item_id!r} without a lease_owner; "
                "cannot perform an owner-fenced state transition."
            )
        return claimed.lease_owner

    def take_claim_group_losses(self, claimed: TokenWorkItem) -> tuple[GroupLossSpec, ...]:
        """Take the staged losses for the claim being disposed (spec §6.2).

        Frame-authenticated: each staged spec must name a (group_id,
        member_key) frame that the claimed token's own lineage_path carries —
        self-authenticating, because frames are minted by openers and never
        asserted by failing code. At most one loss per bound frame per claim.

        The retired BranchLossSpec guard additionally asserted
        ``spec.token_id == claimed_token_id``; this guard deliberately drops
        that identity axis and checks only frame membership. Two distinct
        tokens can carry the same FORK frame (a branch token and its
        downstream continuations), so a loss staged for one token can now
        ride a different co-frame token's disposition transaction — the
        §E.5 co-commit guarantee loosens from "the losing branch's own
        disposition" to "some co-frame token's disposition". Durable
        integrity is unaffected: ``record_group_loss``'s same-key
        different-token_id check still raises Tier-1
        ``AuditIntegrityError`` if two distinct tokens ever try to claim the
        same (closer_name, group_id, member_key). The frame axis is what
        generalizes correctly to EXPAND frames, where the old token-equality
        guard did not apply at all.
        """
        if not self._pending_group_losses:
            return ()
        staged = tuple(self._pending_group_losses)
        self._pending_group_losses.clear()
        claimed_frames = {(frame.group_id, frame.member_key) for frame in claimed.lineage_path}
        seen: set[tuple[str, str]] = set()
        for spec in staged:
            key = (spec.group_id, spec.member_key)
            if key not in claimed_frames:
                raise OrchestrationInvariantError(
                    f"Claim disposition for token {claimed.token_id!r} found a staged group-loss "
                    f"record for group {spec.group_id!r} member {spec.member_key!r} that the claimed "
                    "token's lineage path does not carry. Frames are minted by openers, never "
                    "asserted by failing code. Processor bug."
                )
            if key in seen:
                raise OrchestrationInvariantError(
                    f"Claim disposition for token {claimed.token_id!r} staged two losses for group "
                    f"{spec.group_id!r} member {spec.member_key!r}; at most one loss per bound frame "
                    "per claim. Processor bug."
                )
            seen.add(key)
        return staged

    # ─────────────────────────────────────────────────────────────────────────
    # Active-claim heartbeat and live-hold keys
    # ─────────────────────────────────────────────────────────────────────────

    def heartbeat_active_claim(self) -> None:
        """Refresh the active scheduler lease if heartbeat interval has elapsed.

        Also called while this worker waits for the local rate limiter or for
        the next attempt. Called (via the processor's ``_heartbeat_active_claim`` delegate) from
        ``_process_single_token`` on every node-iteration boundary and by the
        drain immediately after traversal returns or raises (ADR-026 RC6
        multi-worker, archived issue elspeth-ddde8144b6 and elspeth-51a4b5c771).
        The actual DB write fires at most once per
        ``scheduler_heartbeat_seconds`` so fast plugin chains do not incur a
        write per node.

        No-op when no claim is active or the interval has not yet elapsed.

        Raises:
            SchedulerLeaseLostError: the lease was reaped or reassigned by a
                peer between the claim and this heartbeat. The caller (the
                drain loop) catches this specifically and skips both the
                in-flight result emission and the terminal ``mark_*`` write —
                issuing either would CAS-fail and cascade into a Tier-1
                AuditIntegrityError, which is the exact failure mode this
                primitive exists to eliminate.
            RunWorkerEvictedError: the registered lease owner is no longer an
                active run member. The existing eviction path propagates this
                clean-abandon signal without a scheduler disposition mutation.
            LeaseDeadlineExpiredError: the heartbeat transaction could not
                finish with sufficient lease reserve. The drain propagates
                this operational refusal without retrying or disposing work.

        **Single-plugin-call limitation.** This heartbeat fires *between* and
        *after* plugin calls, not *during* a single synchronous call. If one
        call exceeds ``scheduler_lease_seconds`` plus the stall budget, which
        covers the longest call the transforms state (``item_stall_seconds``),
        a leader may rotate the attempt while it is in flight. The post-call
        heartbeat then observes lease loss and abandons the old result or
        failure before any stale scheduler disposition. It cannot roll back an
        external effect the plugin performed; such calls have an at-least-once
        replay contract and must supply external idempotency or reconciliation.
        Sub-call lease renewal requires a watchdog/background heartbeat and is
        a separate policy choice.
        """
        if self._active_claim_work_item_id is None:
            return
        now = self._clock.now_utc()
        if self._last_heartbeat_at is not None and (now - self._last_heartbeat_at).total_seconds() < self._scheduler_heartbeat_seconds:
            return
        self._scheduler.heartbeat_lease(
            member_token=self._member_token,
            work_item_id=self._active_claim_work_item_id,
            lease_owner=self._scheduler_lease_owner,
            lease_seconds=self._scheduler_lease_seconds,
        )
        self._last_heartbeat_at = now

    def live_barrier_hold(self, token_id: str) -> _LiveBarrierHold:
        """Resolve the recorded arrival of a token about to be marked BLOCKED.

        §E.2: the historical derivation read the in-claim BUFFERED outcome's
        batch_id, which no longer exists at block time — the producer
        (``RowProcessor._record_barrier_arrival``) records the barrier_key
        alongside the arriving token instead, and the drain persists both.
        """
        try:
            return self._live_barrier_holds[token_id]
        except KeyError:
            raise AuditIntegrityError(
                f"Buffered scheduler result for token {token_id!r} has no live barrier hold stash; "
                "cannot persist a durable release barrier. Processor bug."
            ) from None

    # ─────────────────────────────────────────────────────────────────────────
    # READY work-item persistence
    # ─────────────────────────────────────────────────────────────────────────

    def retain_barrier_child(self, item: WorkItem, pending_items: dict[str, WorkItem]) -> None:
        """Keep the payload for the precise work ID published by complete_barrier.

        A peer can already have advanced the committed READY row. Re-enqueue
        would compare its current payload to the earlier emission. A local
        claim takes this payload by ID. Otherwise the normal handoff check
        must prove the peer's disposition for the same ID.
        """
        node = self._work_codec.resolve_node_cursor(item.current_node_id)
        published = work_item_id(self._run_id, item.token.token_id, node, BARRIER_EMISSION_ATTEMPT)
        if published in pending_items:
            raise OrchestrationInvariantError(f"Duplicate barrier continuation for work_item_id={published!r}.")
        pending_items[published] = item

    def _retain_scheduled_children(
        self,
        child_items: list[WorkItem],
        scheduled_children: tuple[TokenWorkItem, ...],
        pending_items: dict[str, WorkItem],
    ) -> None:
        """Retain live payloads for children made durable by an atomic disposition."""
        for child_item, scheduled in zip(child_items, scheduled_children, strict=True):
            if scheduled.status is TokenWorkStatus.READY or (
                scheduled.status is TokenWorkStatus.LEASED and scheduled.lease_owner == self._scheduler_lease_owner
            ):
                pending_items[scheduled.work_item_id] = child_item

    def enqueue_work_item(
        self,
        item: WorkItem,
        pending_items: dict[str, WorkItem],
        *,
        claim_immediately: bool = False,
    ) -> TokenWorkItem:
        """Persist a READY scheduler item and retain the live token payload.

        The row's ``available_at`` is stamped by the repository from Landscape
        database time (ADR-047), never from this drain's process clock: a
        process instant with microseconds is later than SQLite's whole-second
        database time, so a same-second continuation would be invisible to
        the very next ``claim_ready`` and trip the stranded-work invariant.
        """
        fields = self._work_codec.ready_fields(item)
        if claim_immediately:
            scheduled = self._scheduler.enqueue_ready_claimed(
                member_token=self._member_token,
                token_id=fields.token_id,
                row_id=fields.row_id,
                node_id=fields.node_id,
                step_index=fields.step_index,
                ingest_sequence=fields.ingest_sequence,
                row_payload_json=fields.row_payload_json,
                queue_key=fields.queue_key,
                barrier_key=fields.barrier_key,
                on_success_sink=fields.on_success_sink,
                join_group_id=fields.join_group_id,
                lineage_path=fields.lineage_path,
                coalesce_node_id=fields.coalesce_node_id,
                coalesce_name=fields.coalesce_name,
                row_union_name=fields.row_union_name,
                collector_name=fields.collector_name,
                lease_owner=self._scheduler_lease_owner,
                lease_seconds=self._scheduler_lease_seconds,
            )
        else:
            scheduled = self._scheduler.enqueue_ready(
                member_token=self._member_token,
                token_id=fields.token_id,
                row_id=fields.row_id,
                node_id=fields.node_id,
                step_index=fields.step_index,
                ingest_sequence=fields.ingest_sequence,
                row_payload_json=fields.row_payload_json,
                queue_key=fields.queue_key,
                barrier_key=fields.barrier_key,
                on_success_sink=fields.on_success_sink,
                join_group_id=fields.join_group_id,
                lineage_path=fields.lineage_path,
                coalesce_node_id=fields.coalesce_node_id,
                coalesce_name=fields.coalesce_name,
                row_union_name=fields.row_union_name,
                collector_name=fields.collector_name,
            )
        if scheduled.status is TokenWorkStatus.READY or (
            scheduled.status is TokenWorkStatus.LEASED and scheduled.lease_owner == self._scheduler_lease_owner
        ):
            pending_items[scheduled.work_item_id] = item
        return scheduled
