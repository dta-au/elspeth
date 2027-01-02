"""SourceIterationDriver: source iteration and row-loop coordinator.

Extracted from Orchestrator (core.py); this driver coordinates the source
loading, per-row dispatch, and post-loop finalization phases of a pipeline
run. Two focused concerns live in collaborators the driver delegates to:

- ``QuarantineRouter`` (``quarantine_router.py``) — routes a validation-failed
  source row directly to its configured sink.
- ``SourceLifecycleRecorder`` (``source_lifecycle_recorder.py``) — records the
  source field-resolution mapping and run_source lifecycle evidence.

Idle-timeout aggregation/coalesce flushing runs on an ``IdleTimeoutPump``
(``idle_timeout_pump.py``); the driver binds the run-scoped flush closure into
it. The driver keeps the main row loop, progress emission, source-scoped
context restoration, and end-of-input finalization.

Dependencies held by this driver:
- ``_events``: EventBusProtocol for emitting progress and phase lifecycle events
- ``_span_factory``: SpanFactory for source-load spans
- ``_ceremony``: RunCeremony for telemetry and phase-error emission
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from elspeth.contracts import RunMode, SourceRow
from elspeth.contracts.cli import ProgressEvent
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.events import (
    PhaseAction,
    PhaseChanged,
    PhaseCompleted,
    PhaseStarted,
    PipelinePhase,
)
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.source_cancellation import SourceShutdownRequested
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.contracts.types import CoalesceName, NodeID
from elspeth.core.landscape.execution.operation_payloads import SOURCE_SNAPSHOT_VERSION
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.core.operations import track_operation
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.admission import (
    AdmissionPermit,
    WorkAdmissionRefused,
    admit_work,
    advance_source,
    record_work_prevented,
    shutdown_requested,
    uncapped_calls,
    work_was_prevented,
)
from elspeth.engine.orchestrator.aggregation import check_aggregation_timeouts
from elspeth.engine.orchestrator.ceremony import RunCeremony
from elspeth.engine.orchestrator.idle_timeout_pump import IdleTimeoutPump
from elspeth.engine.orchestrator.landscape_registration import record_schema_contract
from elspeth.engine.orchestrator.leader_drain import run_end_of_input_barrier_flush
from elspeth.engine.orchestrator.outcomes import (
    accumulate_row_outcomes,
    handle_coalesce_timeouts,
    handle_row_union_timeouts,
)
from elspeth.engine.orchestrator.quarantine_router import QuarantineRouter
from elspeth.engine.orchestrator.run_state import AggNodeEntry, LoopContext, LoopResult
from elspeth.engine.orchestrator.source_lifecycle_recorder import SourceLifecycleRecorder, SourceReadProgress
from elspeth.engine.orchestrator.source_read_verification import source_load_input_data
from elspeth.engine.orchestrator.source_replay import AuditedSource, replay_source_rows
from elspeth.engine.orchestrator.source_snapshot import (
    SOURCE_SNAPSHOT_MAX_BYTES,
    capture_source_snapshot_rows,
    decode_source_snapshot,
    encode_source_snapshot,
)
from elspeth.engine.orchestrator.source_stream import SourceEnd, managed_source_rows, rows_then_end
from elspeth.engine.orchestrator.types import (
    ExecutionCounters,
    PipelineConfig,
)
from elspeth.engine.row_union_executor import RowUnionExecutor
from elspeth.engine.spans import SpanFactory

if TYPE_CHECKING:
    from elspeth.contracts import SourceProtocol
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.core.events import EventBusProtocol


def _advance_for_context(ctx: PluginContext, source_iterator: Iterator[SourceRow]) -> SourceRow:
    permit = admit_work(ctx.shutdown_event)
    if permit is None:
        raise WorkAdmissionRefused("shutdown requested before source advance")
    with uncapped_calls():
        return advance_source(permit, source_iterator)


class SourceIterationDriver:
    """Coordinate the source-iteration / row-loop cluster of an Orchestrator run.

    Owns source loading, the per-row dispatch loop, progress emission, and
    post-loop finalization. Quarantine routing and source lifecycle/field
    recording are delegated to the ``QuarantineRouter`` and
    ``SourceLifecycleRecorder`` collaborators built in ``__init__``.
    """

    _PROGRESS_ROW_INTERVAL = 100
    _PROGRESS_TIME_INTERVAL = 5.0  # seconds
    _SOURCE_IDLE_POLL_INTERVAL_SECONDS = 0.01

    def __init__(
        self,
        *,
        events: EventBusProtocol,
        span_factory: SpanFactory,
        ceremony: RunCeremony,
        source_progress: SourceReadProgress | None = None,
    ) -> None:
        self._events = events
        self._span_factory = span_factory
        self._ceremony = ceremony
        self._quarantine_router = QuarantineRouter(ceremony=ceremony)
        self._lifecycle_recorder = SourceLifecycleRecorder(ceremony=ceremony, progress=source_progress)

    def restore_source_iteration_context(
        self,
        ctx: PluginContext,
        *,
        source_id: NodeID,
        source_operation_id: str | None,
    ) -> None:
        """Restore source-scoped context before source generator code resumes.

        Source plugins run partly in `load(ctx)` setup and partly on each
        generator `next()` call. Transform execution mutates the shared
        PluginContext with transform-scoped node/state identity, so we must
        restore the source identity before the next generator step or any
        source-side validation/error recording will be misattributed.
        """
        ctx.node_id = source_id
        ctx.operation_id = source_operation_id

    def _requires_idle_aggregation_polling(
        self,
        config: PipelineConfig,
        *,
        row_union_executor: RowUnionExecutor | None = None,
    ) -> bool:
        """Return True when the pipeline has time-sensitive buffered work."""
        has_aggregation_timeout = any(
            settings.trigger.has_timeout or settings.trigger.has_condition for settings in config.aggregation_settings.values()
        )
        has_coalesce_timeout = any(settings.timeout_seconds is not None for settings in config.coalesce_settings)
        has_row_union_timeout = row_union_executor is not None and row_union_executor.has_timeout_configured() is True
        return has_aggregation_timeout or has_coalesce_timeout or has_row_union_timeout

    def _idle_timeout_context(self, source_ctx: PluginContext) -> PluginContext:
        """Create an isolated context for idle timeout work.

        Source generators keep executing on the orchestrator/source thread
        while idle timeout checks run in a helper thread. The timeout path
        must therefore never clear or overwrite the source context's
        node/operation identity.
        """
        return PluginContext(
            run_id=source_ctx.run_id,
            config=source_ctx.config,
            run_mode=source_ctx.run_mode,
            replay_from=source_ctx.replay_from,
            call_mode_session=source_ctx.call_mode_session,
            audited_sources=source_ctx.audited_sources,
            verified_sources=source_ctx.verified_sources,
            landscape=source_ctx.landscape,
            payload_store=source_ctx.payload_store,
            rate_limit_registry=source_ctx.rate_limit_registry,
            concurrency_config=source_ctx.concurrency_config,
            retry_config=source_ctx.retry_config,
            shutdown_event=source_ctx.shutdown_event,
            llm_call_governance=source_ctx.llm_call_governance,
            contract=source_ctx.contract,
            telemetry_emit=source_ctx.telemetry_emit,
            coordination_token=source_ctx.coordination_token,
        )

    def _process_idle_timeout_flushes(
        self,
        loop_ctx: LoopContext,
        *,
        agg_transform_lookup: Mapping[str, AggNodeEntry],
        coalesce_node_map: Mapping[CoalesceName, NodeID],
    ) -> None:
        """Flush time-sensitive aggregation/coalesce state while no source row is ready."""
        ctx = self._idle_timeout_context(loop_ctx.ctx)
        # Match the existing pre-row timeout path: a source item has not been
        # handed to transforms, so transform state should be established by the
        # transform executor instead of inheriting the source operation id.
        ctx.operation_id = None
        timeout_result = check_aggregation_timeouts(
            config=loop_ctx.config,
            processor=loop_ctx.processor,
            ctx=ctx,
            pending_tokens=loop_ctx.pending_tokens,
            agg_transform_lookup=agg_transform_lookup,
            # A stop only ends this pass early and decides nothing. The loop
            # asks the caller before it acts on the stop.
            check_coordination_latch=None,
        )
        loop_ctx.counters.accumulate_flush_result(timeout_result)

        if loop_ctx.coalesce_executor is not None:
            handle_coalesce_timeouts(
                coalesce_executor=loop_ctx.coalesce_executor,
                coalesce_node_map=coalesce_node_map,
                processor=loop_ctx.processor,
                ctx=ctx,
                counters=loop_ctx.counters,
                pending_tokens=loop_ctx.pending_tokens,
            )

        row_union_executor = loop_ctx.processor.row_union_executor
        if row_union_executor is not None:
            handle_row_union_timeouts(
                row_union_executor=row_union_executor,
                processor=loop_ctx.processor,
                ctx=ctx,
                counters=loop_ctx.counters,
            )

    def _build_idle_timeout_pump(
        self,
        loop_ctx: LoopContext,
        *,
        agg_transform_lookup: Mapping[str, AggNodeEntry],
        coalesce_node_map: Mapping[CoalesceName, NodeID],
    ) -> IdleTimeoutPump:
        """Bind the idle-flush closure for this run/source into a pump.

        The poll interval is read at build time (inside the run / delegate
        call), NOT at import time, so per-instance overrides of
        ``_SOURCE_IDLE_POLL_INTERVAL_SECONDS`` in tests are honoured.
        """

        def flush_idle_timeouts() -> None:
            self._process_idle_timeout_flushes(
                loop_ctx,
                agg_transform_lookup=agg_transform_lookup,
                coalesce_node_map=coalesce_node_map,
            )

        return IdleTimeoutPump(
            flush=flush_idle_timeouts,
            poll_interval=self._SOURCE_IDLE_POLL_INTERVAL_SECONDS,
        )

    def _next_source_item_with_idle_timeout_flushes(
        self,
        source_iterator: Iterator[SourceRow],
        loop_ctx: LoopContext,
        *,
        agg_transform_lookup: Mapping[str, AggNodeEntry],
        coalesce_node_map: Mapping[CoalesceName, NodeID],
        source_id: NodeID,
        source_operation_id: str | None,
        permit: AdmissionPermit,
        pump: IdleTimeoutPump | None = None,
    ) -> SourceRow:
        """Fetch the next source row while periodically flushing idle timeouts.

        ``permit`` is the caller's admission for this one advance: the caller
        owns the shutdown and authority check, this method only spends it.

        SourceProtocol lifecycle and iterator advancement stay on this caller
        thread. Only timeout/coalesce maintenance runs on the pump's persistent
        worker thread while the caller is blocked inside
        ``next(source_iterator)``; the pump's end-of-fetch park handshake
        serializes those flushes against this thread before it touches loop
        state again (see ``idle_timeout_pump.py`` for the invariants).

        ``pump`` is the run-scoped ``IdleTimeoutPump`` started by
        ``run_main_processing_loop``. When ``None`` (direct calls), a one-shot
        pump is built, started, and stopped around this single fetch —
        behaviourally identical to the historical thread-per-fetch poller.
        """
        self.restore_source_iteration_context(
            loop_ctx.ctx,
            source_id=source_id,
            source_operation_id=source_operation_id,
        )

        source_row: SourceRow | None
        if pump is not None:
            source_row = pump.fetch(lambda: advance_source(permit, source_iterator))
        else:
            one_shot = self._build_idle_timeout_pump(
                loop_ctx,
                agg_transform_lookup=agg_transform_lookup,
                coalesce_node_map=coalesce_node_map,
            )
            try:
                one_shot.start()
                source_row = one_shot.fetch(lambda: advance_source(permit, source_iterator))
            finally:
                one_shot.stop()

        if source_row is None:
            raise OrchestrationInvariantError("Source iterator returned no row, no StopIteration, and no exception.")
        return source_row

    def maybe_emit_progress(
        self,
        counters: ExecutionCounters,
        start_time: float,
        last_progress_time: float,
    ) -> float:
        """Emit a ProgressEvent if row count or time threshold is met.

        Hybrid timing: emit on first row, every 100 rows, or every 5 seconds.
        Used in both quarantine and valid-row paths.

        Returns:
            Updated last_progress_time (unchanged if no emission).
        """
        progress_interval = self._PROGRESS_ROW_INTERVAL
        progress_time_interval = self._PROGRESS_TIME_INTERVAL
        current_time = time.perf_counter()
        time_since_last_progress = current_time - last_progress_time
        should_emit = (
            counters.rows_processed == 1  # First row - immediate feedback
            or counters.rows_processed % progress_interval == 0  # Every N rows
            or time_since_last_progress >= progress_time_interval  # Every M seconds
        )
        if should_emit:
            elapsed = current_time - start_time
            self._events.emit(
                ProgressEvent(
                    rows_processed=counters.rows_processed,
                    # elspeth-5069612f3c — rows_routed split. Each terminal
                    # bucket is emitted on its own field so downstream
                    # consumers (web ProgressData → SSE → frontend, CLI
                    # progress formatter) can mirror the terminal-state
                    # taxonomy. The pre-split fold (rows_succeeded +=
                    # rows_routed_success) silently conflated MOVE-routed
                    # rows into rows_succeeded and dropped DIVERT entirely,
                    # leaving the in-flight signal incompatible with the
                    # terminal Pydantic schemas (CompletedData, etc.).
                    rows_succeeded=counters.rows_succeeded,
                    rows_failed=counters.rows_failed,
                    rows_quarantined=counters.rows_quarantined,
                    rows_sent_to_fallback=counters.rows_sent_to_fallback,
                    rows_routed_success=counters.rows_routed_success,
                    rows_routed_failure=counters.rows_routed_failure,
                    elapsed_seconds=elapsed,
                )
            )
            return current_time
        return last_progress_time

    def finalize_source_iteration(
        self,
        loop_ctx: LoopContext,
        factory: RecorderFactory,
        source_id: NodeID,
        active_source_name: str,
        source_operation_id: str | None,
        recorded_field_resolution: tuple[Mapping[str, str], str | None] | None,
        schema_contract_recorded: bool,
        *,
        source_end: SourceEnd | None,
        interrupted_by_shutdown: bool,
        flush_end_of_input: bool,
        active_source: SourceProtocol,
        audited_source: AuditedSource | None = None,
        coordination_token: CoordinationToken,
        check_coordination_latch: Callable[[], None] | None,
    ) -> None:
        """Post-loop work after source iteration completes or is interrupted.

        Restores operation_id and records source-local deferred field resolution
        / schema contract. Aggregation and coalesce flushes are run-global
        end-of-input work: in multi-source runs they must execute only after the
        last source is exhausted, not after each individual source.

        ``source_end`` is how the source ended its iteration; None if it did not
        end. An end before the end of the input differs only in what is
        recorded: the rows that were read are processed and written either way.

        On graceful shutdown we intentionally skip end-of-source flushes. A
        shutdown starts no further operation; it must not synthesize
        END_OF_SOURCE aggregation outputs or force pending coalesces to resolve.
        """
        config = loop_ctx.config
        ctx = loop_ctx.ctx
        processor = loop_ctx.processor
        counters = loop_ctx.counters
        pending_tokens = loop_ctx.pending_tokens
        coalesce_executor = loop_ctx.coalesce_executor
        coalesce_node_map = loop_ctx.coalesce_node_map

        # A shutdown break can skip the end-of-iteration restore. Attribute
        # deferred source metadata to the source. Transforms invoked by an
        # EOF flush record their own calls under their node states.
        self.restore_source_iteration_context(
            ctx,
            source_id=source_id,
            source_operation_id=source_operation_id,
        )

        # Record deferred source metadata before EOF engine work. A crash in
        # aggregation/coalesce flushing after StopIteration must be resumable as
        # source-exhausted engine work, not indistinguishable from mid-source
        # interruption.
        #
        # Unconditional re-record (elspeth-fb108a77c9): sparse sources extend
        # the field-resolution union on later rows, so the first-row write is
        # provisional; the overwrite UPDATE here lands the final union — also
        # on shutdown interruption (the audit reflects fields observed up to
        # that point). Skipped internally when the mapping is unchanged, so
        # fixed-header sources see no second write or telemetry event.
        self._lifecycle_recorder.record_field_resolution(
            factory,
            active_source=active_source,
            audited_source=audited_source,
            previously_recorded=recorded_field_resolution,
            coordination_token=coordination_token,
        )

        if not schema_contract_recorded:
            self._record_source_contract(factory, source_id, ctx, active_source, audited_source, coordination_token)

        if source_end is not None and not interrupted_by_shutdown:
            self._lifecycle_recorder.record_source_end(
                factory,
                source_id,
                active_source_name,
                active_source,
                source_end,
                audited_source=audited_source,
                coordination_token=coordination_token,
            )

        if not interrupted_by_shutdown and flush_end_of_input:
            # CRITICAL: Flush remaining barriers only at true end-of-input.
            # Multi-source runs may feed shared downstream queues, aggregations,
            # and coalesce barriers. Per-source completion is not a global EOF.
            # A graceful shutdown is resumable and must preserve buffered state
            # instead of forcing an END_OF_SOURCE flush.
            #
            # ADR-030 §D steps 2-3 (slice 3): the flush is gated on journal
            # quiescence and runs as an intake -> trigger evaluation -> flush
            # loop until no BLOCKED barrier holds or owed escalations remain.
            # NOTE: Aggregation-flushed tokens are NOT checkpointed here.
            # They go into pending_tokens and are checkpointed only after
            # SinkExecutor.write() achieves sink durability, via the
            # checkpoint_after_sink callback. Coalesce flushing happens only
            # when all configured sources are exhausted — per-source flushing
            # would resolve shared barriers before later source roots have had
            # a chance to contribute.
            run_end_of_input_barrier_flush(
                peer_drain=loop_ctx.peer_drain,
                config=config,
                processor=processor,
                ctx=ctx,
                counters=counters,
                pending_tokens=pending_tokens,
                coalesce_executor=coalesce_executor,
                coalesce_node_map=coalesce_node_map,
                check_coordination_latch=check_coordination_latch,
            )

    def load_source_with_events(
        self,
        run_id: str,
        ctx: PluginContext,
        *,
        active_source: SourceProtocol,
        source_rows: Iterator[SourceRow] | None = None,
    ) -> Iterator[SourceRow]:
        """Execute SOURCE phase: emit lifecycle events, load source, handle errors.

        Source iteration is lazy so the caller can wrap the first ``next()``
        in idle-timeout polling. Errors during load() (file not found, auth
        failure) are emitted as PhaseError before re-raising.
        """

        def _source_iter() -> Iterator[SourceRow]:
            phase_start = time.perf_counter()
            self._events.emit(PhaseStarted(phase=PipelinePhase.SOURCE, action=PhaseAction.INITIALIZING, target=active_source.name))
            self._ceremony.emit_telemetry(
                PhaseChanged(
                    timestamp=datetime.now(UTC),
                    run_id=run_id,
                    phase=PipelinePhase.SOURCE,
                    action=PhaseAction.INITIALIZING,
                )
            )

            with ExitStack() as resources:
                try:
                    with uncapped_calls():
                        source_iterator = resources.enter_context(
                            managed_source_rows(iter(active_source.load(ctx)) if source_rows is None else source_rows)
                        )
                    try:
                        first_row = _advance_for_context(ctx, source_iterator)
                    except StopIteration:
                        self._events.emit(PhaseCompleted(phase=PipelinePhase.SOURCE, duration_seconds=time.perf_counter() - phase_start))
                        return
                    except SourceNotReadToEndError:
                        # The source stopped without a row. That is an end the
                        # row loop records, not a failure to load.
                        self._events.emit(PhaseCompleted(phase=PipelinePhase.SOURCE, duration_seconds=time.perf_counter() - phase_start))
                        raise
                except (WorkAdmissionRefused, SourceShutdownRequested, SourceNotReadToEndError):
                    # Neither a cooperative stop nor an early end is a source load failure.
                    raise
                except Exception as e:
                    self._ceremony.emit_phase_error(PipelinePhase.SOURCE, e, target=active_source.name)
                    raise

                self._events.emit(PhaseCompleted(phase=PipelinePhase.SOURCE, duration_seconds=time.perf_counter() - phase_start))
                yield first_row
                while True:
                    try:
                        row = _advance_for_context(ctx, source_iterator)
                    except StopIteration:
                        return
                    yield row

        return _source_iter()

    @staticmethod
    def _record_source_contract(
        factory: RecorderFactory,
        source_id: NodeID,
        ctx: PluginContext,
        active_source: SourceProtocol,
        audited_source: AuditedSource | None,
        coordination_token: CoordinationToken,
    ) -> bool:
        if audited_source is None:
            return record_schema_contract(factory, source_id, ctx, active_source=active_source, coordination_token=coordination_token)
        contract = audited_source.schema_contract
        if contract is None:
            return False
        factory.run_lifecycle.update_run_source_contract(
            source_node_id=source_id, schema_contract=contract, coordination_token=coordination_token
        )
        factory.data_flow.update_node_output_contract(source_id, contract, member_token=coordination_token.membership)
        ctx.contract = contract
        return True

    def run_main_processing_loop(
        self,
        loop_ctx: LoopContext,
        factory: RecorderFactory,
        run_id: str,
        source_id: NodeID,
        edge_map: Mapping[tuple[NodeID, str], str],
        *,
        active_source_name: str,
        active_source: SourceProtocol,
        shutdown_event: threading.Event | None = None,
        flush_end_of_input: bool = True,
        check_coordination_latch: Callable[[], None] | None,
        coordination_token: CoordinationToken,
    ) -> LoopResult:
        """Run the main processing loop: source iteration, quarantine, transform, flush.

        Owns the track_operation(source_load) context — everything inside executes
        within source_load operation attribution. Sink writes happen OUTSIDE this
        method in _flush_and_write_sinks() (separate track_operation per sink).

        Final progress emission and PhaseCompleted(PROCESS) are emitted by the
        caller AFTER sink writes, using the timing state in LoopResult.

        Parameters
        ----------
        check_coordination_latch:
            Optional zero-argument callable that raises
            :class:`~elspeth.contracts.errors.RunWorkerEvictedError` if the
            heartbeat thread has detected seat deposition or registry eviction.
            Called before source advances, throughout finite snapshot capture,
            at exhaustion, and after row processing, before shutdown checks. Pass
            ``RunHeartbeatThread.check_and_raise`` here.  ``None`` (the
            default) disables latch polling (e.g. non-coordinated single-shot
            runs or tests that do not start a heartbeat thread).
        """

        # Destructure loop_ctx for local access
        config = loop_ctx.config
        ctx = loop_ctx.ctx
        processor = loop_ctx.processor
        counters = loop_ctx.counters
        pending_tokens = loop_ctx.pending_tokens
        coalesce_executor = loop_ctx.coalesce_executor
        coalesce_node_map = loop_ctx.coalesce_node_map
        agg_transform_lookup = loop_ctx.agg_transform_lookup
        row_union_executor = processor.row_union_executor

        # This loop's own shutdown_event and latch are the one authority for
        # every source advance it makes; the context carries the same event to
        # code that is handed nothing else.
        def source_shutdown_requested() -> bool:
            if check_coordination_latch is not None:
                check_coordination_latch()
            return shutdown_requested(shutdown_event)

        def admit_source_advance() -> AdmissionPermit:
            permit = admit_work(shutdown_event, check_coordination_latch=check_coordination_latch)
            if permit is None:
                raise WorkAdmissionRefused("shutdown requested before source advance")
            return permit

        def check_snapshot_advance() -> None:
            if source_shutdown_requested():
                raise WorkAdmissionRefused("shutdown requested during source snapshot capture")

        audited_source: AuditedSource | None = None
        source_rows: Iterator[SourceRow] | None = None
        if ctx.run_mode in (RunMode.REPLAY, RunMode.VERIFY):
            if ctx.replay_from is None:
                raise OrchestrationInvariantError(f"{ctx.run_mode.value} source iteration requires replay_from")
            if ctx.audited_sources is None:
                raise OrchestrationInvariantError(f"{ctx.run_mode.value} source iteration has no admitted source snapshot")
            if active_source_name not in ctx.audited_sources:
                raise OrchestrationInvariantError(f"{ctx.run_mode.value} source {active_source_name!r} has no audited source evidence")
            candidate = ctx.audited_sources[active_source_name]
            if type(candidate) is not AuditedSource:
                raise OrchestrationInvariantError(f"{ctx.run_mode.value} source {active_source_name!r} has no audited source evidence")
            audited_source = candidate
            if ctx.run_mode is RunMode.REPLAY:
                source_rows = replay_source_rows(audited_source, ctx)
            else:
                if ctx.verified_sources is None or active_source_name not in ctx.verified_sources:
                    raise OrchestrationInvariantError(f"Verify source {active_source_name!r} has no completely verified live snapshot")
                # The live read was compared with the audited one, its end included.
                source_rows = rows_then_end(ctx.verified_sources[active_source_name])

        materialized_source = ctx.run_mode is RunMode.LIVE and active_source.config.get("snapshot_for_resume") is True
        if materialized_source:
            snapshot_store = factory.payload_store
            plugin_store = ctx.payload_store
            if snapshot_store is None or plugin_store is None:
                raise OrchestrationInvariantError("Finite source snapshot requires a payload store")
            if (plugin_store.run if isinstance(plugin_store, PluginPayloadStore) else plugin_store) is not snapshot_store:
                raise OrchestrationInvariantError("Source snapshot and operation must use the same payload store")
            # Complete the finite source and seal its exact emissions before any
            # downstream transform can dispatch an effect. The completed
            # source_load operation owns the content-addressed snapshot ref.
            self.restore_source_iteration_context(ctx, source_id=source_id, source_operation_id=None)
            self._lifecycle_recorder.record_run_source_lifecycle(
                factory,
                source_id,
                active_source_name,
                active_source,
                RunSourceLifecycleState.LOADING,
                coordination_token=coordination_token,
            )
            try:
                with (
                    self._span_factory.source_span(active_source.name, run_id=run_id),
                    track_operation(
                        recorder=factory.execution,
                        run_id=run_id,
                        node_id=source_id,
                        operation_type="source_load",
                        ctx=ctx,
                        input_data=dict(source_load_input_data(active_source)),
                    ) as snapshot_operation,
                    managed_source_rows(self.load_source_with_events(run_id, ctx, active_source=active_source)) as snapshot_stream,
                ):
                    content = encode_source_snapshot(
                        capture_source_snapshot_rows(
                            snapshot_stream,
                            ctx,
                            check_advance=check_snapshot_advance,
                        ),
                        source_name=active_source_name,
                        max_bytes=SOURCE_SNAPSHOT_MAX_BYTES,
                    )
                    check_snapshot_advance()
                    # The child must be sealed while this operation is open.
                    # Its metadata and dependency edge then commit together
                    # when track_operation exits, before the first row.
                    if isinstance(snapshot_store, RunPayloadStore):
                        snapshot_store = snapshot_store.for_operation(snapshot_operation.operation.operation_id)
                    snapshot_ref = hashlib.sha256(content).hexdigest()
                    if snapshot_store.store(content) != snapshot_ref:
                        raise OrchestrationInvariantError("Source snapshot store returned a different content hash")
                    snapshot_operation.output_data = {
                        "source_snapshot_ref": snapshot_ref,
                        "source_snapshot_version": SOURCE_SNAPSHOT_VERSION,
                    }
            except (WorkAdmissionRefused, SourceShutdownRequested):
                # A stopped iterator must not look like EOF to the encoder.
                # The failed operation has closed and restored attribution;
                # retain incompleteness and use the normal leader sink handoff.
                self._lifecycle_recorder.record_run_source_lifecycle(
                    factory,
                    source_id,
                    active_source_name,
                    active_source,
                    RunSourceLifecycleState.INTERRUPTED,
                    coordination_token=coordination_token,
                )
                # The source was not read to its end: its remaining rows are
                # work the stop prevented.
                record_work_prevented(processor.work_prevented)
                stopped_at = time.perf_counter()
                return LoopResult(
                    interrupted=work_was_prevented(processor.work_prevented),
                    start_time=stopped_at,
                    phase_start=stopped_at,
                    last_progress_time=stopped_at,
                )
            snapshot = decode_source_snapshot(content, source_name=active_source_name)
            source_rows = rows_then_end(snapshot)
            self._lifecycle_recorder.record_field_resolution(
                factory,
                active_source=active_source,
                coordination_token=coordination_token,
            )
            self._record_source_contract(factory, source_id, ctx, active_source, None, coordination_token)
            self._lifecycle_recorder.record_source_end(
                factory,
                source_id,
                active_source_name,
                active_source,
                SourceEnd(snapshot.stop),
                coordination_token=coordination_token,
            )

        start_time = time.perf_counter()
        last_progress_time = start_time

        # VERIFY loaded and audited every source before transform startup.
        # Its source_load operations already closed; the row loop consumes the
        # verified snapshot without opening a duplicate source-load record.
        source_operation = (
            nullcontext(None)
            if ctx.run_mode is RunMode.VERIFY or materialized_source
            else track_operation(
                recorder=factory.execution,
                run_id=run_id,
                node_id=source_id,
                operation_type="source_load",
                ctx=ctx,
                input_data=dict(source_load_input_data(active_source)),
            )
        )
        with (
            self._span_factory.source_span(active_source.name, run_id=run_id),
            source_operation as source_op_handle,
            ExitStack() as source_resources,
        ):
            # Generator-based sources execute on next() — restore operation_id
            # before each iteration so external calls are attributed to source_load
            source_operation_id = source_op_handle.operation.operation_id if source_op_handle is not None else None

            self.restore_source_iteration_context(
                ctx,
                source_id=source_id,
                source_operation_id=source_operation_id,
            )
            if not materialized_source:
                self._lifecycle_recorder.record_run_source_lifecycle(
                    factory,
                    source_id,
                    active_source_name,
                    active_source,
                    RunSourceLifecycleState.LOADING,
                    audited_source=audited_source if ctx.run_mode is RunMode.REPLAY else None,
                    coordination_token=coordination_token,
                )

            if source_rows is None:
                source_iterator = self.load_source_with_events(run_id, ctx, active_source=active_source)
            else:
                source_iterator = self.load_source_with_events(run_id, ctx, active_source=active_source, source_rows=source_rows)
            source_resources.enter_context(managed_source_rows(source_iterator))
            # Plugin iterator teardown can record source calls even when row
            # processing raises halfway through an iteration.
            source_resources.callback(
                self.restore_source_iteration_context, ctx, source_id=source_id, source_operation_id=source_operation_id
            )
            use_idle_polling = self._requires_idle_aggregation_polling(
                config,
                row_union_executor=row_union_executor,
            )
            idle_pump: IdleTimeoutPump | None = None
            try:
                if use_idle_polling:
                    # One worker serves every fetch, including the prefetch.
                    idle_pump = self._build_idle_timeout_pump(
                        loop_ctx,
                        agg_transform_lookup=agg_transform_lookup,
                        coalesce_node_map=coalesce_node_map,
                    )
                    idle_pump.start()
                # How the source ended its iteration. After either end it is not
                # advanced again: a generator that raised reports exhaustion.
                source_end: SourceEnd | None = None
                interrupted_by_shutdown = False
                pending_source_item: SourceRow | None = None
                try:
                    if use_idle_polling:
                        pending_source_item = self._next_source_item_with_idle_timeout_flushes(
                            source_iterator,
                            loop_ctx,
                            agg_transform_lookup=agg_transform_lookup,
                            coalesce_node_map=coalesce_node_map,
                            source_id=source_id,
                            source_operation_id=source_operation_id,
                            permit=admit_source_advance(),
                            pump=idle_pump,
                        )
                    else:
                        pending_source_item = advance_source(admit_source_advance(), source_iterator)
                except (WorkAdmissionRefused, SourceShutdownRequested):
                    # The source was not advanced: its unread rows are work
                    # the stop prevented.
                    interrupted_by_shutdown = True
                    record_work_prevented(processor.work_prevented)
                except StopIteration:
                    # A source may end its iteration early on a stop, so an
                    # end reported under a stop is not proof of exhaustion.
                    if source_shutdown_requested():
                        interrupted_by_shutdown = True
                        record_work_prevented(processor.work_prevented)
                    else:
                        source_end = SourceEnd(None)
                except SourceNotReadToEndError as early:
                    source_end = SourceEnd(early.stop)
                    pending_source_item = early.last_row

                # Deferred recording flags — field resolution after first iteration,
                # schema contract after first VALID row. Always start false so
                # source-scoped run_sources contracts are backfilled even when the
                # legacy run-level singleton already exists.
                field_resolution_recorded = False
                recorded_field_resolution: tuple[Mapping[str, str], str | None] | None = None
                schema_contract_recorded = False

                # PROCESS phase
                phase_start = time.perf_counter()
                self._events.emit(PhaseStarted(phase=PipelinePhase.PROCESS, action=PhaseAction.PROCESSING))
                self._ceremony.emit_telemetry(
                    PhaseChanged(
                        timestamp=datetime.now(UTC),
                        run_id=run_id,
                        phase=PipelinePhase.PROCESS,
                        action=PhaseAction.PROCESSING,
                    )
                )

                try:
                    source_row_index = 0
                    while True:
                        if interrupted_by_shutdown or (source_end is not None and pending_source_item is None):
                            break
                        if pending_source_item is not None:
                            source_item = pending_source_item
                            pending_source_item = None
                        else:
                            try:
                                if use_idle_polling:
                                    source_item = self._next_source_item_with_idle_timeout_flushes(
                                        source_iterator,
                                        loop_ctx,
                                        agg_transform_lookup=agg_transform_lookup,
                                        coalesce_node_map=coalesce_node_map,
                                        source_id=source_id,
                                        source_operation_id=source_operation_id,
                                        permit=admit_source_advance(),
                                        pump=idle_pump,
                                    )
                                else:
                                    source_item = advance_source(admit_source_advance(), source_iterator)
                            except (WorkAdmissionRefused, SourceShutdownRequested):
                                interrupted_by_shutdown = True
                                record_work_prevented(processor.work_prevented)
                                break
                            except StopIteration:
                                if source_shutdown_requested():
                                    interrupted_by_shutdown = True
                                    record_work_prevented(processor.work_prevented)
                                else:
                                    source_end = SourceEnd(None)
                                break
                            except SourceNotReadToEndError as early:
                                source_end = SourceEnd(early.stop)
                                if early.last_row is None:
                                    break
                                source_item = early.last_row

                        current_source_row_index = source_row_index
                        source_row_index += 1
                        if source_item.source_row_index is None:
                            raise OrchestrationInvariantError(
                                f"Source '{active_source.name}' yielded SourceRow without source_row_index at "
                                f"loop row_index={current_source_row_index}. Source row identity must be source-authored."
                            )
                        source_identity_index = source_item.source_row_index
                        ingest_sequence = counters.rows_processed
                        counters.rows_processed += 1

                        # Record field resolution on first iteration (generators execute body on first next()).
                        # Provisional: the finalizer re-records the union at EOF (elspeth-fb108a77c9).
                        if not field_resolution_recorded:
                            field_resolution_recorded = True
                            recorded_field_resolution = self._lifecycle_recorder.record_field_resolution(
                                factory,
                                active_source=active_source,
                                audited_source=audited_source if ctx.run_mode is RunMode.REPLAY else None,
                                coordination_token=coordination_token,
                            )

                        # Quarantine path — route directly to sink, skip normal processing
                        if source_item.is_quarantined:
                            quarantine_result = self._quarantine_router.route(
                                run_id,
                                source_id,
                                source_item,
                                current_source_row_index,
                                source_identity_index,
                                ingest_sequence,
                                edge_map,
                                loop_ctx,
                                active_source=active_source,
                            )
                            accumulate_row_outcomes((quarantine_result,), counters, pending_tokens)
                            # elspeth-c6d083d150 / elspeth-321f335ff2: a
                            # continuously ready stream of quarantined rows
                            # never reaches the per-row sweeps below and keeps
                            # the source non-idle (no idle pump), so buffered
                            # aggregation timeouts and pending coalesce /
                            # row_union group deadlines would starve until EOF
                            # and be misclassified there. Sweep all three at
                            # this boundary too, in idle-pump order. Clear
                            # operation_id first — flushed transform work must
                            # not inherit the source operation id (same
                            # contract as the pre-processing check below); the
                            # restore_source_iteration_context call after the
                            # sweeps re-establishes source identity.
                            ctx.operation_id = None
                            timeout_result = check_aggregation_timeouts(
                                config=config,
                                processor=processor,
                                ctx=ctx,
                                pending_tokens=pending_tokens,
                                agg_transform_lookup=agg_transform_lookup,
                                check_coordination_latch=check_coordination_latch,
                            )
                            counters.accumulate_flush_result(timeout_result)
                            if coalesce_executor is not None:
                                handle_coalesce_timeouts(
                                    coalesce_executor=coalesce_executor,
                                    coalesce_node_map=coalesce_node_map,
                                    processor=processor,
                                    ctx=ctx,
                                    counters=counters,
                                    pending_tokens=pending_tokens,
                                )
                            if row_union_executor is not None:
                                handle_row_union_timeouts(
                                    row_union_executor=row_union_executor,
                                    processor=processor,
                                    ctx=ctx,
                                    counters=counters,
                                )
                            last_progress_time = self.maybe_emit_progress(
                                counters,
                                start_time,
                                last_progress_time,
                            )
                            self.restore_source_iteration_context(
                                ctx,
                                source_id=source_id,
                                source_operation_id=source_operation_id,
                            )
                            if check_coordination_latch is not None:
                                check_coordination_latch()
                            if source_end is None and shutdown_requested(shutdown_event):
                                # The source is not advanced again; its unread
                                # rows are work the stop prevented. A source
                                # that ended with this row has none.
                                interrupted_by_shutdown = True
                                record_work_prevented(processor.work_prevented)
                                break
                            continue

                        # Record schema contract on first VALID row (quarantined rows don't populate contract)
                        if not schema_contract_recorded and self._record_source_contract(
                            factory,
                            source_id,
                            ctx,
                            active_source,
                            audited_source if ctx.run_mode is RunMode.REPLAY else None,
                            coordination_token,
                        ):
                            schema_contract_recorded = True

                        # Clear operation_id — source item is fetched, transforms set their own state_id
                        ctx.operation_id = None

                        # Check aggregation timeouts BEFORE processing (flush OLD batch first)
                        timeout_result = check_aggregation_timeouts(
                            config=config,
                            processor=processor,
                            ctx=ctx,
                            pending_tokens=pending_tokens,
                            agg_transform_lookup=agg_transform_lookup,
                            check_coordination_latch=check_coordination_latch,
                        )
                        counters.accumulate_flush_result(timeout_result)

                        results = processor.process_row(
                            row_index=current_source_row_index,
                            source_row=source_item,
                            transforms=config.transforms,
                            ctx=ctx,
                            source_node_id=source_id,
                            source_plugin=active_source,
                            source_on_success=active_source.on_success,
                            source_row_index=source_identity_index,
                            ingest_sequence=ingest_sequence,
                        )
                        accumulate_row_outcomes(results, counters, pending_tokens)

                        # Check coalesce timeouts after each row
                        if coalesce_executor is not None:
                            handle_coalesce_timeouts(
                                coalesce_executor=coalesce_executor,
                                coalesce_node_map=coalesce_node_map,
                                processor=processor,
                                ctx=ctx,
                                counters=counters,
                                pending_tokens=pending_tokens,
                            )

                        if row_union_executor is not None:
                            handle_row_union_timeouts(
                                row_union_executor=row_union_executor,
                                processor=processor,
                                ctx=ctx,
                                counters=counters,
                            )

                        last_progress_time = self.maybe_emit_progress(
                            counters,
                            start_time,
                            last_progress_time,
                        )

                        # ADR-030 §A.3 / §C.2: latch check — raises RunWorkerEvictedError
                        # if the heartbeat thread detected seat deposition or registry
                        # eviction.  Checked at the same per-row boundary as the
                        # shutdown_event so the drain loop exits cleanly without
                        # emitting further work.  The latch is an optimization on top of
                        # the epoch/membership fences (§C.2 last sentence); the fences
                        # independently refuse any write a deposed leader attempts, but
                        # the latch surfaces the condition proactively between writes.
                        if check_coordination_latch is not None:
                            check_coordination_latch()

                        # Stop before advancing the source. A row whose claim
                        # had started an operation has completed it; a row in
                        # hand whose claim had started none was handed back
                        # undecided. If this source is left incomplete, the
                        # interrupt ceremony records that row abandoned; after
                        # an exhausted source, resume requeues it.
                        if shutdown_requested(shutdown_event):
                            interrupted_by_shutdown = True
                            record_work_prevented(processor.work_prevented)
                            break

                        # Restore operation_id for next iteration (generators execute on next())
                        self.restore_source_iteration_context(
                            ctx,
                            source_id=source_id,
                            source_operation_id=source_operation_id,
                        )

                    # Post-loop: restore operation_id, flush aggregation/coalesce, record deferred state
                    self.finalize_source_iteration(
                        loop_ctx,
                        factory,
                        source_id,
                        active_source_name,
                        source_operation_id,
                        recorded_field_resolution,
                        schema_contract_recorded,
                        source_end=source_end,
                        interrupted_by_shutdown=interrupted_by_shutdown,
                        flush_end_of_input=flush_end_of_input,
                        active_source=active_source,
                        audited_source=audited_source if ctx.run_mode is RunMode.REPLAY else None,
                        coordination_token=coordination_token,
                        check_coordination_latch=check_coordination_latch,
                    )
                    if interrupted_by_shutdown and not materialized_source:
                        self._lifecycle_recorder.record_run_source_lifecycle(
                            factory,
                            source_id,
                            active_source_name,
                            active_source,
                            RunSourceLifecycleState.INTERRUPTED,
                            audited_source=audited_source if ctx.run_mode is RunMode.REPLAY else None,
                            coordination_token=coordination_token,
                        )

                except Exception as e:
                    self._ceremony.emit_phase_error(PipelinePhase.PROCESS, e, target=active_source.name)
                    raise
            finally:
                if idle_pump is not None:
                    idle_pump.stop()

        return LoopResult(
            interrupted=work_was_prevented(processor.work_prevented),
            start_time=start_time,
            phase_start=phase_start,
            last_progress_time=last_progress_time,
        )
