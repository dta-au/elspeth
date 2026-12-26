"""Follower-mode RowProcessor (ADR-030 §B.1, slice 5).

A follower is a cooperating elspeth process that attaches to a RUNNING run
(already led by another process) via ``elspeth join <run_id>``.  It claims
and advances READY scheduler work but never performs source ingest, barrier
trigger evaluation, checkpoint writes, or sink I/O — those are leader-only.

Construction
------------
Build via :func:`build_follower_processor`.  It wires the scheduler and
payload store but does NOT wire:

- source plugin (``source_plugin=None``) — follower has no source
- barrier restore (``barrier_restore=None``) — follower has no barrier memory
- coalesce executor (``coalesce_executor=None``) — barrier/coalesce plane is
  leader-only
- aggregation settings (``aggregation_settings={}``) — no trigger evaluation;
  instead ``follower_barrier_node_ids`` carries the aggregation node ID set so
  the processor intercepts batch-aware transforms at those nodes and calls
  ``mark_blocked`` rather than executing them row-wise (§B.2)

The ``ExecutionGraph`` is passed so the follower can recognise barrier and
sink nodes by their ``NodeID`` for hand-off routing.  Aggregation node IDs are
extracted via ``graph.get_aggregation_id_map()`` and threaded as
``follower_barrier_node_ids`` into :class:`RowProcessor`; no barrier executor
memory is needed.

Drain loop
----------
:meth:`FollowerProcessor.run` starts the heartbeat thread, then drives the
drain until one of four stop conditions:

``run_terminal``
    ``runs.status`` is not RUNNING.  The follower calls ``depart_worker``
    (CAS ``active → departed``, idempotent — finalize may have already done
    it) and exits 0.

``seat_dead``
    The heartbeat's coordination snapshot shows no live leader (or the thread
    latched ``coordination_lost_event``).  The follower rereads the run: a
    terminal run is a clean departure, as for ``run_terminal``.  A run that is
    still RUNNING means the leader is gone mid-run; the follower finishes or
    abandons the current claim, takes no new claims, then exits with a message
    naming ``elspeth resume``.

``SIGINT``
    Standard :exc:`KeyboardInterrupt` propagated from ``claim_ready``.
    Finish or abandon the current claim, depart, exit.

``evicted``
    The heartbeat thread latched its coordination-lost event
    (:class:`RunWorkerEvictedError`).  The exception propagates out of the
    drain loop; the caller receives it.

Follower dispositions (claim_ready only — never claim_pending_sink)
--------------------------------------------------------------------
For each claimed token the traversal runs the existing per-node processing
logic behind :meth:`RowProcessor.drain_follower_ready_work` — the processor's
explicit follower drain surface (its ``ProcessorMode.FOLLOWER`` contract owns
the claim_ready-only / no-pending-sink-recovery policy).  The four
disposition arms are handled by the standard RowProcessor machinery:

barrier node reached
    ``mark_blocked(barrier_key=…)`` — durable hold, **no in-memory accept**
    (§E); the traversal ends.

lossy coalesce fork-lineage token
    Durable branch-loss record written in the same lease-fenced transaction
    as the ``mark_failed``/divert (§E.5); the leader's next intake adopts it.

sink-bound
    ``mark_pending_sink`` with the full handoff bundle; the leader picks it
    up.  Followers **never perform sink I/O**.

otherwise
    ``mark_terminal`` / ``mark_failed``.

Child continuations are inserted atomically by the membership-fenced
``mark_*_with_ready_children`` dispositions of the current claim.

Per-worker JSONL journal
------------------------
FORENSIC-ONLY at N>1 (§C.4 row 13 / §F): per-statement timestamps are not
WAL commit order across processes.  Each worker appends to its own journal
file ``<db>.<worker_uuid>.jsonl``.  This module documents the doctrine but
does NOT create the journal file — journal paths are resolved by the
``LandscapeDB`` layer on open; this module records the path in the
coordination event for operator forensics.

Stop conditions and invariants are documented inline.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.contracts.coordination import (
    DEFAULT_RUN_HEARTBEAT_SECONDS,
    DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    WorkerMembershipToken,
)
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, FollowerSeatDeadError, RunMembershipLostError, RunWorkerEvictedError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.landscape.held_locks import LockWaitStopped, RunLockWaits, limit_waits
from elspeth.engine._tier_1_chain import tier_1_error_in_chain
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.engine.orchestrator.run_finalization import settle_staged_payloads
from elspeth.engine.orchestrator.shutdown import interrupt_context

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sqlalchemy.engine import Engine

    from elspeth.contracts import RowResult
    from elspeth.contracts.config.runtime import RuntimeConcurrencyConfig, RuntimeRetryConfig
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.engine.clock import Clock
    from elspeth.engine.orchestrator.ports import TelemetryManagerProtocol
    from elspeth.engine.orchestrator.types import PipelineConfig
    from elspeth.engine.spans import SpanFactory

__all__ = ["FollowerProcessor", "FollowerWorkSource", "build_follower_processor"]

logger = logging.getLogger(__name__)

# How long to wait between idle polls (no READY work found).
_IDLE_POLL_SECONDS: float = 2.0


class FollowerWorkSource(Protocol):
    """The narrow processor surface the follower drain loop drives (duck-typed).

    One method: the explicit follower drain entry
    (:meth:`RowProcessor.drain_follower_ready_work`).  The follower-mode
    contract — ``claim_ready`` only, never ``claim_pending_sink`` /
    pending-sink recovery, no pre-claimed items (ADR-030 §B.1/§C.3) — lives
    behind that name on the processor's ``ProcessorMode.FOLLOWER``; this loop
    only threads its leader-liveness probe as ``before_claim``.
    """

    def drain_follower_ready_work(
        self,
        ctx: PluginContext,
        *,
        before_claim: Callable[[], None] | None = None,
    ) -> list[RowResult]: ...


class _SeatDeadError(Exception):
    """Internal signal: no live leader seat; the follower rereads the run before choosing its exit."""

    def __init__(self, worker_id: str, run_id: str) -> None:
        super().__init__(
            f"Follower {worker_id!r} detected no live leader for run {run_id!r}; "
            "the dry run of `elspeth resume` says whether the run can be taken over"
        )
        self.worker_id = worker_id
        self.run_id = run_id


class FollowerProcessor:
    """Follower-mode drain loop wrapping a claim-only :class:`RowProcessor`.

    Construction is via :func:`build_follower_processor`, which assembles the
    inner ``RowProcessor`` with the correct follower-mode parameters.  Direct
    construction is available for testing.

    Parameters
    ----------
    processor:
        An already-constructed follower-mode work source (production: a
        ``ProcessorMode.FOLLOWER`` :class:`RowProcessor` — no source, no
        barrier executors, no checkpoint coordinator). Only the narrow
        :class:`FollowerWorkSource` surface is driven.
    member_token:
        The follower's :class:`WorkerMembershipToken` — the value
        ``admit_follower`` returned at admission (ADR-030 D4; ADR-048
        amendment). Threaded by value into the heartbeat thread and into
        ``depart_worker`` on exit; never constructed here.
    run_coordination:
        :class:`RunCoordinationRepository` for ``depart_worker`` and run-status
        polling.
    factory:
        :class:`RecorderFactory` for run-status read-backs.
    heartbeat_seconds:
        Beat cadence for the heartbeat thread (default 15 s).
    window_seconds:
        Liveness window for the heartbeat (default 80 s).
    idle_poll_seconds:
        Sleep interval between idle polls (default 2 s).
    wait_fn:
        Injectable sleep function ``wait_fn(seconds)`` for tests.
    span_factory:
        Shared engine span factory. The production builder supplies the same
        instance to the inner row processor and this outer trace scope.
    trace_started_at:
        Durable ``runs.started_at`` value used for joined-run trace identity.
        Optional only for direct no-telemetry test construction.
    engine:
        The Landscape engine on which this member waits for a held lock for as
        long as it is held. Optional only for direct test construction.
    """

    def __init__(
        self,
        processor: FollowerWorkSource,
        *,
        member_token: WorkerMembershipToken,
        run_coordination: RunCoordinationRepository,
        factory: RecorderFactory,
        heartbeat_seconds: float = DEFAULT_RUN_HEARTBEAT_SECONDS,
        window_seconds: float = DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        idle_poll_seconds: float = _IDLE_POLL_SECONDS,
        wait_fn: Callable[[float], None] | None = None,
        span_factory: SpanFactory | None = None,
        trace_started_at: datetime | None = None,
        engine: Engine | None = None,
    ) -> None:
        self._processor = processor
        self._token = member_token
        self._run_coordination = run_coordination
        self._factory = factory
        self._engine = engine
        self._heartbeat_seconds = heartbeat_seconds
        self._window_seconds = window_seconds
        self._idle_poll_seconds = idle_poll_seconds
        self._wait_fn: Callable[[float], None] = wait_fn if wait_fn is not None else time.sleep
        from elspeth.engine.spans import SpanFactory

        self._span_factory = span_factory if span_factory is not None else SpanFactory()
        self._trace_started_at = trace_started_at
        # The terminal status the last _run_is_terminal() read; None until a
        # terminal read, and None when the run row was absent.
        self._observed_terminal_status: RunStatus | None = None
        self._heartbeat: RunHeartbeatThread | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(self, ctx: PluginContext) -> RunStatus | None:
        """Start the heartbeat thread and drive the follower drain loop.

        Returns normally when the run is terminal (depart + exit 0 semantics),
        with the terminal run status the follower read, or ``None`` when the
        run row was absent.
        Raises :class:`RunWorkerEvictedError` when the heartbeat thread detects
        eviction.  Propagates :class:`KeyboardInterrupt` after a clean depart.

        Stop conditions (design §B.1 steps 4-6):

        ``run_terminal``
            ``runs.status`` transitions out of RUNNING.  Depart (idempotent)
            and return.

        ``seat_dead``
            No live leader seat (heartbeat snapshot or direct poll).  If the run
            is terminal (the leader released its seat after finalizing), depart
            and return.  Otherwise depart and raise
            :class:`FollowerSeatDeadError`.

        ``evicted``
            Heartbeat thread latched coordination-lost.  Caller receives
            :class:`RunWorkerEvictedError` AFTER a best-effort depart attempt.

        ``SIGINT``
            :exc:`KeyboardInterrupt`.  Depart, re-raise (or return if the
            caller catches it).

        Any other exception stops the heartbeat, departs the worker, and
        propagates unchanged through the common teardown seam.
        """
        with self._interrupted_by_one_signal(ctx):
            return self._run(ctx)

    @contextmanager
    def _interrupted_by_one_signal(self, ctx: PluginContext) -> Iterator[None]:
        """Let one Ctrl-C end a wait for a held lock as it ends the drain. The departure then asks once, and else within ordinary limits."""
        if self._engine is None:
            yield
            return
        stop = threading.Event() if ctx.shutdown_event is None else ctx.shutdown_event
        waits = RunLockWaits(self._engine, run_id=self._token.run_id, stop=stop, check_authority=self._check_membership)
        try:
            with interrupt_context(stop, ends_waits=waits.second_signal), waits.at_work(), waits.stopped_by(stop, tells=True):
                yield
        except LockWaitStopped as stopped:
            raise KeyboardInterrupt from stopped

    def _check_membership(self) -> None:
        """Raise when the beats found that this worker has left the run."""
        if self._heartbeat is not None:
            self._heartbeat.check_and_raise()

    def _run(self, ctx: PluginContext) -> RunStatus | None:
        heartbeat: RunHeartbeatThread | None = None
        try:
            heartbeat = self._heartbeat = RunHeartbeatThread(
                self._run_coordination,
                member_token=self._token,
                # A follower sweeps nobody, so nothing reads this record.
                answered_beats=AnsweredBeats(),
                heartbeat_seconds=self._heartbeat_seconds,
                window_seconds=self._window_seconds,
            )
            if self._trace_started_at is None:
                return self._run_bound(ctx, heartbeat)
            with self._span_factory.trace_scope(self._token.run_id, self._trace_started_at):
                return self._run_bound(ctx, heartbeat)
        finally:
            # Admission predates trace binding and heartbeat startup.
            if self._engine is not None:
                limit_waits(self._engine)
            try:
                self._best_effort_depart()
            finally:
                if heartbeat is not None:
                    heartbeat.raise_fatal_failure()

    def _run_bound(self, ctx: PluginContext, heartbeat: RunHeartbeatThread) -> RunStatus | None:
        """Drive the follower while any production trace scope is active."""
        terminal_exit = False
        # A Tier-1 error found inside a membership loss, and its own cause,
        # context and suppression flag as the processing raised it.
        tier_1_error: BaseException | None = None
        tier_1_links: tuple[BaseException | None, BaseException | None, bool] = (None, None, False)
        try:
            heartbeat.start()
            self._drain_loop(ctx, heartbeat)
        except RunMembershipLostError as exc:
            # A drain pass can lose membership mid-pass when the leader's
            # complete_run departed our run_workers row in the SAME txn that
            # stamped the run terminal (finalize-departure, design case a).
            # Every membership-fenced verb the drain reaches (claim_ready, the
            # node-state and disposition writes, heartbeat_lease) refuses with
            # RunMembershipLostError; the in-verb CAS re-probes raise
            # RunWorkerEvictedError (the arm below). The top-of-loop
            # discrimination only covers the heartbeat-latch path; recheck run
            # status here before reporting a true eviction.
            #
            # A Tier-1 error the processing raised before the refusal leaves
            # as itself, whatever the run's status (CLI exit 4).
            tier_1_error = self._tier_1_error_noting_membership_loss(exc)
            if tier_1_error is not None:
                tier_1_links = (tier_1_error.__cause__, tier_1_error.__context__, tier_1_error.__suppress_context__)
                raise tier_1_error from exc
            if self._run_is_terminal():
                logger.info(
                    "follower %r: membership lost, run %r is terminal — exiting cleanly",
                    self._token.worker_id,
                    self._token.run_id,
                )
                terminal_exit = True
                return self._observed_terminal_status
            # True eviction: leader's housekeeping sweep evicted us while the
            # run is still RUNNING (design case b). Report it as the eviction
            # it is (CLI exit 3), whichever fence observed it.
            raise RunWorkerEvictedError(
                worker_id=self._token.worker_id,
                run_id=self._token.run_id,
                reason=f"membership fence refused verb {exc.verb!r}",
            ) from exc
        except RunWorkerEvictedError as exc:
            # The claim re-probe's eviction: discriminated as the arm above.
            tier_1_error = self._tier_1_error_noting_membership_loss(exc)
            if tier_1_error is not None:
                tier_1_links = (tier_1_error.__cause__, tier_1_error.__context__, tier_1_error.__suppress_context__)
                raise tier_1_error from exc
            if self._run_is_terminal():
                logger.info(
                    "follower %r: membership lost, run %r is terminal — exiting cleanly",
                    self._token.worker_id,
                    self._token.run_id,
                )
                terminal_exit = True
                return self._observed_terminal_status
            raise
        except (KeyboardInterrupt, LockWaitStopped):
            logger.info(
                "follower %r: SIGINT received — departing from run %r",
                self._token.worker_id,
                self._token.run_id,
            )
            raise
        except _SeatDeadError:
            # No live leader seat. A leader that finished the run releases its
            # seat after finalizing, so a follower that read RUNNING before the
            # finish can find the seat gone with the run already terminal:
            # recheck the run before reporting a dead leader.
            if self._run_is_terminal():
                logger.info(
                    "follower %r: no live leader seat, run %r is terminal — exiting cleanly",
                    self._token.worker_id,
                    self._token.run_id,
                )
                terminal_exit = True
                return self._observed_terminal_status
            # The seat is gone while the run is still RUNNING. Depart, then
            # raise FollowerSeatDeadError so the CLI can surface the
            # "use elspeth resume" guidance and exit with a distinct code
            # (design §B.1 step 5).
            raise FollowerSeatDeadError(
                worker_id=self._token.worker_id,
                run_id=self._token.run_id,
            ) from None
        else:
            # Clean terminal exit.
            terminal_exit = True
            return self._observed_terminal_status
        finally:
            if tier_1_error is not None:
                # Raising it from the membership loss rewrote these links.
                # Restored here, the Tier-1 error leaves with its chain as the
                # processing raised it, and a cleanup failure below that
                # supersedes it still carries it, chain and all, as context.
                tier_1_error.__cause__, tier_1_error.__context__, tier_1_error.__suppress_context__ = tier_1_links
            if terminal_exit:
                heartbeat.stop(final_beat=False)
            else:
                heartbeat.stop()

    def _tier_1_error_noting_membership_loss(self, membership_loss: BaseException) -> BaseException | None:
        """Return a Tier-1 error from the membership loss's chain, noted with the loss, or None."""
        tier_1_error = tier_1_error_in_chain(membership_loss)
        if tier_1_error is not None:
            tier_1_error.add_note(
                f"follower {self._token.worker_id!r} lost its run membership while this error was propagating: "
                f"{type(membership_loss).__name__}: {membership_loss}"
            )
        return tier_1_error

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _drain_loop(self, ctx: PluginContext, heartbeat: RunHeartbeatThread) -> None:
        """Drive claim_ready in a loop until a stop condition is reached.

        Raises:
            RunWorkerEvictedError: Propagated from heartbeat.check_and_raise().
            _SeatDeadError: No live leader detected.
            KeyboardInterrupt: SIGINT.
        """
        run_id = self._token.run_id
        worker_id = self._token.worker_id

        leader_recheck_interval = max(self._window_seconds / 4.0, 1.0)
        last_leader_check_monotonic: float | None = None

        def ensure_leader_live(*, force: bool = False) -> None:
            nonlocal last_leader_check_monotonic
            monotonic_now = time.monotonic()
            if (
                not force
                and last_leader_check_monotonic is not None
                and monotonic_now - last_leader_check_monotonic < leader_recheck_interval
            ):
                return
            last_leader_check_monotonic = monotonic_now
            if self._run_coordination.leader_gone(run_id=run_id):
                raise _SeatDeadError(worker_id, run_id)

        def ensure_leader_live_before_claim() -> None:
            heartbeat.raise_fatal_failure()
            ensure_leader_live(force=True)

        while True:
            heartbeat.raise_fatal_failure()
            # Eviction / finalize-departure discrimination (design §B.1 step 5,
            # §D finalize flip).  The heartbeat latch is set on TWO distinct
            # events that differ in meaning:
            #
            #   (a) finalize-departure: complete_run flipped our run_workers row
            #       to 'departed' AND stamped runs.status as terminal in ONE
            #       IMMEDIATE txn.  worker_heartbeat returns worker_active=False
            #       because the row is no longer 'active'.  Correct exit: clean
            #       depart + return (exit 0).
            #
            #   (b) true eviction: the leader's §C.2 housekeeping sweep evicted
            #       this worker while the run is still RUNNING.  Correct exit:
            #       propagate RunWorkerEvictedError (exit 3 at the CLI).
            #
            # We cannot discriminate from the latch alone; read runs.status
            # first.  If the run is terminal → clean exit (case a).  Only then
            # propagate the eviction error (case b).
            if heartbeat.coordination_lost:
                if self._run_is_terminal():
                    logger.info(
                        "follower %r: heartbeat latch set, run %r is terminal — exiting cleanly",
                        worker_id,
                        run_id,
                    )
                    return
                heartbeat.check_and_raise()

            # ── check run status ──────────────────────────────────────
            if self._run_is_terminal():
                logger.info(
                    "follower %r: run %r is terminal — departing",
                    worker_id,
                    run_id,
                )
                return

            # ── check leader liveness ─────────────────────────────────
            ensure_leader_live()

            # ── attempt one claim-and-drain pass ──────────────────────
            # drain_follower_ready_work is the processor's EXPLICIT follower
            # drain surface (elspeth-577179bba1): it claims ALL currently
            # READY work until the queue is empty. The follower-mode contract
            # — claim_ready only, never pending-sink recovery (sink work is
            # leader-only), no pre-claimed items — is owned by the
            # processor's ProcessorMode.FOLLOWER, not by flag wiring here.
            # The outer loop handles idle/terminal/seat-dead between drain
            # passes.
            drained = self._processor.drain_follower_ready_work(
                ctx,
                before_claim=ensure_leader_live_before_claim,
            )

            if drained:
                # Work was found and advanced; loop immediately.
                logger.debug(
                    "follower %r: drained %d results from run %r",
                    worker_id,
                    len(drained),
                    run_id,
                )
                continue

            # ── idle: no READY work right now ─────────────────────────
            # The run is still RUNNING here, so this member can still register what it staged
            # and never recorded. Once the leader has finalized, it no longer can.
            settle_staged_payloads(self._factory, run_id=run_id)
            logger.debug(
                "follower %r: idle — no READY work in run %r; polling in %.1fs",
                worker_id,
                run_id,
                self._idle_poll_seconds,
            )
            self._wait_fn(self._idle_poll_seconds)

    def _run_is_terminal(self) -> bool:
        """Return True when the run's status is no longer RUNNING, recording the status read."""
        run = self._factory.run_lifecycle.get_run(self._token.run_id)
        if run is None:
            # Run disappeared — treat as terminal, with no status to report.
            self._observed_terminal_status = None
            return True
        if run.status == RunStatus.RUNNING:
            return False
        self._observed_terminal_status = run.status
        return True

    def _best_effort_depart(self) -> None:
        """Call depart_worker, recording operational DB failures during teardown.

        ``depart_worker`` is atomic (one membership-fenced transaction: fence,
        departure CAS, event insert) and reifies the benign "finalize already
        departed this row" race as a normal return (the fence's refusal is the
        verb's declared no-op). Operational, driver connection, and pool
        failures are recorded at WARNING. Lease expiry reclaims a worker
        whose departure could not persist.
        Anything else — an ``IntegrityError`` (the CAS and audit-event insert
        share one transaction, so a constraint failure there is corruption
        evidence, not an established race), Tier-1 audit-integrity errors,
        and programming failures — propagates.
        """
        settle_staged_payloads(self._factory, run_id=self._token.run_id)
        try:
            self._run_coordination.depart_worker(member_token=self._token)
        except (OperationalError, InterfaceError, DisconnectionError, PoolTimeoutError):
            logger.warning(
                "follower %r: depart_worker hit an operational DB failure; lease expiry will reclaim the seat",
                self._token.worker_id,
                exc_info=True,
            )


def build_follower_processor(
    *,
    factory: RecorderFactory,
    member_token: WorkerMembershipToken,
    graph: ExecutionGraph,
    config: PipelineConfig,
    payload_store: PayloadStore,
    clock: Clock | None = None,
    concurrency_config: RuntimeConcurrencyConfig | None = None,
    telemetry: TelemetryManagerProtocol | None = None,
    scheduler_lease_seconds: int = 300,
    scheduler_heartbeat_seconds: int = 60,
    retry_config: RuntimeRetryConfig,
) -> FollowerProcessor:
    """Assemble a follower-mode :class:`FollowerProcessor`.

    The inner :class:`RowProcessor` is constructed through the SHARED builder
    (``processor_factory.build_row_processor``) with ``mode=ProcessorMode.FOLLOWER``
    (elspeth-577179bba1, absorbing elspeth-07b2031e41 part (b)) — previously a
    hand-assembled argument list that could drift from the leader/resume path.
    The builder's FOLLOWER gates own the follower-specific wiring:

    - ``source_plugin=None`` — no source ingest
    - ``barrier_restore=None`` — no barrier memory
    - ``coalesce_executor=None`` — no coalesce executor (leader-only plane;
      no settings.coalesce required even on a coalesce graph)
    - ``follower_retry_config=retry_config`` — the run's retry policy (one
      retry authority; the follower has no ``ElspethSettings`` here)
    - ``aggregation_settings={}`` — no trigger evaluation (barrier counting is
      leader-only per §B.2); ``follower_barrier_node_ids`` carries the
      aggregation node ID set so the processor intercepts batch-aware transforms
      at those nodes and calls ``mark_blocked`` rather than running them row-wise
    - ``run_coordination=None`` — followers do NOT run the §C.2 housekeeping
      eviction sweep (leader-only)
    - ``coordination_token=None`` / ``member_token=<admission token>`` — a
      follower presents no epoch fence and carries exactly its membership
      authority (ADR-030 D4; the RowProcessor FOLLOWER guard is this type
      distinction): it drives the item-layer CAS verbs, which fence on
      lease_owner, and the membership-fenced verbs, which fence on the token
    - ``scheduler_lease_owner=member_token.worker_id`` — the registered worker
      identity IS the scheduler lease_owner (§A.1); the member token fences
      each claim and atomic disposition with its child continuations

    The coordination_token/run_coordination Nones remain correct ABSENCES; the
    explicit mode flag, not their None-ness, drives follower branch selection,
    and RowProcessor validates the combination fail-closed at construction.

    Args:
        factory: RecorderFactory bound to the run's audit DB.
        member_token: The follower's :class:`WorkerMembershipToken` as returned
            by :meth:`Orchestrator.join_run` (``admit_follower``'s value). The
            run being joined IS ``member_token.run_id``; the registered worker
            identity IS ``member_token.worker_id``.
        graph: The run's :class:`ExecutionGraph` (from the pipeline config).
        config: The run's :class:`PipelineConfig`.
        payload_store: PayloadStore for row payload persistence.
        clock: Optional clock injection for tests.
        concurrency_config: Runtime worker bounds shared with leader/resume.
        telemetry: Runtime telemetry manager shared with executor traversal.
        scheduler_lease_seconds: Item lease TTL (default 300 s).
        scheduler_heartbeat_seconds: Item heartbeat cadence (default 60 s).
        retry_config: The run's retry policy, built from the admitted
            settings' ``retry`` block (``RuntimeRetryConfig.from_settings``).
            Admission requires the follower's config_hash to equal the run's,
            so this is the leader's own policy: a transient failure is retried
            the same way whichever process claimed the row.

    Returns:
        A :class:`FollowerProcessor` ready to drive via :meth:`FollowerProcessor.run`.
    """
    from elspeth.engine.orchestrator.graph_wiring import (
        assign_plugin_node_ids,
        build_source_id_map,
        load_edge_map,
    )
    from elspeth.engine.orchestrator.processor_factory import build_row_processor
    from elspeth.engine.scheduler_drain import ProcessorMode
    from elspeth.engine.spans import SpanFactory

    run_id = member_token.run_id
    durable_run = factory.run_lifecycle.get_run(run_id)
    if durable_run is None:
        raise AuditIntegrityError(f"Cannot build follower processor: run {run_id!r} not found in Landscape")

    span_factory = SpanFactory(telemetry_emit=telemetry.handle_event) if telemetry is not None else SpanFactory()

    # Assign node_id to all plugin instances before building the traversal
    # context.  build_dag_traversal_context (inside build_row_processor)
    # requires transform.node_id to be set on every transform; the leader does
    # this via run_context_factory.py's assign_plugin_node_ids call, but the follower
    # path omitted it (slice 5 bug: build_follower_processor never called
    # assign_plugin_node_ids).
    #
    # source_id_map comes from the SAME loader the leader and resume use
    # (elspeth-07b2031e41 — the loop was previously copy-pasted per seam).
    source_id_map = build_source_id_map(graph)

    assign_plugin_node_ids(
        sources=config.sources,
        transforms=config.transforms,
        sinks=config.sinks,
        source_id_map=source_id_map,
        transform_id_map=graph.get_transform_id_map(),
        sink_id_map=graph.get_sink_id_map(),
        aggregation_node_ids=frozenset(graph.get_aggregation_id_map().values()),
    )

    # Source node (first source in the graph).  Followers need this to
    # construct the step_resolver closure but never call on_start/load/etc.
    sources = graph.get_sources()
    if not sources:
        raise ValueError(f"ExecutionGraph for run {run_id!r} has no source nodes")
    source_id = sources[0]

    # Load the edge_map through the shared loader (same helper as the resume
    # path) so GateExecutor has the correct edge_id for routing events.
    edge_map = load_edge_map(factory.data_flow, run_id)

    # Authority: a follower carries its WorkerMembershipToken (the value
    # admit_follower returned) and NO CoordinationToken — it never presents an
    # epoch fence. coordination_token=None keeps _require_coordination_token
    # unreachable and derives run_coordination=None (no §C.2 housekeeping
    # sweep) — both remain correct ABSENCES; ProcessorMode.FOLLOWER, not their
    # None-ness, drives follower branch selection, and RowProcessor validates
    # the combination fail-closed (member token present, leader token absent).
    #
    # The follower's run_workers row is required for the membership fence on
    # claim_ready and atomic dispositions with child continuations — the fence
    # uses the admitted member_token, whose worker_id is scheduler_lease_owner.
    processor, _coalesce_node_map, _coalesce_executor = build_row_processor(
        graph=graph,
        config=config,
        settings=None,  # follower: no coalesce registration
        follower_retry_config=retry_config,  # the run's settings.retry (config_hash-equal to the leader's)
        factory=factory,
        run_id=run_id,
        source_id=source_id,
        edge_map=edge_map,
        route_resolution_map=graph.get_route_resolution_map(),
        config_gate_id_map=graph.get_config_gate_id_map(),
        coalesce_id_map=graph.get_coalesce_id_map(),
        payload_store=payload_store,
        answered_beats=None,  # follower: no sweep for dead workers
        span_factory=span_factory,
        clock=clock,
        max_workers=concurrency_config.max_workers if concurrency_config is not None else None,
        telemetry=telemetry,
        mode=ProcessorMode.FOLLOWER,
        scheduler_lease_owner=member_token.worker_id,  # §A.1: registered identity = lease owner
        scheduler_lease_seconds=scheduler_lease_seconds,
        scheduler_heartbeat_seconds=scheduler_heartbeat_seconds,
        barrier_restore=None,  # follower: never restores barriers
        coordination_token=None,  # follower: no epoch fence
        member_token=member_token,  # follower: exactly its membership authority
        check_coordination_latch=None,  # no caller holds a follower: its membership is its authority
        stop_cause=None,  # a follower names no cause: it installs no signal handler, and Ctrl-C ends its process as an interrupt
    )

    return FollowerProcessor(
        processor=processor,
        member_token=member_token,
        run_coordination=factory.run_coordination,
        factory=factory,
        span_factory=span_factory,
        trace_started_at=durable_run.started_at,
        engine=factory.run_coordination.engine,
    )
