"""Internal graph, run, loop, and resume state bundles for orchestrator code."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.freeze import freeze_fields

if TYPE_CHECKING:
    from elspeth.contracts import PendingOutcome, TokenInfo, TransformProtocol
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.contracts.run_result import RunResult
    from elspeth.contracts.types import CoalesceName, GateName, NodeID, SinkName
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.engine.coalesce_executor import CoalesceExecutor
    from elspeth.engine.orchestrator.leader_follower_drain import LeaderFollowerDrain
    from elspeth.engine.orchestrator.ports import RowProcessorHandle
    from elspeth.engine.orchestrator.types import ExecutionCounters, PipelineConfig


# Type alias for pending tokens accumulated during row processing.
# Keys are sink names, values are lists of (token, optional outcome) pairs.
# Used across LoopContext, accumulate_row_outcomes, flush functions, etc.
PendingTokenMap = dict[str, list[tuple["TokenInfo", "PendingOutcome | None"]]]


class _RunFailedWithPartialResultError(Exception):
    """Internal wrapper used to move partial counters to outer failure handlers.

    Raised by the leader run-phase sequencing (``leader_drain.py``) and the
    resume path, caught and translated by the run-lifecycle failure ceremony
    (``run_lifecycle.py``). ``core.py`` re-exports it for the legacy
    ``...orchestrator.core`` import path.
    """

    def __init__(self, original_error: Exception | KeyboardInterrupt, partial_result: RunResult) -> None:
        super().__init__(str(original_error))
        self.original_error = original_error
        self.partial_result = partial_result
        self.original_traceback = original_error.__traceback__


def interrupted_run(run_id: str, counters: ExecutionCounters | None = None) -> GracefulShutdownError:
    """The signal that a stop ended the run, with the live counters where rows had been processed."""
    if counters is None:
        return GracefulShutdownError(rows_processed=0, run_id=run_id)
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


@dataclass(frozen=True, slots=True)
class GraphArtifacts:
    """Return type for _register_graph_nodes_and_edges().

    Named fields eliminate positional-swap hazards - several members share
    compatible Mapping[..., NodeID] types that mypy cannot distinguish in a tuple.

    All mapping fields are wrapped by __post_init__ to enforce deep
    immutability, matching the DAGTraversalContext precedent.
    """

    edge_map: Mapping[tuple[NodeID, str], str]
    source_id: NodeID
    source_id_map: Mapping[str, NodeID]
    sink_id_map: Mapping[SinkName, NodeID]
    transform_id_map: Mapping[int, NodeID]
    config_gate_id_map: Mapping[GateName, NodeID]
    coalesce_id_map: Mapping[CoalesceName, NodeID]

    def __post_init__(self) -> None:
        freeze_fields(
            self,
            "edge_map",
            "source_id_map",
            "sink_id_map",
            "transform_id_map",
            "config_gate_id_map",
            "coalesce_id_map",
        )


@dataclass(frozen=True, slots=True)
class AggNodeEntry:
    """Named pair for aggregation lookup values.

    Replaces tuple[TransformProtocol, NodeID] to prevent positional-swap bugs,
    applying the same rationale as GraphArtifacts.
    """

    transform: TransformProtocol
    node_id: NodeID


@dataclass(frozen=True, slots=True)
class RunContext:
    """Return type for RunContextFactory.initialize_run_context().

    Bundles the objects created during run initialization that are
    consumed by subsequent phases. Mapping fields are wrapped for
    consistency with GraphArtifacts.

    ``transforms`` holds every transform instance that the run started and
    must close: the configured ones, then the collectors' plugins.
    """

    ctx: PluginContext
    processor: RowProcessorHandle
    coalesce_executor: CoalesceExecutor | None
    coalesce_node_map: Mapping[CoalesceName, NodeID]
    agg_transform_lookup: Mapping[str, AggNodeEntry]
    transforms: tuple[TransformProtocol, ...]

    def __post_init__(self) -> None:
        freeze_fields(self, "coalesce_node_map", "agg_transform_lookup")


@dataclass(slots=True)
class LoopContext:
    """Parameter bundle for the main processing loop and sink flush coordinator.

    Reduces 10+ parameter signatures to (self, loop_ctx, ...) and prevents
    parameter-list growth as the loop acquires new concerns.

    NOT frozen: ``counters`` and ``pending_tokens`` are mutated in place
    throughout the processing loop.

    Convention: fields below the "Read-only" separator are never reassigned
    after construction. They are not frozen because ``counters`` and
    ``pending_tokens`` require in-place mutation. Treat read-only fields as
    if they were on a frozen dataclass - mappings are wrapped in __post_init__.
    """

    # --- Mutable state (updated row-by-row) ---
    counters: ExecutionCounters
    pending_tokens: PendingTokenMap

    # --- Read-only after construction (not reassigned) ---
    processor: RowProcessorHandle
    ctx: PluginContext
    config: PipelineConfig
    agg_transform_lookup: Mapping[str, AggNodeEntry]
    coalesce_executor: CoalesceExecutor | None
    coalesce_node_map: Mapping[CoalesceName, NodeID]
    peer_drain: LeaderFollowerDrain | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "agg_transform_lookup", "coalesce_node_map")


@dataclass(frozen=True, slots=True)
class LoopResult:
    """Return value from _run_main_processing_loop().

    Carries timing state back to the caller so that final progress emission
    and PhaseCompleted can be emitted AFTER sink writes. The resume loop does
    not use this because it has no progress or phase events.
    """

    interrupted: bool
    start_time: float
    phase_start: float
    last_progress_time: float


@dataclass(frozen=True, slots=True)
class ResumeState:
    """Return type for _reconstruct_resume_state().

    Bundles the state reconstruction results needed to re-drive a resumed
    run's durable scheduler work. Short-lived: consumed immediately by the
    resume method.

    Resume never re-derives a source row: every ingested row is already
    durable scheduler work whose payload carries its own row and contract, so
    no per-source schema or contract map is reconstructed here.

    ``source_names_by_source`` is non-empty by invariant. The empty case - a
    run that failed before any ``run_sources`` record was written - is refused
    upstream in ``_load_resume_audit_snapshot`` via
    :class:`EmptyResumeStateError`. That exception is the interpretable
    "nothing to resume" outcome; the construction-time guard below is the
    chokepoint that pins the invariant against a caller that bypasses the
    upstream check.
    """

    factory: RecorderFactory
    run_id: str
    source_names_by_source: Mapping[NodeID, str]
    source_lifecycle_by_source: Mapping[NodeID, str]
    # F1: True when the scheduler journal carries BLOCKED barrier rows for the
    # run. They are restored into executor buffers at processor construction,
    # so the resume quiescence gate must consult this flag - a fully-buffered
    # crashed run has no other scheduler work but must still run the
    # processing path so the restored buffers flush.
    has_restored_barrier_work: bool = False
    # F1: old->retry batch_id mapping from handle_incomplete_batches; consumed
    # by the processor's journal restore.
    batch_id_remap: Mapping[str, str] = field(default_factory=dict)
    # ADR-030: the leader fencing token minted by resume()'s seat-acquisition
    # CAS (acquire_run_leadership). Carried by value out of reconstruct_resume_state
    # to the processor / checkpoint / finalize collaborators; never re-read mid-run.
    coordination_token: CoordinationToken | None = None

    def __post_init__(self) -> None:
        # Local import to avoid hoisting OrchestrationInvariantError into the
        # module header - it's only referenced inside this guard, and the
        # contracts package is already an L0 dependency.
        from elspeth.contracts.errors import OrchestrationInvariantError

        freeze_fields(
            self,
            "source_names_by_source",
            "source_lifecycle_by_source",
            "batch_id_remap",
        )
        if not self.source_names_by_source:
            raise OrchestrationInvariantError(
                "ResumeState.source_names_by_source must not be empty. "
                "Empty-state resume should have been refused upstream via "
                "EmptyResumeStateError before ResumeState was constructed. "
                "If you're hitting this, the upstream check is missing."
            )
