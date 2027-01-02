"""Resume-path execution for the orchestrator.

This module contains the full resume code path:
- setup_resume_context: rebuild GraphArtifacts from existing Landscape records
  (the resume-path equivalent of graph node/edge registration)
- run_resume_processing_loop: re-drive a resumed run's durable scheduler work
  (no source row is ever re-derived), then run the end-of-input barrier
  flushes unless the resume was interrupted
- ResumeCoordinator: the resume orchestration that wires the two functions
  above together (``reconstruct_resume_state``, ``resume``,
  ``process_resumed_rows``)

The two module-level functions operate on external state passed via parameters
- they don't maintain internal state. This follows the same pattern as
aggregation.py and outcomes.py: pure delegation targets.

The module-level functions were extracted from ``Orchestrator`` (where they
lived as ``_setup_resume_context`` and ``_run_resume_processing_loop``) to
shrink ``core.py``; ``ResumeCoordinator`` completes that extraction by moving
the resume orchestration off ``Orchestrator`` (which now delegates its public
``resume()`` here).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts import ResumePoint, RunMode, RunStatus, SourceRow
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.coordination import (
    DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    CoordinationToken,
    StoreUnansweredPolicy,
    mint_worker_id,
)
from elspeth.contracts.errors import (
    AuditIntegrityError,
    EmptyResumeStateError,
    GracefulShutdownError,
    IncompleteSourceResumeError,
    MaxRetriesExceeded,
    ModelCheckStopped,
    OrchestrationInvariantError,
    RunStartStoppedError,
    RuntimePreflightFailedError,
)
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.generation import LLMClientError, ModelCheckRefused
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadBinding, PayloadRunMode
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import EphemeralPayloadStore
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY, RateLimitPolicy
from elspeth.contracts.runtime_val_manifest import build_runtime_val_manifest
from elspeth.contracts.scheduler import is_current_source_read
from elspeth.contracts.sink import OutputValidationResult
from elspeth.contracts.types import NodeID, SinkName
from elspeth.core.canonical import canonical_json
from elspeth.core.checkpoint.compatibility import CheckpointCompatibilityValidator
from elspeth.core.checkpoint.recovery import (
    GroupSatisfiabilityMode,
    GroupUnsatisfiableResumeError,
    NonResumableRunError,
    check_group_satisfiability_resumable,
    check_run_canonical_version_resumable,
    check_run_engine_version_resumable,
    check_run_status_resumable,
    check_source_lifecycle_resumable,
    group_binding_view_from_graph,
)
from elspeth.core.config import RetrySettings
from elspeth.core.dag.group_bindings import CloserKind
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.group_settlement import GroupSettlementReads

# The immutable-success family (COMPLETED / COMPLETED_WITH_FAILURES / EMPTY)
# is deliberately imported from its single source of truth rather than
# duplicated: the resume() entry guard refuses these statuses as "Run is
# terminal" (the §H loser-after-winner contract), with the durable
# immutable-success backstops retained beneath (the acquire_run_leadership
# takeover CAS and the run_lifecycle conditional UPDATEs).
from elspeth.core.landscape.held_locks import START_STOPS, LockWaitStopped, RunLockWaits, limit_waits
from elspeth.core.landscape.run_lifecycle_repository import _IMMUTABLE_SUCCESS_RUN_STATUSES
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.landscape.schema import RunSourceLifecycleState, rows_table, run_start_admissions_table, runs_table
from elspeth.core.landscape.source_lifecycle import incomplete_sources as incomplete_source_states
from elspeth.core.payload_ledger.arbitration import repeat_while_held
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.service_waits import ModelWait
from elspeth.engine._best_effort import best_effort
from elspeth.engine._tier_1_chain import raise_keeping_own_links
from elspeth.engine.admission import caller_latch, record_work_prevented, user_stop_requested, work_was_prevented
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.barrier_coordination import BarrierJournalRestoreContext
from elspeth.engine.executors.replay_sink_effect import verify_run_results
from elspeth.engine.executors.sink import validate_original_header_target
from elspeth.engine.orchestrator.aggregation import check_aggregation_timeouts
from elspeth.engine.orchestrator.authority_guard import CallerAuthorityGuard
from elspeth.engine.orchestrator.bootstrap import prepare_for_run
from elspeth.engine.orchestrator.cleanup import cleanup_plugins
from elspeth.engine.orchestrator.graph_wiring import build_source_id_map, load_edge_map
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.engine.orchestrator.implementation_compatibility import check_implementation_compatibility
from elspeth.engine.orchestrator.leader_drain import drain_late_work_to_sinks, make_peer_drain, run_end_of_input_barrier_flush
from elspeth.engine.orchestrator.outcomes import (
    accumulate_row_outcomes,
    handle_coalesce_timeouts,
    handle_row_union_timeouts,
)
from elspeth.engine.orchestrator.quarantine_router import QuarantineRouter
from elspeth.engine.orchestrator.run_finalization import RunFinalization, cleanup_after_the_end
from elspeth.engine.orchestrator.run_mode_policy import configured_run_mode
from elspeth.engine.orchestrator.run_state import (
    GraphArtifacts,
    LoopContext,
    ResumeState,
    _RunFailedWithPartialResultError,
    interrupted_run,
)
from elspeth.engine.orchestrator.run_status import (
    assert_bound_groups_settled_from_audit,
    cli_completion_for,
    derive_resume_terminal_status_from_audit,
)
from elspeth.engine.orchestrator.runtime_preflight import run_transform_runtime_preflights, runtime_preflight_round_is_retryable
from elspeth.engine.orchestrator.shutdown import stop_signal_context
from elspeth.engine.orchestrator.source_snapshot import load_committed_source_snapshot
from elspeth.engine.orchestrator.types import (
    ExecutionCounters,
)
from elspeth.engine.orchestrator.unanswered_ending import leaves_run_for_successor
from elspeth.engine.orchestrator.validation import (
    validate_pipeline_route_targets,
)
from elspeth.engine.retry import RetryManager, RetryShutdownRequestedError

if TYPE_CHECKING:
    from elspeth.contracts import SinkProtocol
    from elspeth.contracts.coordination import StopCause
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.scheduler import CollectorGroupAwaitingVerdict, FollowerResultFact
    from elspeth.core.checkpoint import CheckpointManager
    from elspeth.core.checkpoint.recovery import RecoveryManager
    from elspeth.core.config import ElspethSettings
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.events import EventBusProtocol
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.landscape.execution_repository import ExecutionRepository
    from elspeth.engine.admission import CallerLatch
    from elspeth.engine.orchestrator.ceremony import RunCeremony
    from elspeth.engine.orchestrator.checkpointing import CheckpointCoordinator
    from elspeth.engine.orchestrator.run_context_factory import RunContextFactory
    from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
    from elspeth.engine.orchestrator.types import PipelineConfig, RunResult
    from elspeth.engine.spans import SpanFactory

logger = logging.getLogger(__name__)


def _repeat_checks(run_id: str, check_services: Callable[[], None], stop: threading.Event | None, latch: CallerLatch | None) -> None:
    delay = 5
    with closing(ModelWait(run_id, stop)) as notice:
        while True:
            try:
                return check_services()
            except (MaxRetriesExceeded, RuntimePreflightFailedError) as error:
                if (latch is not None and latch.raised(error)) or not runtime_preflight_round_is_retryable(error):
                    raise
                failure = error.last_error if isinstance(error, MaxRetriesExceeded) else error
            cause = failure.cause if isinstance(failure, RuntimePreflightFailedError) else failure
            if isinstance(cause, LLMClientError):
                target = (cause.step, cause.key_entry) if isinstance(cause, ModelCheckRefused) else (None, None)
                if (notice.step, notice.key_entry) != target:
                    notice.close()
                    notice.step, notice.key_entry = target
                notice.retry(away=True, remaining=None, refusal=cause.refusal)
            else:
                notice.close()
            # Web lease loss also sets the event. Check authority before treating it as a user stop.
            if stop is None:
                time.sleep(delay)
            else:
                stop.wait(delay)
            if latch is not None:
                latch()
            if stop is not None and stop.is_set():
                if isinstance(cause, LLMClientError):
                    raise ModelCheckStopped(0, run_id, refusal=cause.refusal)
                raise RetryShutdownRequestedError("Stopped during the start-up check")
            delay = min(300, delay * 2)


def check_original_header_output_for_resume(
    factory: RecorderFactory, run_id: str, node_id: str, sink: SinkProtocol, *, effect_mode: str, graph: ExecutionGraph
) -> OutputValidationResult:
    """Restore a ``headers: original`` sink's recorded names; check its target only if it appends.

    A sink in any other mode never reads a file that was there before the run,
    so that file's columns are no reason to refuse: a run that was not
    interrupted does not look at them either. The recorded names are bound in
    every mode, because the sink writes the rows this run already delivered
    again.
    """
    if effect_mode == "append":
        return validate_original_header_target(factory, run_id, node_id, sink, graph=graph)
    _, contract = factory.data_flow.get_node_contracts(run_id, node_id)
    if contract is not None:
        sink.bind_original_header_contract(contract)
    return OutputValidationResult.success()


def setup_resume_context(
    factory: RecorderFactory,
    run_id: str,
    config: PipelineConfig,
    graph: ExecutionGraph,
) -> GraphArtifacts:
    """Resume-path equivalent of _register_graph_nodes_and_edges().

    Loads node ID maps and edge_map from database records instead of
    registering new ones. The graph is the same as the original run,
    but nodes/edges already exist in Landscape.

    Returns:
        GraphArtifacts populated from existing Landscape records.
    """
    # Get explicit node ID mappings from graph via the SAME loader the leader
    # and follower use (elspeth-07b2031e41). Resume must preserve every
    # source root from the original multi-source DAG; a singleton
    # ``graph.get_source()`` lookup is intentionally single-source-only.
    source_id_map = build_source_id_map(graph)
    source_id = next(iter(source_id_map.values()))
    sink_id_map = graph.get_sink_id_map()
    transform_id_map = graph.get_transform_id_map()
    config_gate_id_map = graph.get_config_gate_id_map()
    coalesce_id_map = graph.get_coalesce_id_map()

    # Load edge_map from database via the shared loader (real edge IDs
    # registered in the original run — FK integrity for routing events).
    edge_map = load_edge_map(factory.data_flow, run_id)

    validate_pipeline_route_targets(
        config=config,
        route_resolution_map=graph.get_route_resolution_map(),
        config_gate_id_map=config_gate_id_map,
        closer_names=frozenset(graph.get_error_routable_closer_names()),
    )

    return GraphArtifacts(
        edge_map=edge_map,
        source_id=source_id,
        source_id_map=source_id_map,
        sink_id_map=sink_id_map,
        transform_id_map=transform_id_map,
        config_gate_id_map=config_gate_id_map,
        coalesce_id_map=coalesce_id_map,
    )


def pending_source_snapshot_rows(
    factory: RecorderFactory,
    payload_store: PayloadStore,
    db: LandscapeDB,
    run_id: str,
    config: PipelineConfig,
    graph: ExecutionGraph,
) -> tuple[tuple[tuple[str, NodeID, int, SourceRow], ...], int]:
    """Verify the ingested prefix against sealed source emissions and return its suffix."""
    source_id_map = build_source_id_map(graph)
    recorded = factory.run_lifecycle.get_run_source_lifecycle_records(run_id)
    pending: list[tuple[str, NodeID, int, SourceRow]] = []
    with db.engine.connect() as conn:
        next_ingest_sequence = conn.execute(
            select(func.max(rows_table.c.ingest_sequence)).where(rows_table.c.run_id == run_id)
        ).scalar_one()
    for source_name, active_source in config.sources.items():
        if "snapshot_for_resume" not in active_source.config or active_source.config["snapshot_for_resume"] is not True:
            continue
        source_id = source_id_map[source_name]
        # The new leader acquires and verifies its own holds outside any
        # database transaction, including the ingested-prefix read.
        snapshot = load_committed_source_snapshot(
            factory,
            payload_store,
            run_id=run_id,
            source_id=source_id,
            source_name=source_name,
        )
        # The status and the closing line of the resumed run come from the
        # recorded refusal, so the sealed copy must name the same one.
        if recorded[source_id].cut_short_error_id != (snapshot.stop.error_id if snapshot.stop is not None else None):
            raise AuditIntegrityError(f"Source {source_name!r} sealed snapshot disagrees with the recorded end of the source")
        with db.engine.connect() as conn:
            ingested = conn.execute(
                select(rows_table.c.row_index, rows_table.c.source_row_index, rows_table.c.source_read_ordinal)
                .where(rows_table.c.run_id == run_id, rows_table.c.source_node_id == source_id)
                .order_by(rows_table.c.row_index)
            ).all()
        if len(ingested) > len(snapshot.rows) or any(
            not is_current_source_read(read_ordinal) or row_index != ordinal or source_row_index != snapshot.rows[ordinal].source_row_index
            for ordinal, (row_index, source_row_index, read_ordinal) in enumerate(ingested)
        ):
            raise AuditIntegrityError(f"Source {source_name!r} ingested rows differ from its sealed snapshot prefix")
        pending.extend((source_name, source_id, ordinal, row) for ordinal, row in enumerate(snapshot.rows[len(ingested) :], len(ingested)))
    return tuple(pending), 0 if next_ingest_sequence is None else next_ingest_sequence + 1


def run_resume_processing_loop(
    loop_ctx: LoopContext,
    *,
    shutdown_event: threading.Event | None = None,
    flush_end_of_input: bool = True,
    check_coordination_latch: Callable[[], None] | None,
) -> bool:
    """Re-drive a resumed run's durable scheduler work, then flush barriers at end of input.

    Resume never re-derives a source row. Every row the run ingested was
    handed to the scheduler in the same fenced transaction that recorded it
    (valid ingest: a claimed READY item; source quarantine: a born-parked
    PENDING_SINK item). A fork, expand or collect product gets
    its item when its producing work completes; a crash between the child's
    mint and that completion leaves the producer open, and re-driving it
    reconciles the committed children and emits their items. The recovered
    work is therefore exactly the run's non-terminal scheduler items (READY /
    LEASED / BLOCKED / PENDING_SINK) plus the barrier buffers restored from
    the journal at processor construction; each item's payload carries its
    own row and contract, so no source schema is consulted.

    End-of-input barrier flushes run only when the resume is not interrupted:
    on graceful shutdown buffered state stays pending rather than being forced
    through end-of-source semantics.

    Returns:
        True if interrupted by shutdown, False otherwise.
    """
    config = loop_ctx.config
    ctx = loop_ctx.ctx
    processor = loop_ctx.processor
    counters = loop_ctx.counters
    pending_tokens = loop_ctx.pending_tokens
    coalesce_executor = loop_ctx.coalesce_executor
    coalesce_node_map = dict(loop_ctx.coalesce_node_map)
    row_union_executor = processor.row_union_executor

    # A stop already requested is honoured before any sweep or end-of-input
    # flush, so restored barrier state stays pending for the next checkpoint
    # instead of being failed or flushed to sinks.
    stop_at_entry = user_stop_requested(shutdown_event, check_coordination_latch=check_coordination_latch)

    # elspeth-0bffbd1af1 / elspeth-321f335ff2: restored pending groups carry
    # backdated arrival anchors, so a group whose timeout expired during
    # downtime is already stale HERE — sweep it closed before the scheduler
    # drain can supply its missing branch and complete it. Coalesce before
    # row_union: the same order as every other sweep boundary.
    if not stop_at_entry and coalesce_executor is not None:
        handle_coalesce_timeouts(
            coalesce_executor=coalesce_executor,
            coalesce_node_map=coalesce_node_map,
            processor=processor,
            ctx=ctx,
            counters=counters,
            pending_tokens=pending_tokens,
        )

    if (
        not stop_at_entry
        and not user_stop_requested(shutdown_event, check_coordination_latch=check_coordination_latch)
        and row_union_executor is not None
    ):
        handle_row_union_timeouts(
            row_union_executor=row_union_executor,
            processor=processor,
            ctx=ctx,
            counters=counters,
        )

    if processor.has_scheduled_work():
        # Under a stop the drain starts no claim: it hands decided rows that
        # await a sink back to this pass and records any work it leaves
        # waiting. Tokens already queued for a sink in this pass (freshly
        # ingested snapshot rows, rows a timeout sweep above released) come
        # back from the same rehydration; retain only results not
        # accumulated this pass.
        already_pending = {token.token_id for bucket in pending_tokens.values() for token, _ in bucket}
        results = processor.drain_scheduled_work(ctx)
        newly_recovered = tuple(result for result in results if result.token.token_id not in already_pending)
        counters.rows_processed += len({result.token.row_id for result in newly_recovered})
        accumulate_row_outcomes(newly_recovered, counters, pending_tokens)

    # The stop prevents work only where the run still owes some: the drain
    # recorded rows it left waiting, and barrier state the skipped sweeps and
    # end-of-input flush would have resolved is read here. A stop that
    # prevented nothing does not interrupt.
    if user_stop_requested(shutdown_event, check_coordination_latch=check_coordination_latch) and processor.owed_barrier_work().any:
        record_work_prevented(processor.work_prevented)
    interrupted_by_shutdown = work_was_prevented(processor.work_prevented)
    if not interrupted_by_shutdown and flush_end_of_input:
        # CRITICAL: Flush remaining barriers only at true end-of-source.
        # ADR-030 §D steps 2-3 (slice 3): journal-quiescence gate, then the
        # intake -> trigger evaluation -> flush loop until no BLOCKED barrier
        # holds or owed escalations remain (same helper as _post_source_iteration_work).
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

        if work_was_prevented(processor.work_prevented):
            return True
        if processor.has_unresolved_scheduler_work():
            active_work = "; ".join(processor.summarize_unresolved_scheduler_work()) or "<unknown>"
            raise OrchestrationInvariantError(
                f"Resume for run '{processor.run_id}' left non-terminal scheduler work after end-of-source flush. "
                "Blocked scheduler state must be recovered explicitly before run completion. "
                f"Active scheduler work: {active_work}."
            )

    return interrupted_by_shutdown


def refuse_unaccounted_resume(factory: RecorderFactory, coordination_token: CoordinationToken) -> None:
    """Refuse a resume with an undecided token no scheduler work covers (the one resume coverage check).

    ``verify_resume_coverage`` records the refusal as a value-free
    ``resume_refused`` coordination event under this leader's seat before this
    raises; the resume failure ceremony then stamps the run FAILED. Nothing is
    re-driven, so the run stays resumable-but-refusing (lane ruling M2).

    Raises:
        AuditIntegrityError: A token is neither decided nor covered by
            scheduler work.
    """
    refusal = factory.scheduler.leases.verify_resume_coverage(coordination_token=coordination_token)
    if refusal is None:
        return
    raise AuditIntegrityError(
        f"Resume of run {coordination_token.run_id!r} refused: {refusal.token_count} token(s) have no completed "
        "outcome, no durable scheduler work item and no open producing item; resume re-drives only scheduler work "
        "and never re-derives a "
        f"row, so it cannot account for them. First token id(s): {', '.join(refusal.first_token_ids)}. "
        "Recorded as a resume_refused coordination event; nothing was re-driven."
    )


def _resume_failure_result_from_baseline(
    run_id: str,
    *,
    baseline: ExecutionCounters | None,
    partial_result: RunResult,
) -> RunResult | None:
    """Build the FAILED resume's live result from pre-resume audit + resume-local partials.

    The FAILED ceremony reads only ``rows_processed`` from this result; its
    outcome counts come from the audit after the FAILED stamp. The processing
    loop limits the partial count to the ingested rows left after the baseline.

    ``None`` when the baseline read degraded: the resume-local partial alone is
    not a cumulative count, so the ceremony gets no live result and its summary
    reads the audit after the FAILED stamp, or reports the counts as unknown.
    """
    if baseline is None:
        return None

    counters = ExecutionCounters(
        rows_processed=baseline.rows_processed + partial_result.rows_processed,
        rows_succeeded=baseline.rows_succeeded + partial_result.rows_succeeded,
        rows_failed=baseline.rows_failed + partial_result.rows_failed,
        rows_routed_success=baseline.rows_routed_success + partial_result.rows_routed_success,
        rows_routed_failure=baseline.rows_routed_failure + partial_result.rows_routed_failure,
        rows_quarantined=baseline.rows_quarantined + partial_result.rows_quarantined,
        rows_forked=baseline.rows_forked + partial_result.rows_forked,
        rows_coalesced=baseline.rows_coalesced + partial_result.rows_coalesced,
        rows_coalesce_failed=baseline.rows_coalesce_failed + partial_result.rows_coalesce_failed,
        collector_groups_failed=baseline.collector_groups_failed + partial_result.collector_groups_failed,
        rows_expanded=baseline.rows_expanded + partial_result.rows_expanded,
        rows_buffered=baseline.rows_buffered + partial_result.rows_buffered,
        rows_diverted=baseline.rows_diverted + partial_result.rows_diverted,
        rows_sent_to_fallback=baseline.rows_sent_to_fallback + partial_result.rows_sent_to_fallback,
    )
    counters.routed_destinations.update(baseline.routed_destinations)
    counters.routed_destinations.update(partial_result.routed_destinations)
    return counters.to_run_result(run_id, RunStatus.FAILED)


def _derive_resume_failure_counter_baseline(factory: RecorderFactory, run_id: str) -> ExecutionCounters | None:
    """Best-effort counter baseline for FAILED resume ceremony enrichment."""
    try:
        _terminal_status, counters = derive_resume_terminal_status_from_audit(factory, run_id)
    except OperationalError:
        # Transient DB contention while reading the audit-cumulative baseline:
        # record the degradation and return None; the FAILED ceremony then gets
        # no live result and its summary reads the audit after the stamp, or
        # reports the counts as unknown. Corruption/invariant
        # signals from the derive (AuditIntegrityError,
        # OrchestrationInvariantError) must propagate — substituting partial
        # counters for them would report a wrong-but-plausible FAILED result
        # over an untrustworthy audit trail.
        logger.warning(
            "Resume failure-counter baseline read hit transient DB contention for run %r; "
            "FAILED ceremony gets no live result and its summary reads the audit after the stamp",
            run_id,
            exc_info=True,
        )
        return None
    return counters


@dataclass(frozen=True, slots=True)
class _ResumeAuditSnapshot:
    """READ-ONLY resume reconstruction results, assembled BEFORE the seat CAS.

    ``reconstruct_resume_state`` used to interleave read-only reconstruction
    (manifest drift, source-lifecycle completeness, per-source name/lifecycle
    maps) with durable mutation (the leadership CAS and incomplete-batch
    rewrite) in one method, so a reader could not tell read from write at the
    boundary (elspeth-e4f1eb6038). This snapshot is the output of the read-only
    stage: every field is derived from read-only audit/recovery queries and
    NOTHING here has mutated durable state. The caller composes the durable
    stages (``_acquire_resume_leadership``, ``_repair_resume_batches``, the
    undecided-FAILED requeue) on top of it, in order.

    Every field this snapshot carries is topology-stable — fixed at run start
    and never mutated by row-level processing (the runtime-VAL manifest, the
    per-source name/lifecycle maps) — so reading it before the seat CAS is
    sound. The resume work itself (the run's non-terminal scheduler items) is
    never read here: a competing resume leader mutates it, so it is read by the
    processor under leadership exclusivity.
    """

    factory: RecorderFactory
    recovery: RecoveryManager
    run_id: str
    worker_id: str
    source_names_by_source: Mapping[NodeID, str]
    source_lifecycle_by_source: Mapping[NodeID, str]
    payload_binding: PayloadBinding | None = None

    def __post_init__(self) -> None:
        freeze_fields(
            self,
            "source_names_by_source",
            "source_lifecycle_by_source",
        )


class ResumeCoordinator:
    """Resume-path orchestration extracted from ``Orchestrator``.

    Composes the module-level resume helpers (``setup_resume_context`` and
    ``run_resume_processing_loop``) into the full resume flow: reconstruct
    resume state from the audit trail, re-drive the run's durable scheduler
    work, and finalize the run with audit-derived terminal status. The Orchestrator
    delegates its public ``resume()`` here.
    """

    def __init__(
        self,
        *,
        db: LandscapeDB,
        events: EventBusProtocol,
        ceremony: RunCeremony,
        checkpoints: CheckpointCoordinator,
        context_factory: RunContextFactory,
        sink_flush: SinkFlushCoordinator,
        span_factory: SpanFactory,
        checkpoint_manager: CheckpointManager | None,
        rate_limit_policy: RateLimitPolicy = NO_RATE_LIMIT_REGISTRY,
    ) -> None:
        self._db = db
        self._events = events
        self._ceremony = ceremony
        self._checkpoints = checkpoints
        self._context_factory = context_factory
        self._sink_flush = sink_flush
        self._span_factory = span_factory
        self._checkpoint_manager = checkpoint_manager
        self._rate_limit_policy = rate_limit_policy

    def reconstruct_resume_state(
        self,
        resume_point: ResumePoint,
        payload_store: PayloadStore,
        *,
        worker_id: str | None = None,
        payload_dependencies: PayloadDependencyPlan | None = None,
        payload_policy: RunPayloadPolicy | None = None,
        pre_effect_guard: Callable[[], None] | None = None,
        on_resume_point_refreshed: Callable[[ResumePoint], None] | None = None,
        resumed_by_admitting_service: bool = False,
        check_coordination_latch: Callable[[], None] | None,
        store_unanswered: StoreUnansweredPolicy = StoreUnansweredPolicy.FAIL,
    ) -> ResumeState:
        """Reconstruct state needed to process resumed rows.

        Creates a fresh factory, validates resumability (read-only), then —
        as the resume path's FIRST durable act (epoch 21, ADR-030 §B.4) —
        executes the seat-acquisition CAS ``acquire_run_leadership``: one
        BEGIN IMMEDIATE transaction carrying the seat takeover, the
        FAILED/INTERRUPTED→RUNNING run-status flip, and the identity-eviction
        of the deposed leader. A CAS loser is refused with
        ``NonResumableRunError`` and ZERO mutation — this closes the
        documented resume TOCTOU. Only after winning the seat does this
        method rewrite incomplete batches. (Barrier state is NOT restored
        here — that happens at processor construction, which rebuilds
        executors from journal BLOCKED rows plus checkpoint scalars.)

        Args:
            resume_point: ResumePoint from RecoveryManager.get_resume_point()
            payload_store: PayloadStore for retrieving row data
            worker_id: §A.1 worker identity minted by ``resume()``;
                self-minted when None (direct repository-level callers).

        Returns:
            ResumeState with all reconstruction results, including the
            leader ``coordination_token`` minted by the takeover CAS.

        Raises:
            OrchestrationInvariantError: If checkpoint_manager is missing or the audit
                trail lacks a schema contract.
            NonResumableRunError: If the resume checkpoint format is incompatible.
            NonResumableRunError: If the seat CAS loses to a live leader.
            AuditIntegrityError: If the run is terminally successful
                (immutable-success durable backstop inside the CAS).
        """
        format_check = CheckpointCompatibilityValidator().validate_format_version(resume_point.checkpoint)
        if not format_check.can_resume:
            assert format_check.reason is not None
            assert format_check.cause is not None
            raise NonResumableRunError(resume_point.checkpoint.run_id, format_check.reason, cause=format_check.cause)

        # Stage 1 — READ-ONLY reconstruction (no durable mutation).
        binding = self._resume_payload_binding(resume_point.checkpoint.run_id, payload_store)
        # The raw filesystem port is only a locator. Wait for leadership
        # before constructing any durable reader or writer for this worker.
        snapshot = self._load_resume_audit_snapshot(
            resume_point, payload_store if binding is None else None, worker_id=worker_id, payload_binding=binding
        )

        # Stage 2 — THE FIRST DURABLE ACT: the seat-acquisition CAS (epoch 21,
        # ADR-030 §B.4 — TOCTOU closure). A CAS loser raises NonResumableRunError
        # with zero mutation. See _acquire_resume_leadership.
        reconstruction_start_time = time.perf_counter()
        try:
            coordination_token = self._acquire_resume_leadership(snapshot, resumed_by_admitting_service=resumed_by_admitting_service)
        except START_STOPS as exc:
            raise RunStartStoppedError(snapshot.run_id, stage="takeover") from exc

        if pre_effect_guard is not None:
            try:
                pre_effect_guard()
            except BaseException:
                with best_effort("Release resume seat after pre-effect refusal", run_id=snapshot.run_id):
                    snapshot.factory.run_coordination.release_seat(token=coordination_token)
                raise

        try:
            # The previous leader may have advanced its checkpoint between
            # our advisory read and the CAS. Refresh all source state under
            # the winning authority, and restore scalars from that same point.
            if self._checkpoint_manager is None:
                raise OrchestrationInvariantError("CheckpointManager is required for resume")
            latest = self._checkpoint_manager.get_latest_checkpoint(snapshot.run_id)
            if latest is None:
                raise NonResumableRunError(
                    snapshot.run_id,
                    "checkpoint disappeared before leadership acquisition",
                    cause=ResumeRefusalCause.CHECKPOINT_MISSING,
                )
            if latest.checkpoint_id != resume_point.checkpoint.checkpoint_id:
                format_check = CheckpointCompatibilityValidator().validate_format_version(latest)
                if not format_check.can_resume:
                    assert format_check.reason is not None
                    assert format_check.cause is not None
                    raise NonResumableRunError(snapshot.run_id, format_check.reason, cause=format_check.cause)
                if latest.full_topology_hash != resume_point.checkpoint.full_topology_hash:
                    raise NonResumableRunError(
                        snapshot.run_id,
                        "checkpoint topology changed before leadership acquisition",
                        cause=ResumeRefusalCause.CHECKPOINT_TOPOLOGY_CHANGED,
                    )
                resume_point = ResumePoint(
                    checkpoint=latest,
                    sequence_number=latest.sequence_number,
                    barrier_scalars=snapshot.recovery._restore_barrier_scalars(latest),
                )
            if binding is not None:
                if require_ready_payload_root(self._db, binding.root) != binding:
                    raise PayloadAdmissionError("Payload binding changed during checkpoint takeover")
                payload_store = RunPayloadStore.resume(
                    self._db,
                    binding=binding,
                    token=coordination_token,
                    dependencies=payload_dependencies,
                    policy=payload_policy,
                )
            snapshot = self._load_resume_audit_snapshot(resume_point, payload_store, worker_id=snapshot.worker_id, payload_binding=binding)
            if on_resume_point_refreshed is not None:
                on_resume_point_refreshed(resume_point)

            # Stage 3 — only the seat winner may rewrite incomplete batches.
            batch_id_remap, has_restored_barrier_work = self._repair_resume_batches(snapshot, coordination_token=coordination_token)
            # Stage 3b — a claim that died on an exception mid-row left its item
            # FAILED with no outcome. Return it to READY (a recorded
            # resume_requeue_failed event) so the scheduler drain re-drives it
            # at the collision-free claim base; decided FAILED items stay.
            snapshot.factory.scheduler.leases.requeue_undecided_failed_work(coordination_token=coordination_token)

            return ResumeState(
                factory=snapshot.factory,
                run_id=snapshot.run_id,
                source_names_by_source=snapshot.source_names_by_source,
                source_lifecycle_by_source=snapshot.source_lifecycle_by_source,
                has_restored_barrier_work=has_restored_barrier_work,
                batch_id_remap=batch_id_remap,
                coordination_token=coordination_token,
            )
        except BaseException as caught:
            limit_waits(self._db.engine)
            stopped = interrupted_run(snapshot.run_id) if isinstance(caught, START_STOPS) else None
            # resume() cannot own this cleanup: no ResumeState has returned to
            # it yet. Direct reconstruction callers have the same obligation.
            # No heartbeat or trace scope has started during reconstruction.
            finalization = RunFinalization()
            caller_authority = CallerAuthorityGuard(check_coordination_latch)
            left_for_successor = False
            try:
                try:
                    # The same two questions as in resume()'s own handler,
                    # before anything is recorded: does the caller still own
                    # the run, and did the audit database give no answer.
                    caller_authority.ask_before_stamp(caught)
                    left_for_successor = leaves_run_for_successor(
                        store_unanswered,
                        caught,
                        snapshot.source_lifecycle_by_source,
                        run_id=snapshot.run_id,
                        heartbeat_failure=None,
                    )
                    if not left_for_successor:
                        with best_effort("Failure ceremony during resume reconstruction", run_id=snapshot.run_id):
                            if stopped is not None:
                                self._ceremony.emit_interrupted_ceremony(
                                    snapshot.run_id,
                                    snapshot.factory,
                                    stopped,
                                    reconstruction_start_time,
                                    finalization=finalization,
                                    coordination_token=coordination_token,
                                )
                            else:
                                self._ceremony.emit_failed_ceremony(
                                    snapshot.run_id,
                                    snapshot.factory,
                                    reconstruction_start_time,
                                    finalization=finalization,
                                    coordination_token=coordination_token,
                                )
                finally:
                    finalization.release(
                        snapshot.factory,
                        coordination_token=coordination_token,
                        authority_lost=caller_authority.lost,
                        left_for_successor=left_for_successor,
                    )
            finally:
                self._ceremony.safe_flush_telemetry()
            if stopped is not None:
                raise stopped from caught
            raise

    def _load_resume_audit_snapshot(
        self,
        resume_point: ResumePoint,
        payload_store: PayloadStore | None,
        *,
        worker_id: str | None,
        payload_binding: PayloadBinding | None,
    ) -> _ResumeAuditSnapshot:
        """READ-ONLY resume reconstruction (elspeth-e4f1eb6038 stage 1).

        Create a fresh factory, verify resumability (runtime-VAL manifest drift
        + source-lifecycle completeness), and reconstruct the per-source
        name/lifecycle maps. Performs NO durable mutation — the seat CAS
        (``_acquire_resume_leadership``) and batch repair
        (``_repair_resume_batches``) run in the caller AFTER this returns. Incomplete-source refusal is
        an operator-facing "start fresh" outcome (a leaderless run is then
        finalized with ``elspeth abandon``, engine/orchestrator/abandon.py);
        it must not strand the run as RUNNING or rewrite retry batches merely
        because the operator probed resume.
        """
        run_id = resume_point.checkpoint.run_id
        worker_id = worker_id or mint_worker_id(run_id)

        factory = RecorderFactory(self._db, payload_store=payload_store)

        from elspeth.core.checkpoint import RecoveryManager

        if self._checkpoint_manager is None:
            raise OrchestrationInvariantError(
                "CheckpointManager is required for resume - Orchestrator must be initialized with checkpoint_manager"
            )
        recovery = RecoveryManager(self._db, self._checkpoint_manager)

        # Resume re-drives persisted scheduler payloads through NullSource rather
        # than re-opening the original source plugin, so source-boundary evidence
        # is inherited from the original run. That is only sound if the current
        # declaration-contract and Tier-1 registries still exactly match the
        # manifest captured at original run start.
        recorded_runtime_val_manifest = factory.run_lifecycle.get_runtime_val_manifest(run_id)
        current_runtime_val_manifest = canonical_json(build_runtime_val_manifest())
        if current_runtime_val_manifest != recorded_runtime_val_manifest:
            raise NonResumableRunError(
                run_id,
                "This run cannot continue because ELSPETH's contract code changed since it started. "
                "Restart the pipeline from the beginning.",
                cause=ResumeRefusalCause.RUNTIME_VAL_MANIFEST_CHANGED,
            )

        # ADR-025 §3 Decision 5 (G6): schema contracts are plural-by-source and
        # live exclusively in ``run_sources``. ``verify_contract_integrity``
        # (called via ``can_resume`` → ``get_resume_point`` before this method
        # runs) already raises ``EmptyResumeStateError`` when ``run_sources`` is
        # empty, so by the time we land here every declared source has a contract
        # record. We still assert the postcondition defensively against future
        # call-path changes: an empty map at resume time is Tier-1 audit corruption.
        # Source-lifecycle completeness runs through the SAME shared gate as
        # the advisory can_resume() (elspeth-1f5b83cd28) so the two surfaces
        # cannot drift; this enforcing arm turns the verdict into the
        # operator-facing IncompleteSourceResumeError.
        lifecycle_gate = check_source_lifecycle_resumable(self._db, run_id)
        if not lifecycle_gate.lifecycle_by_source:
            raise EmptyResumeStateError(run_id=run_id)
        if lifecycle_gate.incomplete_sources:
            raise IncompleteSourceResumeError(run_id, lifecycle_gate.incomplete_sources)

        # Only topology-stable reconstruction (the name/lifecycle maps below)
        # stays pre-CAS; the run's scheduler work is read under leadership.
        source_records = factory.run_lifecycle.get_run_source_resume_records(run_id)
        source_names_by_source: dict[NodeID, str] = {}
        source_lifecycle_by_source: dict[NodeID, str] = {}
        for raw_source_node_id, source_record in source_records.items():
            source_node_id = NodeID(str(raw_source_node_id))
            source_names_by_source[source_node_id] = str(source_record.source_name)
            source_lifecycle_by_source[source_node_id] = str(source_record.lifecycle_state)

        return _ResumeAuditSnapshot(
            factory=factory,
            recovery=recovery,
            run_id=run_id,
            worker_id=worker_id,
            source_names_by_source=source_names_by_source,
            source_lifecycle_by_source=source_lifecycle_by_source,
            payload_binding=payload_binding,
        )

    def _resume_payload_binding(self, run_id: str, payload_store: PayloadStore) -> PayloadBinding | None:
        """Refuse an incompatible port or unstarted permit without provisioning or claiming a seat."""
        run, permit = runs_table.c, run_start_admissions_table.c
        with self._db.read_only_connection() as conn:
            row = conn.execute(
                select(run.payload_mode, permit.state)
                .outerjoin(run_start_admissions_table, permit.run_id == run.run_id)
                .where(run.run_id == run_id)
            ).one_or_none()
        if row is None or row.state not in (None, RunStartAdmissionState.EXECUTING):
            raise PayloadAdmissionError("Checkpoint resume requires an executable run with retained payloads")
        if row.payload_mode == PayloadRunMode.AUDIT_ONLY and row.state is None and isinstance(payload_store, EphemeralPayloadStore):
            return None
        if row.payload_mode == PayloadRunMode.RUNNABLE and isinstance(payload_store, FilesystemPayloadStore):
            return require_ready_payload_root(self._db, payload_store.base_path)
        raise PayloadAdmissionError("Checkpoint resume requires the payload store admitted for this run")

    def _acquire_resume_leadership(self, snapshot: _ResumeAuditSnapshot, *, resumed_by_admitting_service: bool) -> CoordinationToken:
        """THE FIRST DURABLE ACT of resume (epoch 21, ADR-030 §B.4 — TOCTOU
        closure): the seat-acquisition CAS. One BEGIN IMMEDIATE transaction =
        seat takeover (leader_epoch+1) + the FAILED/INTERRUPTED→RUNNING
        run-status flip (which subsumed the old update_run_status(RUNNING)
        first-durable-write) + identity-eviction of the deposed leader +
        leader_acquire/worker_register/worker_evict events. A CAS loser raises
        NonResumableRunError with zero mutation; a terminally-successful run is
        refused by the immutable-success durable backstop (AuditIntegrityError);
        a held WAL write lock surfaces as the operator-actionable
        WriteLockHeldError carrying structured registered-worker forensics.
        """
        return repeat_while_held(
            self._db,
            lambda: snapshot.factory.run_coordination.acquire_run_leadership(
                run_id=snapshot.run_id,
                worker_id=snapshot.worker_id,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                entry_point="resume",
                payload_binding=snapshot.payload_binding,
                resumed_by_admitting_service=resumed_by_admitting_service,
            ),
            policy=RunPayloadPolicy(),
        )

    def _repair_resume_batches(
        self, snapshot: _ResumeAuditSnapshot, *, coordination_token: CoordinationToken
    ) -> tuple[Mapping[str, str], bool]:
        """Durable post-CAS repair — runs strictly AFTER
        ``_acquire_resume_leadership`` (only the seat winner may rewrite retry
        batches).

        Rewrites incomplete batches — the returned old→retry batch_id mapping
        feeds the processor's journal-based barrier restore (BUFFERED
        token_outcomes still carry the dead original batch ids after a
        flush-interrupting crash) — and reports whether the scheduler journal
        carries BLOCKED barrier rows. (F1: barrier restore itself runs in
        PROCESSOR CONSTRUCTION; a run whose remaining work all sits at barriers
        must still run the processing path so the restored buffers flush, so the
        resume quiescence gate consults this flag.)
        """
        batch_id_remap = handle_incomplete_batches(snapshot.factory.execution, coordination_token=coordination_token)
        has_restored_barrier_work = snapshot.recovery.count_blocked_barrier_items(snapshot.run_id) > 0
        return batch_id_remap, has_restored_barrier_work

    def _finalize_successful_resume(
        self,
        *,
        factory: RecorderFactory,
        run_id: str,
        graph: ExecutionGraph,
        coordination_token: CoordinationToken,
        heartbeat: RunHeartbeatThread,
        finalization: RunFinalization,
        duration_seconds: float,
    ) -> RunResult:
        """Complete the shared successful-resume ceremony."""
        # Durable post-condition, same as the fresh-run path
        # (elspeth-76e936568e): no bound group converged unsettled. Raises
        # before the terminal status is derived, so it takes the resume
        # failure ceremony like sweep_deferred_invariants_or_crash.
        assert_bound_groups_settled_from_audit(self._db, run_id, graph)
        terminal_status, audit_counters = derive_resume_terminal_status_from_audit(factory, run_id)
        rows_discarded_by_source = factory.run_status_projection.count_rows_discarded_by_source(run_id)
        heartbeat.check_and_raise()
        finalization.finalize(factory, terminal_status, coordination_token=coordination_token)
        result = audit_counters.to_run_result(run_id, terminal_status)

        # Delete checkpoints on successful completion. LEADER WORK: the
        # delete is epoch-fenced (ADR-030 §C.4 row 5) and must run BEFORE
        # the seat release vacates the fence's CAS target.
        with cleanup_after_the_end(run_id):
            self._checkpoints.delete_checkpoints(coordination_token=coordination_token)

        # ADR-030 §A.3: stop the heartbeat thread BEFORE releasing the
        # seat — the thread must not beat the seat after it is vacated.
        finalization.stop_heartbeat(heartbeat)

        # Seat hygiene (ADR-030 §D): release the seat AFTER the terminal
        # finalize succeeded. Best-effort.
        finalization.release(factory, coordination_token=coordination_token)

        heartbeat.raise_fatal_failure()

        self._ceremony.emit_run_finished(
            run_id=run_id,
            status=terminal_status,
            row_count=result.rows_processed,
            duration_seconds=duration_seconds,
        )

        cli_status, exit_code = cli_completion_for(terminal_status)
        self._ceremony.emit_run_summary(
            run_id=run_id,
            status=cli_status,
            rows_processed=result.rows_processed,
            rows_succeeded=result.rows_succeeded,
            rows_failed=result.rows_failed,
            rows_quarantined=result.rows_quarantined,
            rows_sent_to_fallback=result.rows_sent_to_fallback,
            rows_split_or_combined=result.rows_split_or_combined,
            rows_discarded_by_source=rows_discarded_by_source,
            duration_seconds=duration_seconds,
            exit_code=exit_code,
            rows_routed_success=result.rows_routed_success,
            rows_routed_failure=result.rows_routed_failure,
            routed_destinations=result.routed_destinations,
            collector_groups_failed=result.collector_groups_failed,
            sources_cut_short=result.sources_cut_short,
        )

        return result

    def resume(
        self,
        resume_point: ResumePoint,
        config: PipelineConfig,
        graph: ExecutionGraph,
        *,
        payload_store: PayloadStore,
        payload_policy: RunPayloadPolicy | None = None,
        settings: ElspethSettings | None = None,
        shutdown_event: threading.Event | None = None,
        pre_effect_guard: Callable[[], None] | None = None,
        check_coordination_latch: Callable[[], None] | None,
        stop_cause: Callable[[], StopCause] | None,
        stop_ends_waits: Callable[[], bool] | None = None,
        resumed_by_admitting_service: bool = False,
        store_unanswered: StoreUnansweredPolicy = StoreUnansweredPolicy.FAIL,
    ) -> RunResult:
        """Resume a failed run from a checkpoint.

        STATELESS: Like run(), creates fresh factory and processor internally.
        This mirrors the reality that recovery happens in a new process.

        Args:
            resume_point: ResumePoint from RecoveryManager.get_resume_point()
            config: Same PipelineConfig used for original run()
            graph: Same ExecutionGraph used for original run()
            payload_store: PayloadStore for retrieving row data (required)
            settings: Full settings (optional, for retry config etc.)

        Returns:
            RunResult with recovery outcome

        Raises:
            OrchestrationInvariantError: If payload_store is missing.
        """
        if payload_store is None:
            raise OrchestrationInvariantError("payload_store is required for resume - row data must be retrieved from stored payloads")

        # ---- resume() entry guard (elspeth-2f23292372, operator option b) ----
        # resume() historically trusted callers to honor the ADVISORY
        # RecoveryManager.can_resume() and never re-checked run status itself,
        # so a competing resume against a RUNNING run was ADMITTED. Re-check
        # here via the SAME shared implementation can_resume() uses, BEFORE
        # the first mutation. The RUNNING arm's live-seat precision (§B.3:
        # naming the incumbent + `elspeth join` direction) lives INSIDE
        # check_run_status_resumable so the advisory and enforcing surfaces
        # never drift.
        #
        # Terminal-run arm (epoch 21, ADR-030 §H test #1 flip): the
        # immutable-success family (COMPLETED / COMPLETED_WITH_FAILURES /
        # EMPTY) is now refused HERE, at the entry guard, with a "Run is
        # terminal" NonResumableRunError — the designed loser-after-winner
        # contract. The durable immutability guards stay BENEATH as the
        # backstop (the immutable-success arm inside the
        # acquire_run_leadership takeover CAS, and update_run_status /
        # complete_run's conditional UPDATEs — independently pinned in
        # tests/unit/core/landscape/), so a caller that skips this guard
        # still cannot mutate a successful terminal run.
        #
        # The old TOCTOU residual (two resumes both observing FAILED here) is
        # CLOSED at epoch 21: the first durable act of resume() is the
        # seat-acquisition CAS in reconstruct_resume_state — exactly one of
        # two racing resumes commits it; the loser is refused with zero
        # mutation. Check-then-act at THIS guard is therefore acceptable —
        # the leadership CAS is the arbiter (design §B.3).
        guarded_run_id = resume_point.checkpoint.run_id
        run_status, status_check = check_run_status_resumable(self._db, guarded_run_id, rate_limit_policy=self._rate_limit_policy)
        if not status_check.can_resume:
            assert status_check.reason is not None and status_check.cause is not None
            if status_check.cause is ResumeRefusalCause.NON_LIVE_RUN:
                raise OrchestrationInvariantError(status_check.reason)
            if run_status is not None and run_status in _IMMUTABLE_SUCCESS_RUN_STATUSES:
                refusal_reason = f"Run is terminal (status {run_status.value!r}); successful terminal runs are immutable"
            else:
                refusal_reason = status_check.reason
            raise NonResumableRunError(guarded_run_id, refusal_reason, cause=status_check.cause)

        runtime_mode = configured_run_mode(config, settings)
        if runtime_mode.mode is not RunMode.LIVE:
            raise OrchestrationInvariantError(f"Resume requires live mode, received {runtime_mode.mode.value}")
        version_check = check_run_canonical_version_resumable(self._db, guarded_run_id)
        if not version_check.can_resume:
            assert version_check.reason is not None and version_check.cause is not None
            raise NonResumableRunError(
                guarded_run_id,
                version_check.reason,
                cause=version_check.cause,
            )

        # Engine-owned nodes also record the release in their plugin metadata.
        # Report the restart requirement before comparing individual nodes.
        engine_check = check_run_engine_version_resumable(self._db, guarded_run_id)
        if not engine_check.can_resume:
            assert engine_check.reason is not None and engine_check.cause is not None
            raise NonResumableRunError(guarded_run_id, engine_check.reason, cause=engine_check.cause)

        # ---- resume() entry guard, part 2: checkpoint currency + topology ----
        # (elspeth-5129406607) RecoveryManager.get_resume_point() is ADVISORY
        # like can_resume() — a caller may hand-build a ResumePoint — so
        # re-verify at the enforcing boundary that (a) the supplied checkpoint
        # is the run's LATEST resume baseline (resuming a superseded one would
        # replay work the run has already progressed past) and (b) the stored
        # latest checkpoint's recorded topology matches the graph this resume
        # runs under (one run_id = one configuration). The topology check must
        # use the database-loaded latest checkpoint, not caller-supplied
        # checkpoint fields from a hand-built ResumePoint. Both are READ-ONLY
        # refusals fired before the first mutation (prepare_for_run /
        # rebase_sequence / the seat CAS in reconstruct_resume_state),
        # mirroring the status guard above. Format incompatibility is refused
        # by the validator below; corrupt persisted checkpoint data propagates.
        if self._checkpoint_manager is None:
            raise OrchestrationInvariantError(
                "CheckpointManager is required for resume - Orchestrator must be initialized with checkpoint_manager"
            )
        latest_checkpoint = self._checkpoint_manager.get_latest_checkpoint(guarded_run_id)
        if latest_checkpoint is None:
            raise NonResumableRunError(
                guarded_run_id,
                "run has no checkpoint rows; the supplied resume point cannot be validated as the run's resume baseline",
                cause=ResumeRefusalCause.CHECKPOINT_MISSING,
            )
        if (
            latest_checkpoint.checkpoint_id != resume_point.checkpoint.checkpoint_id
            or latest_checkpoint.sequence_number != resume_point.sequence_number
        ):
            raise NonResumableRunError(
                guarded_run_id,
                f"supplied checkpoint '{resume_point.checkpoint.checkpoint_id}' (sequence {resume_point.sequence_number}) "
                f"is not the run's latest resume point '{latest_checkpoint.checkpoint_id}' "
                f"(sequence {latest_checkpoint.sequence_number})",
                cause=ResumeRefusalCause.CHECKPOINT_NOT_LATEST,
            )
        topology_check = CheckpointCompatibilityValidator().validate(latest_checkpoint, graph)
        if not topology_check.can_resume:
            assert topology_check.reason is not None and topology_check.cause is not None
            raise NonResumableRunError(
                guarded_run_id,
                topology_check.reason,
                cause=topology_check.cause,
            )

        resume_factory = RecorderFactory(self._db)
        implementation_check = check_implementation_compatibility(resume_factory, guarded_run_id, config, graph)
        if not implementation_check.can_resume:
            assert implementation_check.reason is not None
            assert implementation_check.cause is not None
            raise NonResumableRunError(guarded_run_id, implementation_check.reason, cause=implementation_check.cause)

        for sink_name, sink in config.sinks.items():
            if sink.needs_resume_field_resolution:
                target = check_original_header_output_for_resume(
                    resume_factory,
                    guarded_run_id,
                    graph.get_sink_id_map()[SinkName(sink_name)],
                    sink,
                    effect_mode=config.sink_effect_modes[sink_name],
                    graph=graph,
                )
                if not target.valid:
                    raise ValueError(f"Cannot resume with sink {sink_name!r}: {target.error_message}")

        # ---- resume() entry guard, part 3: group satisfiability (spec §8) ----
        # SAME shared implementation as the advisory can_resume() — the
        # check_source_lifecycle_resumable two-surface precedent
        # (elspeth-1f5b83cd28). READ-ONLY refusal before the first mutation
        # (prepare_for_run / rebase_sequence / the seat CAS): a bound-group
        # member that is terminal without settlement can never settle, so the
        # resumed run would wedge at its closer forever (ADR-042 D4). ENTRY
        # mode accepts a member a failed inner group still owes a loss: the
        # first intake pass after the restore parks and stages it.
        settlement_bindings = group_binding_view_from_graph(graph)
        group_gate = check_group_satisfiability_resumable(self._db, guarded_run_id, settlement_bindings, mode=GroupSatisfiabilityMode.ENTRY)
        if not group_gate.check.can_resume:
            raise GroupUnsatisfiableResumeError(guarded_run_id, group_gate.unsatisfiable_members)

        # ADR-010 §Decision 3: freeze both registries at bootstrap, mirroring
        # run(). Recovery happens in a new process — the module import chain
        # registers PassThroughDeclarationContract, but without this call the
        # registries are never frozen, leaving a window where
        # register_declaration_contract() could succeed post-bootstrap on the
        # resume path.
        prepare_for_run()

        self._checkpoints.rebase_sequence(resume_point.sequence_number)
        # §A.1: mint this process's single-use worker identity; the takeover
        # CAS inside reconstruct_resume_state registers it as the new leader
        # and returns the fencing token on ResumeState.
        resume_worker_id = mint_worker_id(resume_point.checkpoint.run_id)

        def accept_current_resume_point(current: ResumePoint) -> None:
            nonlocal resume_point
            resume_point = current
            self._checkpoints.rebase_sequence(current.sequence_number)

        caller_authority = CallerAuthorityGuard(check_coordination_latch)
        _heartbeat: RunHeartbeatThread | None = None

        def check_authority_while_waiting() -> None:
            # Before the heartbeat starts, only the caller can lose the run.
            if _heartbeat is not None:
                _heartbeat.check_and_raise()
            caller_authority.check()

        # The same wait policy as a fresh run, from the takeover on.
        lock_waits = RunLockWaits(
            self._db.engine, run_id=resume_point.checkpoint.run_id, stop=shutdown_event, check_authority=check_authority_while_waiting
        )
        lock_waits.start()
        try:
            state = self.reconstruct_resume_state(
                resume_point,
                payload_store,
                worker_id=resume_worker_id,
                payload_dependencies=PayloadDependencyPlan.from_graph(graph) if isinstance(payload_store, FilesystemPayloadStore) else None,
                payload_policy=payload_policy,
                pre_effect_guard=pre_effect_guard,
                on_resume_point_refreshed=accept_current_resume_point,
                resumed_by_admitting_service=resumed_by_admitting_service,
                check_coordination_latch=check_coordination_latch,
                store_unanswered=store_unanswered,
            )
            run_id = state.run_id
            factory = state.factory
            coordination_token = state.coordination_token
            # acquire_run_leadership always returns a token (or raises), so
            # coordination_token is never None at this point.  Assert here to
            # narrow the type for the heartbeat thread constructor (which requires
            # a non-optional CoordinationToken) and to surface bugs early.
            if coordination_token is None:
                raise OrchestrationInvariantError(
                    f"Resume for run '{state.run_id}': coordination_token is None after "
                    "reconstruct_resume_state — acquire_run_leadership must always return "
                    "a token or raise; a None result is an orchestration invariant violation."
                )
        except BaseException:
            lock_waits.end()
            raise
        resume_start_time = time.perf_counter()
        source_states = dict(state.source_lifecycle_by_source)

        def note_interrupted(source_id: NodeID) -> None:
            source_states[source_id] = RunSourceLifecycleState.INTERRUPTED.value

        finalization = RunFinalization()
        left_for_successor = False
        resume_failure_counter_baseline: ExecutionCounters | None = None
        prior_follower_results: Counter[FollowerResultFact] = Counter()
        trace_stack = ExitStack()
        # As in a fresh run: one rule for a stop, until the last write.
        until_the_last_write = ExitStack()
        try:
            if isinstance(payload_store, FilesystemPayloadStore):
                active = factory.payload_store
                if not isinstance(active, RunPayloadStore) or active.authority.token != coordination_token:
                    raise OrchestrationInvariantError("Checkpoint resume requires the winning leader's payload store")
                payload_store = active
            # Startup belongs to the cleanup boundary too: construction or
            # Thread.start() can fail after the resume has acquired its seat.
            answered_beats = AnsweredBeats()
            _heartbeat = RunHeartbeatThread(
                factory.run_coordination, member_token=coordination_token.membership, answered_beats=answered_beats
            )
            _heartbeat.start()

            def check_combined_coordination_latch() -> None:
                assert _heartbeat is not None
                _heartbeat.check_and_raise()
                caller_authority.check()

            check_combined_coordination_latch()
            # Interrupted counts are attempt-local. Take a bounded histogram
            # under the acquired seat before this leader starts processing.
            prior_follower_results.update(factory.scheduler.reads.follower_results(run_id=run_id))
            # The token reaches each fenced collaborator by value (ADR-048 §3).
            resume_checkpoint_id = resume_point.checkpoint.checkpoint_id
            shutdown_ctx = stop_signal_context(shutdown_event, stop_cause, ends_waits=lock_waits.second_signal)

            durable_run = factory.run_lifecycle.get_run(run_id)
            if durable_run is None:
                raise AuditIntegrityError(f"Cannot resume run {run_id!r}: durable run record is missing")
            trace_stack.enter_context(self._span_factory.trace_scope(run_id, durable_run.started_at))
            incomplete_sources = {
                state.source_names_by_source[source_node_id]: lifecycle_state
                for source_node_id, lifecycle_state in incomplete_source_states(state.source_lifecycle_by_source).items()
            }
            if incomplete_sources:
                raise IncompleteSourceResumeError(run_id, incomplete_sources)

            snapshot_rows, next_ingest_sequence = pending_source_snapshot_rows(
                factory,
                payload_store,
                self._db,
                run_id,
                config,
                graph,
            )

            # F1 QUIESCENCE GATE: the resume's work is the run's durable
            # scheduler work — journal BLOCKED barrier rows (RESTORED into
            # executor buffers at processor construction), READY/LEASED items,
            # and PENDING_SINK items (which the processor must reclaim to
            # reconcile the durable sink effect even when every leaf already
            # has a terminal outcome). Early-completing while any of it exists
            # would finalize the run and delete checkpoints WITHOUT
            # constructing the recovery processor. The no-work arm therefore
            # requires restored barrier work, the complete scheduler journal,
            # and any leader-pending zero-member collector groups to be
            # quiescent. Those groups have no child journal rows to inspect.
            # Only consult the journal when restored barriers are absent: once
            # they are present the processing path is already mandatory, so an
            # additional database query cannot change the branch decision.
            has_active_scheduler_work = not state.has_restored_barrier_work and factory.scheduler.count_active_work(run_id=run_id) > 0
            pending_empty_collector_groups: tuple[tuple[str, str], ...] = ()
            collector_groups_awaiting_verdict: tuple[CollectorGroupAwaitingVerdict, ...] = ()
            has_unadopted_group_loss = False
            has_owed_group_failure = False
            if not state.has_restored_barrier_work and not has_active_scheduler_work:
                require_all_opener_node_ids = tuple(
                    str(node_id)
                    for node_id, binding in graph.get_group_bindings().by_opener_node().items()
                    if binding.closer_kind is CloserKind.COLLECTOR and binding.policy == "require_all"
                )
                pending_empty_collector_groups = factory.barrier_restore.pending_empty_expansion_groups(
                    run_id=run_id,
                    opener_node_ids=require_all_opener_node_ids,
                )
                # A group known only to the loss ledger has no journal row
                # either; the restore rebuilds it and the first intake pass
                # closes it.
                collector_groups_awaiting_verdict = factory.barrier_restore.collector_groups_awaiting_verdict(
                    run_id=run_id,
                    closers=graph.get_group_bindings().collector_closers(),
                )
                # A loss no leader has adopted is replayed by the first intake
                # pass, whatever its closer and whatever the group's policy.
                has_unadopted_group_loss = bool(
                    factory.scheduler.list_unadopted_group_losses(run_id=run_id, verify_lineage=True, bindings=settlement_bindings)
                )
                # A failed inner group whose enclosing member has no loss yet
                # is owed one, and only the first intake pass parks and stages
                # it, so the run takes the processing path for it too.
                if not has_unadopted_group_loss:
                    has_owed_group_failure = GroupSettlementReads(
                        execution=factory.execution,
                        data_flow=factory.data_flow,
                        scheduler=factory.scheduler,
                        memoize_lineage_for_pass=True,
                    ).has_owed_group_failure(run_id=run_id, bindings=settlement_bindings, restore=factory.barrier_restore)
            has_owed_group_work = bool(
                pending_empty_collector_groups or collector_groups_awaiting_verdict or has_unadopted_group_loss or has_owed_group_failure
            )
            active_event, active_cause = until_the_last_write.enter_context(shutdown_ctx)
            until_the_last_write.enter_context(
                lock_waits.stopped_by(active_event, ends_waits=stop_ends_waits, tells=shutdown_event is None)
            )
            if state.has_restored_barrier_work or has_active_scheduler_work or has_owed_group_work or snapshot_rows:
                resume_failure_counter_baseline = _derive_resume_failure_counter_baseline(factory, run_id)
            else:
                check_combined_coordination_latch()
                # No work and no restored barrier holds: nothing remains for a
                # journal restore to mint, so the coverage check is complete here.
                refuse_unaccounted_resume(factory, coordination_token)
                factory.data_flow.sweep_deferred_invariants_or_crash(run_id)

                # No scheduler work remains - complete the run.
                #
                # Phase 2.2 (elspeth-0de989c56d): the resume's local counters
                # are 0 here because nothing was reprocessed, but the audit DB
                # carries the truth.  Aggregate token_outcomes to derive the
                # correct four-value terminal status and feed it to both the
                # Landscape finalize and the local RunResult.
                return self._finalize_successful_resume(
                    factory=factory,
                    run_id=run_id,
                    graph=graph,
                    coordination_token=coordination_token,
                    heartbeat=_heartbeat,
                    finalization=finalization,
                    duration_seconds=0.0,
                )

            check_combined_coordination_latch()
            # F1: bundle the journal-restore inputs (checkpoint scalars +
            # batch remap) for the processor's construction-time restore
            # sweep (BarrierRecoveryCoordinator.restore_from_journal).
            barrier_restore = BarrierJournalRestoreContext(
                resume_checkpoint_id=resume_checkpoint_id,
                barrier_scalars=resume_point.barrier_scalars,
                batch_id_remap=state.batch_id_remap,
            )
            # Return value (the loop's resume-local counters) is deliberately
            # unused: finalization derives everything from the audit trail
            # below (single bookkeeper, elspeth-7294de558e).
            self.process_resumed_rows(
                factory=factory,
                run_id=run_id,
                config=config,
                graph=graph,
                barrier_restore=barrier_restore,
                settings=settings,
                payload_store=payload_store,
                shutdown_event=active_event,
                coordination_token=coordination_token,
                answered_beats=answered_beats,
                check_coordination_latch=check_combined_coordination_latch,
                stop_cause=active_cause,
                source_snapshot_rows=snapshot_rows,
                on_source_interrupted=note_interrupted,
                next_ingest_sequence=next_ingest_sequence,
                baseline_rows_processed=None if resume_failure_counter_baseline is None else resume_failure_counter_baseline.rows_processed,
            )

            check_combined_coordination_latch()
            # 6. Complete the run with reproducibility grade
            # SUCCESS PATH: Must be inside try block so RunFinished is emitted
            # BEFORE the finally block flushes telemetry to exporters.
            # Fix: elspeth-rapid-sg0q — previously this was after the finally block,
            # meaning RunFinished was emitted after telemetry flush (never exported).
            #
            # F2 (resume-fork-reemit) — UNIFY both resume branches on the audit
            # trail.  This processing branch previously derived its
            # terminal status + counters from the resume loop's *local* counters
            # (only what THIS resume call reprocessed), so a resumed run's
            # RunResult disagreed field-for-field with an uninterrupted run
            # (e.g. a resumed 1-row 2-branch fork reported rows_succeeded=1,
            # rows_forked=0 instead of the cumulative 2, 1) — while the
            # no-work branch already reconstructed cumulative
            # counters from token_outcomes.  Both branches now finalize from the
            # SAME audit-derived cumulative (status, counters).
            #
            # ORDERING: this runs AFTER _process_resumed_rows returned, i.e.
            # after run_resume_processing_loop's end-of-source aggregation /
            # coalesce flushes, after flush_and_write_sinks recorded sink
            # diversions, and after sweep_deferred_invariants_or_crash — so every
            # outcome this resume wrote is committed and visible to the derive
            # query.  Deriving before those flushes commit would undercount.
            #
            # SINGLE BOOKKEEPER (elspeth-7294de558e): every counter field —
            # including rows_coalesce_failed — is now derived from the durable
            # audit trail. rows_coalesce_failed historically had no audit arm
            # (the coalesce-operation roll-up went to telemetry only) and was
            # GRAFTED here from the resume loop's live `result` counter, which
            # only saw failures during THIS resume's re-drive and forgot run-1
            # failures consumed before the interrupt. derive() now reconstructs
            # it cumulatively from the FAILED node_states _fail_pending writes
            # at the run's coalesce nodes (one barrier == one DISTINCT
            # (node, row) pair; see QueryRepository.count_failed_coalesce_
            # barrier_rows), so the audit-derived value IS the final value and
            # the terminal status is already a pure function of the final
            # counters — same construction as the uninterrupted path. Parity
            # pin: test_adr_019_resume_counter_parity.py::
            # test_resume_derives_rows_coalesce_failed_from_durable_audit
            # (resumed run_B == uninterrupted oracle run_A).
            return self._finalize_successful_resume(
                factory=factory,
                run_id=run_id,
                graph=graph,
                coordination_token=coordination_token,
                heartbeat=_heartbeat,
                finalization=finalization,
                duration_seconds=time.perf_counter() - resume_start_time,
            )
        except BaseException as caught:
            exc = interrupted_run(run_id) if isinstance(caught, LockWaitStopped) else caught
            if not isinstance(exc, GracefulShutdownError):
                # A failure is recorded with ordinary limits.
                until_the_last_write.close()
                lock_waits.limit()
                with best_effort("Stop resume heartbeat during failure", run_id=run_id):
                    finalization.stop_heartbeat(_heartbeat)
            pending = exc.original_error if isinstance(exc, _RunFailedWithPartialResultError) else exc
            caller_authority.raise_on_loss(pending)
            if finalization.status is RunStatus.RUNNING:
                # An ending is about to be recorded. The caller is asked once
                # more first. Then an audit database that gave no answer may
                # leave the run for a successor (unanswered_ending.py).
                caller_authority.ask_before_stamp(pending)
                left_for_successor = leaves_run_for_successor(
                    store_unanswered,
                    pending,
                    source_states,
                    run_id=run_id,
                    heartbeat_failure=finalization.heartbeat_failure(_heartbeat),
                )
            if finalization.status is RunStatus.RUNNING and not left_for_successor:
                if isinstance(exc, GracefulShutdownError):
                    with finalization.may_be_left_open(run_id), best_effort("Interrupted ceremony on resume", run_id=run_id):
                        self._ceremony.emit_interrupted_ceremony(
                            run_id,
                            factory,
                            exc,
                            resume_start_time,
                            finalization=finalization,
                            coordination_token=coordination_token,
                            prior_follower_results=prior_follower_results,
                        )
                else:
                    failed_result = None
                    if isinstance(exc, _RunFailedWithPartialResultError):
                        failed_result = _resume_failure_result_from_baseline(
                            run_id, baseline=resume_failure_counter_baseline, partial_result=exc.partial_result
                        )
                    with best_effort("Failure ceremony on resume", run_id=run_id):
                        self._ceremony.emit_failed_ceremony(
                            run_id,
                            factory,
                            resume_start_time,
                            failed_result,
                            finalization=finalization,
                            coordination_token=coordination_token,
                        )
            if isinstance(exc, _RunFailedWithPartialResultError):
                raise_keeping_own_links(exc.original_error.with_traceback(exc.original_traceback))
            if finalization.left_open_by is not None:
                raise exc from finalization.left_open_by
            if exc is not caught:
                raise exc from caught
            raise
        finally:
            try:
                with best_effort("Stop resume heartbeat during cleanup", run_id=run_id):
                    finalization.stop_heartbeat(_heartbeat)
                finalization.release(
                    factory,
                    coordination_token=coordination_token,
                    authority_lost=caller_authority.lost,
                    left_for_successor=left_for_successor,
                )
            finally:
                try:
                    until_the_last_write.close()
                finally:
                    lock_waits.end()
                    try:
                        self._ceremony.safe_flush_telemetry()
                    finally:
                        try:
                            trace_stack.close()
                        finally:
                            finalization.check_final_heartbeat(_heartbeat)

    def process_resumed_rows(
        self,
        factory: RecorderFactory,
        run_id: str,
        config: PipelineConfig,
        graph: ExecutionGraph,
        barrier_restore: BarrierJournalRestoreContext | None,
        settings: ElspethSettings | None = None,
        *,
        payload_store: PayloadStore,
        shutdown_event: threading.Event,
        coordination_token: CoordinationToken,
        answered_beats: AnsweredBeats,
        check_coordination_latch: Callable[[], None] | None,
        stop_cause: Callable[[], StopCause] | None,
        source_snapshot_rows: tuple[tuple[str, NodeID, int, SourceRow], ...] = (),
        on_source_interrupted: Callable[[NodeID], None] | None = None,
        next_ingest_sequence: int = 0,
        baseline_rows_processed: int | None = None,
    ) -> RunResult:
        """Re-drive a resumed run's durable scheduler work and restored barriers.

        ``coordination_token`` is the seat the resume takeover CAS returned;
        it reaches every checkpoint write as a parameter, by value
        (ADR-048 §3) — resume is leader-only, so there is no tokenless arm.

        Mirrors _execute_run() structure but with resume-specific divergences
        documented in the accounting block below. Returns RunStatus.RUNNING —
        the public resume() wrapper transitions to COMPLETED after finalize_run().
        """
        # ─────────────────────────────────────────────────────────────────
        # Divergence accounting: _process_resumed_rows vs _execute_run
        #
        # Source on_start():       Skipped (include_source_on_start=False)
        # Graph registration:     Loads from DB (setup_resume_context)
        # Row intake:             Re-drive ingested rows from durable scheduler
        #                         work. For a sealed snapshot, ingest any suffix
        #                         that had yet to enter the scheduler.
        # Field resolution:       Skipped (loaded from DB in original run)
        # Schema contract:        Skipped (each work item's payload carries its own)
        # operation_id lifecycle: Not applicable (no source track_operation)
        # Progress emission:      None (known gap — T24 follow-up)
        # Checkpointing:          Same post-sink + shutdown semantics as run()
        # ─────────────────────────────────────────────────────────────────

        self._checkpoints.set_active_graph(graph)
        try:
            # 1. Setup (loads graph artifacts from original run's DB records)
            artifacts = setup_resume_context(factory, run_id, config, graph)

            # 2. Initialize context + processor (source on_start skipped)
            run_ctx = self._context_factory.initialize_run_context(
                factory,
                run_id,
                config,
                graph,
                settings,
                artifacts,
                payload_store,
                include_source_on_start=False,
                barrier_restore=barrier_restore,
                shutdown_event=shutdown_event,
                coordination_token=coordination_token,
                answered_beats=answered_beats,
                check_coordination_latch=check_coordination_latch,
                stop_cause=stop_cause,
            )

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
            loop_ctx.peer_drain = make_peer_drain(loop_ctx, shutdown_event, check_coordination_latch)
            preflight_retry_manager = RetryManager(
                RuntimeRetryConfig.from_settings(settings.retry if settings is not None else RetrySettings())
            )
            try:
                # The processor is built and the barrier journal restored (which
                # mints the work of committed coalesce/aggregation residuals):
                # every token must now be decided or covered before anything is
                # re-driven or written to a sink.
                refuse_unaccounted_resume(factory, coordination_token)
                latch = caller_latch(check_coordination_latch)

                def check_services() -> None:
                    run_transform_runtime_preflights(
                        factory,
                        run_id,
                        run_ctx.transforms,
                        run_ctx.ctx,
                        retry_manager=preflight_retry_manager,
                        require_closed_failure=True,
                        shutdown_event=shutdown_event,
                        check_coordination_latch=latch,
                    )

                try:
                    _repeat_checks(run_id, check_services, shutdown_event, latch)
                    loop_ctx.peer_drain.wait_for_rows_of_open_writes()
                except (GracefulShutdownError, RetryShutdownRequestedError) as stop:
                    # Restore may have remapped batches and rebuilt barrier
                    # scalars. Retain that state without dispatching work or
                    # entering the sink path merely to reach its checkpoint.
                    if check_coordination_latch is not None:
                        check_coordination_latch()
                    self._checkpoints.checkpoint_interrupted_progress(loop_ctx, coordination_token=coordination_token)
                    if isinstance(stop, RetryShutdownRequestedError):
                        raise interrupted_run(run_id) from stop
                    raise
            except BaseException as pending_exc:
                cleanup_plugins(config, run_ctx.ctx, include_source=False, pending_exc=pending_exc, started_transforms=run_ctx.transforms)
                raise

            cleanup_pending_exc: BaseException | None = None
            try:
                # 3. Process loop (resume path)
                if source_snapshot_rows:
                    # Existing scheduler/barrier work, including expired
                    # downtime deadlines, settles before any new source row
                    # may supply a missing member. EOF waits for the suffix.
                    run_resume_processing_loop(
                        loop_ctx,
                        shutdown_event=shutdown_event,
                        flush_end_of_input=False,
                        check_coordination_latch=check_coordination_latch,
                    )
                    snapshot_aggregations = dict(run_ctx.agg_transform_lookup)
                    snapshot_coalesce_nodes = dict(run_ctx.coalesce_node_map)
                quarantine_router = QuarantineRouter(ceremony=self._ceremony)
                for source_name, source_id, row_index, source_row in source_snapshot_rows:
                    if user_stop_requested(shutdown_event, check_coordination_latch=check_coordination_latch):
                        # This snapshot row and any after it are not ingested.
                        record_work_prevented(run_ctx.processor.work_prevented)
                        break
                    if check_coordination_latch is not None:
                        check_coordination_latch()
                    active_source = config.sources[source_name]
                    run_ctx.ctx.node_id = source_id
                    run_ctx.ctx.operation_id = None
                    if source_row.source_row_index is None:
                        raise AuditIntegrityError("Admitted source snapshot row has no source identity")
                    if source_row.is_quarantined:
                        result = quarantine_router.route(
                            run_id,
                            source_id,
                            source_row,
                            row_index,
                            source_row.source_row_index,
                            next_ingest_sequence,
                            artifacts.edge_map,
                            loop_ctx,
                            active_source=active_source,
                        )
                        results = [result]
                    else:
                        timeout_result = check_aggregation_timeouts(
                            config=config,
                            processor=run_ctx.processor,
                            ctx=run_ctx.ctx,
                            pending_tokens=loop_ctx.pending_tokens,
                            agg_transform_lookup=snapshot_aggregations,
                            check_coordination_latch=check_coordination_latch,
                        )
                        loop_ctx.counters.accumulate_flush_result(timeout_result)
                        results = run_ctx.processor.process_row(
                            row_index=row_index,
                            source_row=source_row,
                            transforms=config.transforms,
                            ctx=run_ctx.ctx,
                            source_node_id=source_id,
                            source_plugin=active_source,
                            on_source_interrupted=on_source_interrupted,
                            source_on_success=active_source.on_success,
                            source_row_index=source_row.source_row_index,
                            ingest_sequence=next_ingest_sequence,
                        )
                    next_ingest_sequence += 1
                    loop_ctx.counters.rows_processed += 1
                    accumulate_row_outcomes(results, loop_ctx.counters, loop_ctx.pending_tokens)
                    if source_row.is_quarantined:
                        timeout_result = check_aggregation_timeouts(
                            config=config,
                            processor=run_ctx.processor,
                            ctx=run_ctx.ctx,
                            pending_tokens=loop_ctx.pending_tokens,
                            agg_transform_lookup=snapshot_aggregations,
                            check_coordination_latch=check_coordination_latch,
                        )
                        loop_ctx.counters.accumulate_flush_result(timeout_result)
                    if run_ctx.coalesce_executor is not None:
                        handle_coalesce_timeouts(
                            coalesce_executor=run_ctx.coalesce_executor,
                            coalesce_node_map=snapshot_coalesce_nodes,
                            processor=run_ctx.processor,
                            ctx=run_ctx.ctx,
                            counters=loop_ctx.counters,
                            pending_tokens=loop_ctx.pending_tokens,
                        )
                    if run_ctx.processor.row_union_executor is not None:
                        handle_row_union_timeouts(
                            row_union_executor=run_ctx.processor.row_union_executor,
                            processor=run_ctx.processor,
                            ctx=run_ctx.ctx,
                            counters=loop_ctx.counters,
                        )
                interrupted = run_resume_processing_loop(
                    loop_ctx,
                    shutdown_event=shutdown_event,
                    check_coordination_latch=check_coordination_latch,
                )

                # 4. Flush + write sinks with checkpoint advancement
                checkpoint_after_sink = self._checkpoints.make_checkpoint_after_sink_factory(
                    run_ctx.processor, coordination_token=coordination_token
                )

                def flush_sinks(interrupted_by_shutdown: bool) -> None:
                    self._sink_flush.flush_and_write_sinks(
                        factory,
                        run_id,
                        loop_ctx,
                        artifacts.sink_id_map,
                        artifacts.edge_map,
                        interrupted_by_shutdown,
                        on_token_written_factory=checkpoint_after_sink,
                        scheduler_terminalizer=run_ctx.processor,
                        check_coordination_latch=check_coordination_latch,
                        coordination_token=coordination_token,
                    )

                flush_sinks(interrupted)
                # A follower may park a sink after the initial recovery pass.
                # Drain only after the first write consumed the leader's groups.
                if not interrupted:
                    loop_ctx.peer_drain.drain_pending_sink_work(
                        lambda: drain_late_work_to_sinks(
                            processor=loop_ctx.processor,
                            ctx=loop_ctx.ctx,
                            counters=loop_ctx.counters,
                            pending_tokens=loop_ctx.pending_tokens,
                            flush_sinks=flush_sinks,
                        )
                    )

                if not interrupted and loop_ctx.ctx.run_mode is not RunMode.LIVE:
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

                # ADR-019 Phase 4: resumed row processing reaches stable I1a/I1b
                # postconditions only after resume sink writes finish.
                factory.data_flow.sweep_deferred_invariants_or_crash(run_id)
            except GracefulShutdownError as exc:
                cleanup_pending_exc = exc
                raise
            except LockWaitStopped as exc:
                # The step that waited for the lock was work in hand.
                record_work_prevented(loop_ctx.processor.work_prevented)
                stopped = interrupted_run(run_id, loop_ctx.counters)
                cleanup_pending_exc = stopped
                raise stopped from exc
            except (Exception, KeyboardInterrupt) as exc:
                if baseline_rows_processed is not None:
                    # A recovered child can share a row with an already counted fork parent.
                    # The zero-based ingest sequence advances only for new source rows.
                    loop_ctx.counters.rows_processed = min(loop_ctx.counters.rows_processed, next_ingest_sequence - baseline_rows_processed)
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
                    config, run_ctx.ctx, include_source=False, pending_exc=cleanup_pending_exc, started_transforms=run_ctx.transforms
                )

            return loop_ctx.counters.to_run_result(run_id, status=RunStatus.RUNNING)
        finally:
            self._checkpoints.set_active_graph(None)


def handle_incomplete_batches(
    execution: ExecutionRepository,
    *,
    coordination_token: CoordinationToken,
) -> dict[str, str]:
    """Find and handle incomplete batches for recovery.

    - EXECUTING batches: Mark as failed (crash interrupted), then retry
    - FAILED batches without a recorded verdict (the flush died before
      recording one): Retry with incremented attempt
    - DRAFT batches: Leave as-is (collection continues)

    A FAILED batch whose verdict was recorded
    (``ExecutionRepository.complete_aggregation_failure``) never reaches
    here: ``get_incomplete_batches`` excludes it because the verdict is
    final, and the journal restore completes its disposition instead.

    Args:
        execution: ExecutionRepository for database operations
        coordination_token: Acquired leadership of the run being recovered

    Returns:
        Mapping of old_batch_id to new_batch_id for retried batches: one
        retry hop per entry. ``retry_batch`` is idempotent, so a batch that
        an earlier resume already retried maps to that same retry; when the
        retry itself failed, it has its own entry and the edges chain
        (``{A: B, B: C}``). The journal restore reads the chain through
        ``barrier_coordination.resolve_retry_chain`` to reach the batch the
        buffered members must flush in — never with a single lookup.
    """
    from elspeth.contracts.enums import BatchStatus

    incomplete = execution.get_incomplete_batches(coordination_token.run_id)
    batch_id_mapping: dict[str, str] = {}

    for batch in incomplete:
        if batch.status == BatchStatus.EXECUTING:
            # Crash interrupted mid-execution, mark failed then retry
            execution.complete_batch(
                batch.batch_id,
                BatchStatus.FAILED,
                trigger_type=batch.trigger_type,
                trigger_reason=batch.trigger_reason,
                state_id=batch.aggregation_state_id,
                coordination_token=coordination_token,
            )
            retry = execution.retry_batch(batch.batch_id, coordination_token=coordination_token)
            batch_id_mapping[batch.batch_id] = retry.batch_id
        elif batch.status == BatchStatus.FAILED:
            # Previous failure, retry
            retry = execution.retry_batch(batch.batch_id, coordination_token=coordination_token)
            batch_id_mapping[batch.batch_id] = retry.batch_id
        # DRAFT batches continue normally (collection resumes)

    return batch_id_mapping
