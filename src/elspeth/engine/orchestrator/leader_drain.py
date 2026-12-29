"""LeaderDrainCoordinator: fresh-run phase sequencing for the leader worker.

Extracted from ``Orchestrator._execute_run`` (archived issue elspeth-9e71ae82a4).
The facade keeps a thin ``_execute_run`` delegator (characterization tests
drive it directly) and injects ``register_graph_nodes_and_edges`` per call as
a bound method, so tests that stub that method on the orchestrator instance
keep intercepting the GRAPH phase.

Owns the run-body ordering: run-start checkpoint -> graph registration ->
context init -> transform runtime preflights -> sequential multi-source
ingest -> bounded peer-lease wait -> unresolved-work invariant -> leader sink
flush -> follower pending-sink drain -> deferred invariant sweep -> final
progress + PROCESS completion. The bounded-poll mechanics themselves live in
:class:`~elspeth.engine.orchestrator.leader_follower_drain.LeaderFollowerDrain`.

Behaviour-preserving: exception translation (``GracefulShutdownError``
re-raised, everything else wrapped in ``_RunFailedWithPartialResultError``
with live partial counters), the ``cleanup_plugins`` finally arm, and the
RUNNING-status return (the run-lifecycle wrapper owns terminal finalize) are
unchanged. Tests that previously patched
``…orchestrator.core.run_transform_runtime_preflights`` or
``…orchestrator.core.time.sleep`` / ``.monotonic`` patch this module instead.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from elspeth.contracts import RunMode, RunStatus
from elspeth.contracts.cli import ProgressEvent
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.errors import (
    GracefulShutdownError,
    OrchestrationInvariantError,
)
from elspeth.contracts.events import PhaseCompleted, PipelinePhase
from elspeth.contracts.types import NodeID
from elspeth.core.config import RetrySettings
from elspeth.core.landscape.held_locks import LockWaitStopped
from elspeth.engine.admission import record_work_prevented, user_stop_requested, work_was_prevented
from elspeth.engine.executors.replay_sink_effect import verify_run_results
from elspeth.engine.orchestrator.aggregation import flush_remaining_aggregation_buffers
from elspeth.engine.orchestrator.cleanup import cleanup_plugins
from elspeth.engine.orchestrator.counter_classification import TERMINAL_PAIR_COUNTER_EFFECTS, apply_counter_increments
from elspeth.engine.orchestrator.leader_follower_drain import LeaderFollowerDrain
from elspeth.engine.orchestrator.outcomes import accumulate_row_outcomes, flush_coalesce_pending, flush_row_union_pending
from elspeth.engine.orchestrator.run_state import LoopContext, LoopResult, _RunFailedWithPartialResultError, interrupted_run
from elspeth.engine.orchestrator.runtime_preflight import run_transform_runtime_preflights
from elspeth.engine.orchestrator.types import (
    ExecutionCounters,
)
from elspeth.engine.retry import RetryManager

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Mapping

    from elspeth.contracts.coordination import CoordinationToken, StopCause
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.contracts.types import CoalesceName
    from elspeth.core.config import ElspethSettings
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.events import EventBusProtocol
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.engine.answered_beats import AnsweredBeats
    from elspeth.engine.coalesce_executor import CoalesceExecutor
    from elspeth.engine.orchestrator.checkpointing import CheckpointCoordinator
    from elspeth.engine.orchestrator.ports import EndOfInputBarrierProcessorPort, LateWorkDrainPort
    from elspeth.engine.orchestrator.run_context_factory import RunContextFactory
    from elspeth.engine.orchestrator.run_mode_policy import AdmittedRun
    from elspeth.engine.orchestrator.run_state import (
        GraphArtifacts,
        PendingTokenMap,
    )
    from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
    from elspeth.engine.orchestrator.source_iteration import SourceIterationDriver
    from elspeth.engine.orchestrator.types import (
        PipelineConfig,
        RunResult,
    )

    RegisterGraphNodesAndEdges = Callable[
        [RecorderFactory, str, PipelineConfig, ExecutionGraph, CoordinationToken],
        GraphArtifacts,
    ]


def make_peer_drain(
    loop_ctx: LoopContext,
    shutdown_event: threading.Event | None,
    check_coordination_latch: Callable[[], None] | None,
) -> LeaderFollowerDrain:
    """Share one peer wait across EOF and finalization, including on resume."""
    run_id = loop_ctx.processor.run_id

    def _shutdown_during_wait() -> GracefulShutdownError:
        """Build the canonical INTERRUPTED signal from the live counters.

        A SIGINT observed while waiting on / draining peer work must surface
        the same resumable GracefulShutdownError the source loop and sink
        flush raise (counter-bearing, run_id-scoped), not a bare message.
        """
        # Peers still hold claims, or decided rows still await a
        # sink: the stop keeps this leader from finishing them.
        record_work_prevented(loop_ctx.processor.work_prevented)
        return interrupted_run(run_id, loop_ctx.counters)

    return LeaderFollowerDrain(
        processor=loop_ctx.processor,
        run_id=run_id,
        shutdown_event=shutdown_event,
        check_coordination_latch=check_coordination_latch,
        make_shutdown_error=_shutdown_during_wait,
    )


class LeaderDrainCoordinator:
    """Owns the leader's source/process/sink phase sequencing for a fresh run."""

    def __init__(
        self,
        *,
        events: EventBusProtocol,
        checkpoints: CheckpointCoordinator,
        context_factory: RunContextFactory,
        sink_flush: SinkFlushCoordinator,
        source_driver: SourceIterationDriver,
    ) -> None:
        self._events = events
        self._checkpoints = checkpoints
        self._context_factory = context_factory
        self._sink_flush = sink_flush
        self._source_driver = source_driver

    def execute_run(
        self,
        factory: RecorderFactory,
        run_id: str,
        config: PipelineConfig,
        graph: ExecutionGraph,
        settings: ElspethSettings | None = None,
        *,
        admitted_run: AdmittedRun | None = None,
        payload_store: PayloadStore,
        shutdown_event: threading.Event,
        coordination_token: CoordinationToken,
        answered_beats: AnsweredBeats,
        check_coordination_latch: Callable[[], None] | None,
        stop_cause: Callable[[], StopCause] | None,
        before_plugin_effects: Callable[[], RecorderFactory | None] | None = None,
        register_graph_nodes_and_edges: RegisterGraphNodesAndEdges,
    ) -> RunResult:
        """Execute the run using the execution graph.

        Orchestrates the four phases: graph registration, context initialization,
        source+process loop, sink writes. Returns RunStatus.RUNNING — the public
        run() wrapper transitions to COMPLETED after finalize_run().

        Parameters
        ----------
        check_coordination_latch:
            Optional callable forwarded to the per-source processing loop.
            Pass ``RunHeartbeatThread.check_and_raise`` from the enclosing
            ``run()`` method so the drain loop surfaces
            :class:`~elspeth.contracts.errors.RunWorkerEvictedError` at each
            row boundary when the heartbeat thread detects seat deposition.
            ``None`` disables latch polling (non-coordinated runs).
        register_graph_nodes_and_edges:
            The GRAPH-phase entry point. The facade passes its bound
            ``Orchestrator._register_graph_nodes_and_edges`` delegator so
            instance-level stubs on the orchestrator keep intercepting.
        """
        # F1 design D4: sequence-0 run-start checkpoint. Written before any
        # source iteration so every checkpointing-enabled run carries a
        # topology baseline; a run with NO checkpoint row then genuinely
        # predates run-start checkpointing or ran with checkpointing
        # disabled (can_resume's missing-baseline refusal, Task 3.2).
        # The resume path does NOT write this — it rebases onto the
        # persisted sequence (ResumeCoordinator.resume -> rebase_sequence).
        # Failures propagate: no baseline means the run cannot checkpoint.
        self._checkpoints.checkpoint_run_start(coordination_token=coordination_token)

        # 1. Register graph nodes and edges
        artifacts = register_graph_nodes_and_edges(factory, run_id, config, graph, coordination_token)

        # 2. Initialize context + processor
        if before_plugin_effects is not None:
            executing = before_plugin_effects()
            if executing is not None:
                # Crossing PREPARED invalidates the initialization writer.
                # Both the repositories and plugins need the executing handle.
                factory = executing
                if factory.payload_store is None:
                    raise OrchestrationInvariantError("Execution requires a bound payload store")
                payload_store = factory.payload_store
        run_ctx = self._context_factory.initialize_run_context(
            factory,
            run_id,
            config,
            graph,
            settings,
            artifacts,
            payload_store,
            admitted_run=admitted_run,
            shutdown_event=shutdown_event,
            coordination_token=coordination_token,
            answered_beats=answered_beats,
            check_coordination_latch=check_coordination_latch,
            stop_cause=stop_cause,
        )
        preflight_retry_manager = RetryManager(
            RuntimeRetryConfig.from_settings(settings.retry if settings is not None else RetrySettings())
        )
        try:
            run_transform_runtime_preflights(
                factory,
                run_id,
                run_ctx.transforms,
                run_ctx.ctx,
                retry_manager=preflight_retry_manager,
                shutdown_event=shutdown_event,
                check_coordination_latch=check_coordination_latch,
            )
        except BaseException as pending_exc:
            cleanup_plugins(config, run_ctx.ctx, include_source=True, pending_exc=pending_exc, started_transforms=run_ctx.transforms)
            raise

        loop_ctx = LoopContext(
            counters=ExecutionCounters(),
            pending_tokens={name: [] for name in config.sinks},
            processor=run_ctx.processor,
            ctx=run_ctx.ctx,
            config=config,
            agg_transform_lookup=run_ctx.agg_transform_lookup,
            coalesce_executor=run_ctx.coalesce_executor,
            coalesce_node_map=run_ctx.coalesce_node_map,
        )

        cleanup_pending_exc: BaseException | None = None
        try:
            _leader_follower_drain = make_peer_drain(loop_ctx, shutdown_event, check_coordination_latch)
            loop_ctx.peer_drain = _leader_follower_drain
            # 3. Source + Process phase. This is sequential multi-source ingest:
            # each declared source is iterated in turn with the active
            # ``SourceProtocol`` passed explicitly into the loop.
            # YAML declaration order is the determinism anchor for cross-source
            # ``ingest_sequence`` assignment. The scheduler's concurrency
            # contract is worker-token concurrency, not concurrent source iteration.
            # Per ADR-025 §1, the prior synthetic
            # ``replace(config, source=..., sources={...})`` per-iteration
            # config-mutation pattern is deleted.
            loop_result: LoopResult | None = None
            source_items = tuple(artifacts.source_id_map.items())
            for source_ordinal, (source_name, source_id) in enumerate(source_items):
                active_source = config.sources[source_name]
                loop_result = self._source_driver.run_main_processing_loop(
                    loop_ctx,
                    factory,
                    run_id,
                    source_id,
                    artifacts.edge_map,
                    active_source_name=source_name,
                    active_source=active_source,
                    shutdown_event=shutdown_event,
                    flush_end_of_input=source_ordinal == len(source_items) - 1,
                    check_coordination_latch=check_coordination_latch,
                    coordination_token=coordination_token,
                )
                if loop_result.interrupted:
                    break

            if loop_result is None:
                raise OrchestrationInvariantError("Pipeline has no sources to process")

            # EOF has waited for peer producers and drained their READY children.
            if not loop_result.interrupted and loop_ctx.processor.has_unresolved_scheduler_work():
                active_work = "; ".join(loop_ctx.processor.summarize_unresolved_scheduler_work()) or "<unknown>"
                raise OrchestrationInvariantError(
                    f"Run '{run_ctx.processor.run_id}' left non-terminal scheduler work after final source flush. "
                    "Blocked or READY scheduler state must be resolved before run completion. "
                    f"Active scheduler work: {active_work}."
                )

            # 4. Sink writes — outside the source_load track_operation context.
            # Each sink write still gets its own sink_write operation, but it is
            # owned by the sink-effect reservation (SinkEffectReservation
            # ._insert_or_compare_operation), keyed on the effect identity — not
            # by a track_operation call in SinkExecutor. A boundary violation
            # that raises before the effect is reserved records its own failed
            # sink_write operation instead (elspeth-207c9fbb0b).
            on_token_written_factory = self._checkpoints.make_checkpoint_after_sink_factory(
                run_ctx.processor, coordination_token=coordination_token
            )
            self._sink_flush.flush_and_write_sinks(
                factory,
                run_id,
                loop_ctx,
                artifacts.sink_id_map,
                artifacts.edge_map,
                loop_result.interrupted,
                on_token_written_factory=on_token_written_factory,
                scheduler_terminalizer=run_ctx.processor,
                check_coordination_latch=check_coordination_latch,
                coordination_token=coordination_token,
            )

            # 4b. ADR-030 multi-worker: after the leader's own sink writes are done
            # (all leader PENDING_SINK rows are now TERMINAL), drain the PENDING_SINK
            # rows produced by follower workers and write those to sinks.  In the
            # single-worker case, has_scheduled_work() returns False immediately
            # (no follower PENDING_SINK rows exist) and the loop body never runs.
            #
            # LOOP (not single-pass): a follower that transitions LEASED→PENDING_SINK
            # AFTER drain_scheduled_work's claim loop returns would leave a late
            # PENDING_SINK row.  We re-drain until BOTH has_peer_active_leases() (no
            # peer still holds an in-flight lease that could become PENDING_SINK) and
            # has_scheduled_work() (no undrained PENDING_SINK row) are false.  The
            # wait is bounded by the same liveness-multiple deadline as 4b-pre and
            # honours shutdown/deposition each iteration; on timeout we stop draining
            # and rely on complete_run's quiescence arm as the backstop (a residual
            # PENDING_SINK row makes the run FAIL loudly — the correct, resumable
            # exactly-once fail-direction — never a silent lost row).
            if not loop_result.interrupted:

                def _drain_and_flush() -> bool:
                    # write_pending_to_sinks consumes each successfully written
                    # pending group, so follower drains can accumulate directly
                    # into loop_ctx.pending_tokens without rewriting the
                    # leader's already-written tokens. Returns True when this
                    # pass drained+flushed follower work so the coordinator
                    # re-checks immediately without sleeping.
                    def _flush(interrupted_by_shutdown: bool) -> None:
                        self._sink_flush.flush_and_write_sinks(
                            factory,
                            run_id,
                            loop_ctx,
                            artifacts.sink_id_map,
                            artifacts.edge_map,
                            interrupted_by_shutdown=interrupted_by_shutdown,
                            on_token_written_factory=on_token_written_factory,
                            scheduler_terminalizer=run_ctx.processor,
                            check_coordination_latch=check_coordination_latch,
                            coordination_token=coordination_token,
                        )

                    return drain_late_work_to_sinks(
                        processor=loop_ctx.processor,
                        ctx=loop_ctx.ctx,
                        counters=loop_ctx.counters,
                        pending_tokens=loop_ctx.pending_tokens,
                        flush_sinks=_flush,
                    )

                _leader_follower_drain.drain_pending_sink_work(_drain_and_flush)

                if loop_ctx.ctx.run_mode is not RunMode.LIVE:
                    source_run_id = loop_ctx.ctx.replay_from
                    if source_run_id is None:
                        raise OrchestrationInvariantError("replay sink verification requires a source run")
                    if loop_ctx.ctx.call_mode_session is None:
                        raise OrchestrationInvariantError("replay/verify call session is missing at run completion")
                    verify_run_results(
                        factory,
                        source_run_id=source_run_id,
                        current_run_id=run_id,
                        mode=loop_ctx.ctx.run_mode,
                        session=loop_ctx.ctx.call_mode_session,
                    )

            # ADR-019 Phase 4: deferred cross-table invariant sweep.
            #
            # AUDIT-TRAIL DURABILITY CONTRACT:
            # 1. The run is still RUNNING here; successful terminal finalization
            #    has not executed.
            # 2. If this raises AuditIntegrityError, the exception propagates to
            #    the public run() failure ceremony, which finalizes the run as
            #    FAILED and re-raises the original exception.
            # 3. The offending token_outcomes/batch rows are evidence and are
            #    not deleted by the sweep.
            # 4. GracefulShutdownError skips this naturally because sink flush
            #    raises before this post-sink call site.
            factory.data_flow.sweep_deferred_invariants_or_crash(run_id)

            # Only the fresh leader builds live counters from scratch. A
            # resumed run already derives cumulative counters from the audit.
            for fact in factory.scheduler.reads.follower_results(run_id=run_id):
                apply_counter_increments(loop_ctx.counters, TERMINAL_PAIR_COUNTER_EFFECTS[(fact.outcome, fact.path)])

            # 5. Final progress + PROCESS phase completion — AFTER sink writes
            # so these events reflect concrete, durable results. On shutdown,
            # flush_and_write_sinks raises GracefulShutdownError before we
            # reach here — matching the pre-extraction behavior where the
            # shutdown raise prevented progress/PhaseCompleted emission.
            progress_interval = 100
            current_time = time.perf_counter()
            time_since_last_progress = current_time - loop_result.last_progress_time
            if loop_ctx.counters.rows_processed % progress_interval != 0 or time_since_last_progress >= 1.0:
                elapsed = current_time - loop_result.start_time
                self._events.emit(
                    ProgressEvent(
                        rows_processed=loop_ctx.counters.rows_processed,
                        # elspeth-5069612f3c — rows_routed split. See the
                        # earlier emitter in source_iteration.py for the full
                        # rationale; this final-progress emission must match so
                        # the last streaming snapshot before terminal events
                        # agrees with the forthcoming CompletedData payload.
                        rows_succeeded=loop_ctx.counters.rows_succeeded,
                        rows_failed=loop_ctx.counters.rows_failed,
                        rows_quarantined=loop_ctx.counters.rows_quarantined,
                        rows_sent_to_fallback=loop_ctx.counters.rows_sent_to_fallback,
                        rows_routed_success=loop_ctx.counters.rows_routed_success,
                        rows_routed_failure=loop_ctx.counters.rows_routed_failure,
                        elapsed_seconds=elapsed,
                    )
                )

            self._events.emit(PhaseCompleted(phase=PipelinePhase.PROCESS, duration_seconds=current_time - loop_result.phase_start))
        except GracefulShutdownError as exc:
            cleanup_pending_exc = exc
            raise
        except LockWaitStopped as exc:
            # The step that waited for the lock was work in hand.
            record_work_prevented(loop_ctx.processor.work_prevented)
            interrupted = interrupted_run(run_id, loop_ctx.counters)
            cleanup_pending_exc = interrupted
            raise interrupted from exc
        except (Exception, KeyboardInterrupt) as exc:
            outgoing_exc = _RunFailedWithPartialResultError(
                original_error=exc,
                partial_result=loop_ctx.counters.to_run_result(run_id, status=RunStatus.FAILED),
            )
            cleanup_pending_exc = outgoing_exc if isinstance(exc, Exception) else exc
            raise outgoing_exc from exc
        except BaseException as exc:
            cleanup_pending_exc = exc
            raise

        finally:
            cleanup_plugins(
                config, run_ctx.ctx, include_source=True, pending_exc=cleanup_pending_exc, started_transforms=run_ctx.transforms
            )

        return loop_ctx.counters.to_run_result(run_id, status=RunStatus.RUNNING)


# §D step-3 convergence valve: each iteration adopts every intake-pending
# barrier row and force-resolves every flushable barrier, so legal pipelines
# converge in a handful of rounds (one per barrier "layer" in the DAG). The
# bound used at runtime is PipelineConfig.escalation_fixpoint_bound, derived
# per build from the real bound-region nesting depth by
# elspeth.core.dag.bound_regions.derive_escalation_fixpoint_bound (spec
# §6.3; that docstring also carries the superseded-constant history) — no
# bare constant lives here, since one would collide with an override-deep
# unwind.


def drain_late_work_to_sinks(
    *,
    processor: LateWorkDrainPort,
    ctx: PluginContext,
    counters: ExecutionCounters,
    pending_tokens: PendingTokenMap,
    flush_sinks: Callable[[bool], None],
) -> bool:
    """Drain work that arrived after the final source flush and hand it to the sinks.

    Returns whether the pass did anything. ``flush_sinks`` receives whether a
    stop kept work from running: a drain that handed a claim back returns no
    results, and the sink handoff must still run so the run ends interrupted.
    """
    late_results = processor.drain_scheduled_work(ctx)
    work_prevented = work_was_prevented(processor.work_prevented)
    if not late_results and not work_prevented:
        return False
    accumulate_row_outcomes(late_results, counters, pending_tokens)
    flush_sinks(work_prevented)
    return True


def _record_cut_end_of_input_pass(processor: EndOfInputBarrierProcessorPort) -> None:
    """Record that a stop cut the end-of-input pass while the run still owed work.

    The run's own durable state decides: waiting rows, barrier holds,
    aggregation buffers, group losses no closer has answered, groups with no
    members awaiting a verdict, and parked group failures whose enclosing
    member has no loss yet. A pipeline that merely has a collector owes
    nothing by that fact alone.
    """
    if processor.owed_barrier_work().any:
        record_work_prevented(processor.work_prevented)


def run_end_of_input_barrier_flush(
    *,
    peer_drain: LeaderFollowerDrain | None = None,
    config: PipelineConfig,
    processor: EndOfInputBarrierProcessorPort,
    ctx: PluginContext,
    counters: ExecutionCounters,
    pending_tokens: PendingTokenMap,
    coalesce_executor: CoalesceExecutor | None,
    coalesce_node_map: Mapping[CoalesceName, NodeID],
    check_coordination_latch: Callable[[], None] | None,
) -> None:
    """End-of-input barrier resolution per ADR-030 §D steps 2-3 (slice 3).

    Step 2 — journal quiescence gate: the EOF flush may run ONLY when the
    journal shows zero READY rows and zero LEASED rows (excluding
    resume-recovered pending sinks, which legitimately stay LEASED until the
    later sink write) — otherwise a still-in-flight work item could deposit a
    barrier arrival AFTER the "final" batch flushed, silently splitting it.
    A peer may still own an earlier claim or take a continuation emitted by
    this flush. Wait until no peer holds one, however long its calls take, and
    repeat intake before forcing any subsequent barrier.

    Step 3 — loop ``{ journal-first intake -> trigger evaluation
    (END_OF_SOURCE) -> flush }`` until no BLOCKED barrier holds remain and
    no group failure is still owed to its enclosing closer: a flush output
    can itself block at a downstream barrier (passthrough members feeding a
    coalesce, coalesce merges feeding an aggregation), so one pass is not
    exhaustive. While a failure is owed, the round runs its intake and skips
    the forced coalesce and row_union flush. Late-branch rejections are
    journal-released INSIDE the loop by the intake's §E.3a arm. In a solo
    drain (N=1), intake makes progress by consuming eligible owed work:
    replaying losses and resolving settled failure notes. A loss staged in
    one pass can be replayed in a later pass. ``escalation_fixpoint_bound``
    caps the number of rounds, and exhausting it raises an invariant error.
    """
    row_union_executor = processor.row_union_executor
    collector_executor = processor.collector_executor
    has_barriers = bool(config.aggregation_settings) or any(
        executor is not None for executor in (coalesce_executor, row_union_executor, collector_executor)
    )
    if not has_barriers and peer_drain is None:
        return
    if user_stop_requested(ctx.shutdown_event, check_coordination_latch=check_coordination_latch):
        _record_cut_end_of_input_pass(processor)
        return

    unquiesced = processor.count_unquiesced_scheduler_work()
    if unquiesced and peer_drain is None:
        summary = "; ".join(processor.summarize_unquiesced_scheduler_work()) or "<unknown>"
        raise OrchestrationInvariantError(
            f"End-of-input barrier flush refused for run '{processor.run_id}': {unquiesced} journal work "
            "item(s) could still deposit new barrier arrivals (ADR-030 §D step 2 requires zero READY and "
            "zero non-pending-sink LEASED rows before the final flush). At N=1 the drain returns quiesced; "
            f"unquiesced work: {summary}."
        )

    # A quiescent journal stays quiescent until a drain can publish more
    # claims. Snapshot only after the initial, unconditional journal check
    # so inherited work and claims outside the local pending map count too.
    generation = processor.scheduler_drain_generation if peer_drain is not None else None

    def drain_ran() -> bool:
        return generation is not None and generation != processor.scheduler_drain_generation

    flush_iteration_bound = config.escalation_fixpoint_bound
    coalesce_nodes = dict(coalesce_node_map)
    for _ in range(flush_iteration_bound):
        if user_stop_requested(ctx.shutdown_event, check_coordination_latch=check_coordination_latch):
            _record_cut_end_of_input_pass(processor)
            return
        if drain_ran():
            generation = processor.scheduler_drain_generation
            unquiesced = processor.count_unquiesced_scheduler_work()
        if unquiesced and peer_drain is not None:
            peer_drain.wait_for_peer_leases()
            unquiesced = processor.count_unquiesced_scheduler_work()
            if unquiesced:
                # A peer can leave READY children or be reaped to READY.
                # Recheck the journal before forcing any barrier.
                accumulate_row_outcomes(processor.drain_ready_continuations(ctx), counters, pending_tokens)
                continue
        if peer_drain is not None and peer_drain.take_back_rows_of_departed_workers():
            # Processed by the next round, before any barrier is forced.
            unquiesced = processor.count_unquiesced_scheduler_work()
            continue
        if not has_barriers:
            return
        # §E.2 intake: adopt anything deposited by the final drains (and, on
        # the takeover path, inherited intake-pending rows), release late
        # arrivals (§E.3a), replay durable branch losses (§E.5) — all before
        # the END_OF_SOURCE trigger evaluation below.
        intake_results = processor.run_barrier_intake(ctx)
        accumulate_row_outcomes(intake_results, counters, pending_tokens)
        if user_stop_requested(ctx.shutdown_event, check_coordination_latch=check_coordination_latch):
            _record_cut_end_of_input_pass(processor)
            return

        if drain_ran():
            continue
        if config.aggregation_settings:
            flush_result = flush_remaining_aggregation_buffers(
                config=config,
                processor=processor,
                ctx=ctx,
                pending_tokens=pending_tokens,
                check_coordination_latch=check_coordination_latch,
            )
            counters.accumulate_flush_result(flush_result)
            if user_stop_requested(ctx.shutdown_event, check_coordination_latch=check_coordination_latch):
                _record_cut_end_of_input_pass(processor)
                return
            if drain_ran():
                # A release can suspend a multi-node sweep pending intake.
                # Enforce empty buffers on the next uninterrupted sweep.
                continue

            # TERMINAL GUARANTEE: After end-of-source flush, all aggregation
            # buffers must be empty. Any remaining tokens would be silently
            # lost — never reaching a terminal state in the audit trail.
            for agg_node_id_str in config.aggregation_settings:
                remaining = processor.get_aggregation_buffer_count(NodeID(agg_node_id_str))
                if remaining > 0:
                    raise OrchestrationInvariantError(
                        f"Aggregation buffer for node '{agg_node_id_str}' still has "
                        f"{remaining} tokens after end-of-source flush. "
                        f"These tokens would never reach a terminal state."
                    )

        # Defer forced closes while escalation is owed. Intake replays losses
        # before staging new ones, so a newly staged loss can be replayed on
        # a later pass. Forcing the enclosing group first can give it an
        # incomplete verdict before it accounts for the lost member.
        if processor.owes_escalation():
            continue

        if coalesce_executor is not None:
            flush_coalesce_pending(
                coalesce_executor=coalesce_executor,
                coalesce_node_map=coalesce_nodes,
                processor=processor,
                ctx=ctx,
                counters=counters,
                pending_tokens=pending_tokens,
            )
            if user_stop_requested(ctx.shutdown_event, check_coordination_latch=check_coordination_latch):
                _record_cut_end_of_input_pass(processor)
                return

        if drain_ran():
            continue
        if row_union_executor is not None:
            flush_row_union_pending(
                row_union_executor=row_union_executor,
                processor=processor,
                ctx=ctx,
                counters=counters,
            )
            if user_stop_requested(ctx.shutdown_event, check_coordination_latch=check_coordination_latch):
                _record_cut_end_of_input_pass(processor)
                return

        if drain_ran():
            continue
        # No collector flush arm, by design (spec §5): a collector closes on
        # end_of_group only — it has no timeout and nothing to force at EOF.
        # Every buffered member holds a BLOCKED row, so an unsettled group
        # keeps has_blocked_barrier_work() true and the loop alive until its
        # roster settles through intake (arrival or loss replay); a group
        # that never settles is the non-convergence below, named as such.
        if not processor.has_blocked_barrier_work():
            if collector_executor is not None:
                # An EOF aggregation flush can emit a zero-member scope after
                # this round's first intake. No child has a BLOCKED row, so
                # the ordinary loop predicate cannot detect that pending
                # group. One final intake discovers its durable opener record
                # before terminal run accounting, including on resume.
                intake_results = processor.run_barrier_intake(ctx)
                accumulate_row_outcomes(intake_results, counters, pending_tokens)
            # The flush above can itself fail a group whose verdict still has
            # to reach an enclosing closer; the next round's intake carries it.
            if not drain_ran() and not processor.has_blocked_barrier_work() and not processor.owes_escalation():
                return

    collector_detail = ""
    if collector_executor is not None:
        collector_detail = f" Collector members still buffered in memory: {collector_executor.buffered_member_count()}."
    raise OrchestrationInvariantError(
        f"End-of-input barrier flush for run '{processor.run_id}' did not converge within "
        f"{flush_iteration_bound} intake/flush rounds; durable BLOCKED barrier holds or group failures not yet "
        "carried to their enclosing closer remain. "
        f"Possible barrier cycle or a flush that re-deposits its own inputs.{collector_detail}"
    )
