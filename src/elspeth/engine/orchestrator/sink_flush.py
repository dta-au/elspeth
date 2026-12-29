"""SinkFlushCoordinator: pending-token sink writes and post-loop flush bookkeeping.

Split out of the old ``RunExecutionCore`` by lifecycle boundary
(elspeth-b53a093321): this module owns the sink-write cluster — pending-token
consumption, failsink resolution, the composed post-sink checkpoint /
scheduler-terminalization callbacks, diversion-counter reconciliation, and
graceful-shutdown checkpointing. Shared verbatim by the main run path and
the resume path.

Dependencies held by the coordinator:
- ``_span_factory``: SpanFactory for SinkExecutor spans
- ``_checkpoints``: CheckpointCoordinator for interrupted-progress checkpoints
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import closing
from itertools import batched, groupby
from typing import TYPE_CHECKING

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import (
    GracefulShutdownError,
    OrchestrationInvariantError,
)
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import UncertainWrite
from elspeth.contracts.types import (
    NodeID,
    SinkName,
)
from elspeth.core.clock import Clock
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.sink_effect_diagnostics import OutputRowRanges
from elspeth.engine.admission import user_stop_requested
from elspeth.engine.clock import DEFAULT_CLOCK
from elspeth.engine.executors.sink_effects import SinkEffectUnknownError, SinkOutputHeldError, note_uncertain_outputs
from elspeth.engine.orchestrator.outcomes import (
    reconcile_sink_write_diversions,
)

if TYPE_CHECKING:
    from elspeth.contracts import (
        PendingOutcome,
        SinkProtocol,
        TokenInfo,
    )
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.engine.admission import WorkPrevented
    from elspeth.engine.executors.sink import SinkExecutor
    from elspeth.engine.orchestrator.checkpointing import CheckpointCoordinator
    from elspeth.engine.orchestrator.ports import (
        CheckpointAfterSinkCallback,
        SchedulerTerminalizer,
        _CheckpointFactory,
    )
    from elspeth.engine.orchestrator.run_state import LoopContext, PendingTokenMap
    from elspeth.engine.orchestrator.types import (
        ExecutionCounters,
        PipelineConfig,
    )
    from elspeth.engine.spans import SpanFactory


class _SchedulerTerminalizationCallback:
    """Terminalize durable scheduler sink-handoffs in batches after sink writes.

    The scheduler-handoff half of what used to be a single dual-purpose
    post-sink callback (elspeth-107a29d02e): accumulate sink-written token ids
    and mark them terminal in batches of 64, with an explicit end-of-write
    flush. Owned here next to the sink-flush coordinator rather than in
    checkpointing.py, because scheduler terminalization is a run-execution
    concern, not a checkpoint concern; it depends only on the narrow
    :class:`SchedulerTerminalizer` slice of the processor.
    """

    def __init__(self, terminalizer: SchedulerTerminalizer) -> None:
        self._terminalizer = terminalizer
        self._pending_terminal_tokens: list[str] = []

    def __call__(self, token: TokenInfo) -> None:
        self._pending_terminal_tokens.append(token.token_id)
        if len(self._pending_terminal_tokens) >= 64:
            self.flush()

    def flush(self) -> None:
        if not self._pending_terminal_tokens:
            return
        token_ids = tuple(self._pending_terminal_tokens)
        self._pending_terminal_tokens.clear()
        self._terminalizer.mark_sink_bound_scheduler_terminal_many(token_ids)


class _CompositeAfterSinkCallback:
    """Fan a post-sink token event out to several ``CheckpointAfterSinkCallback``s.

    Composes the independent post-sink lifecycles (checkpoint progress +
    scheduler terminalization) at the sink-write call site while keeping each
    behind its own flush boundary (elspeth-107a29d02e). Per-token ``__call__``
    runs the callbacks in list order (checkpoint-progress before
    terminalization, matching the pre-split single callback); ``flush`` runs
    them in the same order after the write completes.
    """

    def __init__(self, callbacks: tuple[CheckpointAfterSinkCallback, ...]) -> None:
        self._callbacks = callbacks

    def __call__(self, token: TokenInfo) -> None:
        for callback in self._callbacks:
            callback(token)

    def flush(self) -> None:
        for callback in self._callbacks:
            callback.flush()


class _WaitingRows:
    """Count waiting output rows separately from rows whose write needs proof."""

    def __init__(self, factory: RecorderFactory, run_id: str) -> None:
        self._factory = factory
        self._run_id = run_id
        self._by_output: dict[str, OutputRowRanges] = {}

    def record(self, output: str, row_ids: Iterable[str]) -> None:
        # Read just a callback batch at a time. Several output rows can
        # descend from one input row and share its displayed number.
        for batch in batched(row_ids, 64, strict=False):
            ids = set(batch)
            rows = self._factory.query.get_rows_by_ids(tuple(ids))
            if {row.row_id for row in rows} != ids or any(row.run_id != self._run_id for row in rows):
                raise OrchestrationInvariantError("Waiting rows disagree with the run's input")
            numbers = {row.row_id: row.ingest_sequence for row in rows}
            ranges = self._by_output.setdefault(output, OutputRowRanges())
            for row_id in batch:
                ranges.add(numbers[row_id])

    def describe(self) -> str:
        parts = []
        for output, ranges in self._by_output.items():
            count = ranges.count
            parts.append(f"Waiting for output {output!r} ({count} {'row' if count == 1 else 'rows'}): {ranges.describe(whole=False)}.")
        return " ".join(parts)


class SinkFlushCoordinator:
    """Owns the sink-write cluster of an Orchestrator run.

    Holds the two methods shared verbatim by the main run path and the resume
    path: the post-loop flush entry point (:meth:`flush_and_write_sinks`) and
    the underlying pending-token sink writer (:meth:`write_pending_to_sinks`).
    """

    def __init__(
        self,
        *,
        span_factory: SpanFactory,
        checkpoints: CheckpointCoordinator,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._span_factory = span_factory
        self._checkpoints = checkpoints
        self._clock = clock

    @staticmethod
    def _open_writes_first(
        factory: RecorderFactory,
        run_id: str,
        pending_tokens: PendingTokenMap,
        name_by_node: Mapping[str, str],
        fallbacks: set[str],
        held_outputs: set[str],
    ) -> Generator[tuple[str, str, list[tuple[TokenInfo, PendingOutcome | None]]]]:
        """Yield the rows of each write a cut left open, then every sink's remaining rows.

        The writes to one output form a chain, and only this thread finishes
        them. New rows reserved behind an open write would wait for work that
        comes later in this same flush, so each open write goes first, with
        exactly the rows it was reserved for. An open fallback write is
        finished by writing the rows of the output that refused them.

        Yield (owner, route, rows). A fallback only accepts diversions and
        direct rows, never diverts again. Visit those streams first, in
        repository sequence order within each stream. Thus even a primary
        recovered with NEW diversions meets a drained or held destination.
        Replaying an open fallback only reads its already finalized primary.

        The caller consumes the rows it writes. Keep an unresolved group
        pending, but do not offer it twice in this flush.
        """
        deferred: PendingTokenMap = {}
        if not any(pending_tokens.values()):
            return
        try:
            open_effects = factory.execution.sink_effects.get_open_pipeline_effects(run_id)
            if open_effects:
                sink_name_by_token = {token.token_id: name for name, pairs in pending_tokens.items() for token, _pending in pairs}
                for effect in sorted(open_effects, key=lambda e: name_by_node[e.sink_node_id] not in fallbacks):
                    owner = name_by_node[effect.sink_node_id]
                    token_ids = {member.token_id for member in factory.execution.sink_effects.get_members(effect.effect_id)}
                    if not token_ids <= sink_name_by_token.keys():
                        # No successor can be reserved while the owner lacks
                        # part of its oldest write, even via another route.
                        held_outputs.add(owner)
                        for route in {sink_name_by_token[t] for t in token_ids if t in sink_name_by_token}:
                            pairs = pending_tokens[route]
                            deferred.setdefault(route, []).extend(p for p in pairs if p[0].token_id in token_ids)
                            pairs[:] = [p for p in pairs if p[0].token_id not in token_ids]
                        continue
                    [sink_name] = {sink_name_by_token[token_id] for token_id in token_ids}
                    pairs = pending_tokens[sink_name]
                    group = [pair for pair in pairs if pair[0].token_id in token_ids]
                    yield owner, sink_name, group
                    if group:
                        deferred.setdefault(sink_name, []).extend(group)
                    pairs[:] = [pair for pair in pairs if pair[0].token_id not in token_ids]
            for name, pairs in pending_tokens.items():
                yield name, name, pairs
        finally:
            for name, waiting in deferred.items():
                pending_tokens[name][:0] = waiting

    def write_pending_to_sinks(
        self,
        factory: RecorderFactory,
        run_id: str,
        config: PipelineConfig,
        ctx: PluginContext,
        counters: ExecutionCounters,
        pending_tokens: PendingTokenMap,
        sink_id_map: dict[SinkName, NodeID],
        edge_map: Mapping[tuple[NodeID, str], str],
        sink_step: int,
        *,
        declared_input_proof: Mapping[NodeID, frozenset[str]],
        on_token_written_factory: _CheckpointFactory | None = None,
        scheduler_terminalizer: SchedulerTerminalizer | None = None,
        worker_id: str | None = None,
        coordination_token: CoordinationToken | None = None,
        check_coordination_latch: Callable[[], None] | None = None,
        work_prevented: WorkPrevented | None = None,
    ) -> None:
        """Write pending tokens to sinks using SinkExecutor.

        Extracted from _execute_run() and _process_resumed_rows() to eliminate
        duplication of the sink write orchestration pattern.

        Args:
            factory: RecorderFactory for audit trail
            run_id: Current run ID
            config: Pipeline configuration
            ctx: Plugin context
            pending_tokens: Dict of sink_name -> list of (token, pending_outcome) pairs
            sink_id_map: Maps SinkName -> NodeID for checkpoint callbacks
            sink_step: Audit step index for sink writes (from processor.resolve_sink_step())
            declared_input_proof: The build's declared-input proof: the required
                fields of a sink that every row on a live edge provably carries
            on_token_written_factory: Optional factory that creates per-sink checkpoint
                PROGRESS callbacks. Takes sink_node_id, returns callback(TokenInfo) -> None.
                When None, no checkpoint-progress callbacks are used.
            scheduler_terminalizer: Optional narrow processor surface used to build a
                batched scheduler-terminalization callback, composed alongside the
                checkpoint-progress callback for grouped batches whose pending outcome
                carries a durable scheduler PENDING_SINK handoff (elspeth-107a29d02e).
                When None, no scheduler terminalization is performed.
            coordination_token: The processor's leader token (ADR-048), handed
                to SinkExecutor so durable sink effects fence on it. None only
                for a processor that holds no seat; the effect path then fails
                closed inside SinkExecutor rather than writing unfenced.
        """
        from elspeth.engine.executors.sink import SinkExecutor

        def _shutdown_during_sink_effect_wait() -> GracefulShutdownError:
            # A sink effect another writer holds is not finished, so the rows
            # it carries are work the stop kept this run from completing.
            if work_prevented is not None:
                work_prevented.record()
            return GracefulShutdownError(
                rows_processed=counters.rows_processed,
                run_id=run_id,
                rows_succeeded=counters.rows_succeeded,
                rows_failed=counters.rows_failed,
                rows_quarantined=counters.rows_quarantined,
                rows_sent_to_fallback=counters.rows_sent_to_fallback,
                rows_split_or_combined=counters.rows_split_or_combined,
                rows_routed_success=counters.rows_routed_success,
                rows_routed_failure=counters.rows_routed_failure,
                routed_destinations=dict(counters.routed_destinations),
            )

        effect_modes = config.sink_effect_modes
        if set(effect_modes) != set(config.sinks):
            raise OrchestrationInvariantError("Pipeline sink effect modes must exactly cover the runtime sink names")

        # One ordered stream per output, shared by direct and fallback
        # writes. Never wait for a predecessor this flush just left open.
        blocked: dict[str, UncertainWrite] = {}
        held_outputs: set[str] = set()
        waiting = _WaitingRows(factory, run_id)
        sink_executor = SinkExecutor(
            factory.execution,
            factory.data_flow,
            self._span_factory,
            run_id,
            factory=factory,
            worker_id=worker_id,
            coordination_token=coordination_token,
            clock=self._clock,
            shutdown_event=ctx.shutdown_event,
            check_coordination_latch=check_coordination_latch,
            make_shutdown_error=_shutdown_during_sink_effect_wait,
            sink_effect_bindings=config.sink_effect_bindings,
            declared_input_proof=declared_input_proof,
            blocked_outputs=held_outputs,
        )
        fallbacks = {dest for s in config.sinks.values() if (dest := s._on_write_failure) is not None and dest != "discard"}
        batches = self._open_writes_first(
            factory, run_id, pending_tokens, {str(node): str(name) for name, node in sink_id_map.items()}, fallbacks, held_outputs
        )
        try:
            with closing(batches):
                self._write_batches(
                    batches,
                    sink_executor,
                    run_id,
                    config,
                    ctx,
                    counters,
                    sink_id_map,
                    edge_map,
                    sink_step,
                    on_token_written_factory,
                    scheduler_terminalizer,
                    blocked,
                    held_outputs,
                    waiting,
                )
            incomplete = held_outputs.difference(blocked)
            if incomplete:
                raise OrchestrationInvariantError(f"Missing rows for an open write to {sorted(incomplete)!r}")
            if blocked and user_stop_requested(ctx.shutdown_event, check_coordination_latch=check_coordination_latch):
                raise _shutdown_during_sink_effect_wait()
        except BaseException as exc:
            if blocked:
                note_uncertain_outputs(exc, tuple(blocked.values()), waiting.describe())
            raise
        if blocked:
            raise SinkEffectUnknownError(tuple(blocked.values()), finished=True, waiting=waiting.describe())

    def _write_batches(
        self,
        batches: Generator[tuple[str, str, list[tuple[TokenInfo, PendingOutcome | None]]]],
        sink_executor: SinkExecutor,
        run_id: str,
        config: PipelineConfig,
        ctx: PluginContext,
        counters: ExecutionCounters,
        sink_id_map: dict[SinkName, NodeID],
        edge_map: Mapping[tuple[NodeID, str], str],
        step: int,
        on_token_written_factory: _CheckpointFactory | None,
        scheduler_terminalizer: SchedulerTerminalizer | None,
        blocked: dict[str, UncertainWrite],
        held_outputs: set[str],
        waiting: _WaitingRows,
    ) -> None:
        effect_modes = config.sink_effect_modes
        for owner, sink_name, token_outcome_pairs in batches:
            if not token_outcome_pairs:
                continue
            if owner in held_outputs:
                waiting.record(owner, (token.row_id for token, _ in token_outcome_pairs))
                continue
            if sink_name not in config.sinks:
                raise OrchestrationInvariantError(
                    f"Sink '{sink_name}' in pending_tokens not found in config.sinks. "
                    f"Available: {sorted(config.sinks.keys())}. "
                    f"This indicates a token routing bug."
                )
            sink = config.sinks[sink_name]
            sink_node_id = sink_id_map[SinkName(sink_name)]

            # Resolve failsink reference (if configured and not 'discard')

            failsink: SinkProtocol | None = None
            failsink_config_name: str | None = None
            failsink_edge_id: str | None = None
            on_write_failure = sink._on_write_failure
            if on_write_failure is not None and on_write_failure != "discard":
                if on_write_failure not in config.sinks:
                    raise OrchestrationInvariantError(
                        f"Sink '{sink_name}' on_write_failure references '{on_write_failure}' "
                        f"which passed validation but is not in config.sinks at runtime. "
                        f"Available: {sorted(config.sinks.keys())}."
                    )
                failsink = config.sinks[on_write_failure]
                failsink_config_name = on_write_failure
                failsink_edge_key = (sink_node_id, "__failsink__")
                try:
                    failsink_edge_id = edge_map[failsink_edge_key]
                except KeyError as exc:
                    raise OrchestrationInvariantError(
                        f"Sink '{sink_name}' on_write_failure='{on_write_failure}' "
                        f"but no __failsink__ DIVERT edge exists in DAG for node '{sink_node_id}'. "
                        f"This is a DAG construction bug — on_write_failure should have "
                        f"created a DIVERT edge in from_plugin_instances()."
                    ) from exc

            # Group tokens by (outcome, path) for separate write() calls: the
            # counter reconciliation after a write is defined per pair, and the
            # pairs are a small fixed set. The error reference is NOT part of
            # the key. It differs per row whenever the message names a line or
            # a position, and each group becomes one durable sink effect, so
            # grouping by it made the number of effects grow with the number
            # of distinct messages. It travels per token instead, like
            # join_group_id. The sort is stable, so rows keep intake order
            # within a group.
            def pending_sort_key(pair: tuple[TokenInfo, PendingOutcome | None]) -> tuple[bool, str, str]:
                pending = pair[1]
                if pending is None:
                    return (True, "", "")  # None sorts last
                outcome_value = pending.outcome.value if pending.outcome is not None else ""
                return (False, outcome_value, pending.path.value)

            sorted_pairs = sorted(token_outcome_pairs, key=pending_sort_key)

            # A fallback can hold a middle group. Record successful slices,
            # building a set of identities only on a partial drain.
            consumed: list[slice] = []
            offset = 0
            on_token_written: CheckpointAfterSinkCallback | None = None
            try:
                for _group_key, group in groupby(sorted_pairs, key=pending_sort_key):
                    group_pairs = list(group)
                    group_slice = slice(offset, offset + len(group_pairs))
                    offset += len(group_pairs)
                    if owner in held_outputs:
                        waiting.record(owner, (token.row_id for token, _ in group_pairs))
                        continue
                    pending_outcome = group_pairs[0][1]
                    group_tokens = [token for token, _pending in group_pairs]
                    join_group_id_by_token = {
                        token.token_id: (pending.join_group_id if pending is not None else None) for token, pending in group_pairs
                    }
                    error_hash_by_token = {
                        token.token_id: (pending.error_hash if pending is not None else None) for token, pending in group_pairs
                    }
                    # Every queued token carries a durable PENDING_SINK handoff
                    # (``_route_to_sink`` refuses one without): drain outputs,
                    # barrier completions (aggregation flushes and coalesce
                    # merges, intake or out-of-claim) and fenced source-quarantine
                    # ingests all park before they reach here. So every written
                    # batch with a pending outcome terminalizes its scheduler rows.
                    terminalize_scheduler = pending_outcome is not None
                    # Compose the two independent post-sink lifecycles here
                    # (elspeth-107a29d02e): checkpoint progress (from the factory) and,
                    # only when this grouped batch carries a durable scheduler
                    # PENDING_SINK handoff, batched scheduler terminalization. Each keeps
                    # its own flush boundary; the composite preserves the pre-split order
                    # (checkpoint-progress before terminalization).
                    after_sink_callbacks: list[CheckpointAfterSinkCallback] = []
                    if on_token_written_factory is not None:
                        after_sink_callbacks.append(on_token_written_factory(sink_node_id))
                    if terminalize_scheduler and scheduler_terminalizer is not None:
                        after_sink_callbacks.append(_SchedulerTerminalizationCallback(scheduler_terminalizer))
                    on_token_written = _CompositeAfterSinkCallback(tuple(after_sink_callbacks)) if after_sink_callbacks else None
                    failsink_effect_mode = None
                    if failsink_config_name is not None:
                        failsink_effect_mode = effect_modes[failsink_config_name]
                    try:
                        with self._span_factory.sink_span(
                            sink_name,
                            node_id=sink_node_id,
                            token_ids=tuple(token.token_id for token in group_tokens),
                            run_id=run_id,
                        ):
                            _, diversion_counts = sink_executor.write(
                                sink=sink,
                                tokens=group_tokens,
                                ctx=ctx,
                                step_in_pipeline=step,
                                sink_name=sink_name,
                                pending_outcome=pending_outcome,
                                join_group_id_by_token=join_group_id_by_token,
                                error_hash_by_token=error_hash_by_token,
                                effect_mode=effect_modes[sink_name],
                                failsink=failsink,
                                failsink_name=failsink_config_name,
                                failsink_effect_mode=failsink_effect_mode,
                                failsink_edge_id=failsink_edge_id,
                                on_token_written=on_token_written,
                            )
                    except SinkEffectUnknownError as uncertain:
                        for write in uncertain.writes:
                            if write.output != sink_name and write.output != failsink_config_name:
                                raise OrchestrationInvariantError(
                                    f"Sink {sink_name!r} reported an unrelated output {write.output!r}"
                                ) from uncertain
                            blocked[write.output] = write
                            held_outputs.add(write.output)
                        if on_token_written is not None:
                            on_token_written.flush()
                        continue
                    except SinkOutputHeldError as held:
                        if held.output != failsink_config_name or held.output not in held_outputs:
                            raise OrchestrationInvariantError("Unexpected held fallback") from held
                        if on_token_written is not None:
                            on_token_written.flush()
                        held_ids = set(held.tokens)
                        waiting.record(held.output, (t.row_id for t in group_tokens if t.token_id in held_ids))
                        continue
                    if on_token_written is not None:
                        on_token_written.flush()
                    consumed.append(group_slice)
                    reconcile_sink_write_diversions(
                        counters=counters,
                        sink_name=sink_name,
                        pending_outcome=pending_outcome,
                        diversions=diversion_counts,
                    )
                    # ADR-019: failsink-mode diversions are TRANSIENT structural evidence;
                    # discard-mode diversions are FAILURE predicate inputs as well. Counted
                    # here, so that the counters agree when a later output ends the run.
                    counters.rows_diverted += diversion_counts.total
                    counters.rows_failed += diversion_counts.discard_mode
            finally:
                if sum(part.stop - part.start for part in consumed) == len(sorted_pairs):
                    token_outcome_pairs.clear()
                elif consumed:
                    consumed_ids = {id(pair) for part in consumed for pair in sorted_pairs[part]}
                    token_outcome_pairs[:] = [pair for pair in token_outcome_pairs if id(pair) not in consumed_ids]

    def flush_and_write_sinks(
        self,
        factory: RecorderFactory,
        run_id: str,
        loop_ctx: LoopContext,
        sink_id_map: Mapping[SinkName, NodeID],
        edge_map: Mapping[tuple[NodeID, str], str],
        interrupted_by_shutdown: bool,
        *,
        coordination_token: CoordinationToken,
        on_token_written_factory: _CheckpointFactory | None = None,
        scheduler_terminalizer: SchedulerTerminalizer | None = None,
        check_coordination_latch: Callable[[], None] | None = None,
    ) -> None:
        """Write all pending tokens to sinks and handle post-loop bookkeeping.

        ``coordination_token`` is the leader token the calling drain holds;
        it reaches the shutdown checkpoint as a parameter, by value
        (ADR-048 §3).

        IMPORTANT: Aggregation flush and coalesce flush are NOT in this method.
        They stay inside the processing loop because they must execute inside
        the track_operation(source_load) context to preserve audit attribution.

        Handles:
        1. Write pending tokens to sinks (each sink write has its own
           sink_write operation, owned by the sink-effect reservation rather
           than by a track_operation call in SinkExecutor)
        2. Raise GracefulShutdownError if interrupted
        """
        counters = loop_ctx.counters

        self.write_pending_to_sinks(
            factory=factory,
            run_id=run_id,
            config=loop_ctx.config,
            ctx=loop_ctx.ctx,
            counters=loop_ctx.counters,
            pending_tokens=loop_ctx.pending_tokens,
            sink_id_map=dict(sink_id_map),
            edge_map=edge_map,
            sink_step=loop_ctx.processor.resolve_sink_step(),
            declared_input_proof=loop_ctx.processor.declared_input_proof,
            on_token_written_factory=on_token_written_factory,
            scheduler_terminalizer=scheduler_terminalizer,
            work_prevented=loop_ctx.processor.work_prevented,
            worker_id=(loop_ctx.processor.coordination_token.worker_id if loop_ctx.processor.coordination_token is not None else None),
            coordination_token=loop_ctx.processor.coordination_token,
            check_coordination_latch=check_coordination_latch,
        )

        # If shutdown interrupted the loop, raise after all pending work is flushed.
        # At this point: sink writes are done, and any buffered aggregation/coalesce
        # state that we intentionally preserved can be checkpointed for resume.
        if interrupted_by_shutdown:
            self._checkpoints.checkpoint_interrupted_progress(loop_ctx, coordination_token=coordination_token)
            raise GracefulShutdownError(
                rows_processed=counters.rows_processed,
                run_id=run_id,
                rows_succeeded=counters.rows_succeeded,
                rows_failed=counters.rows_failed,
                rows_quarantined=counters.rows_quarantined,
                rows_sent_to_fallback=counters.rows_sent_to_fallback,
                rows_split_or_combined=counters.rows_split_or_combined,
                rows_routed_success=counters.rows_routed_success,
                rows_routed_failure=counters.rows_routed_failure,
                routed_destinations=dict(counters.routed_destinations),
            )
