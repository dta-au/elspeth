"""Processor-facing orchestration ports.

These protocols describe capabilities the orchestrator needs from the row
processor. They live outside ``types.py`` so the data-definition module remains
a runtime leaf while call sites can depend on focused capability slices.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from elspeth.contracts import RowResult, SourceProtocol, SourceRow, TokenInfo, TransformProtocol
    from elspeth.contracts.barrier_scalars import BarrierScalars
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.contracts.enums import TriggerType
    from elspeth.contracts.errors import QuarantineSubstitution
    from elspeth.contracts.events import TelemetryEvent
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.contracts.scheduler import GroupLossSpec, RemainingWork
    from elspeth.contracts.schema_contract import SchemaContract
    from elspeth.contracts.types import CoalesceName, NodeID
    from elspeth.engine.admission import OwedWork, WorkPrevented
    from elspeth.engine.executors.collector import CollectorExecutor
    from elspeth.engine.row_union_executor import RowUnionExecutor
    from elspeth.engine.work_items import WorkItem


class TelemetryManagerProtocol(Protocol):
    """Engine-facing telemetry sink surface."""

    def handle_event(self, event: TelemetryEvent) -> None:
        """Handle one telemetry event emitted by the engine."""
        ...

    def flush(self) -> None:
        """Flush queued telemetry to exporters before returning control."""
        ...


class RunIdentityPort(Protocol):
    """Processor surface that exposes the active run id."""

    @property
    def run_id(self) -> str:
        """Expose the run identifier for diagnostics."""
        ...


class TokenCreationPort(RunIdentityPort, Protocol):
    """Processor surface needed when source quarantine records a rejected row."""

    def ingest_quarantined_row(
        self,
        *,
        source_node_id: NodeID,
        row_index: int,
        source_row_index: int,
        ingest_sequence: int,
        row: object,
        header_contract: SchemaContract | None = None,
        validation_error_id: str | None,
        quarantine_sink: str,
        quarantine_error: str,
        substitutions: tuple[QuarantineSubstitution, ...],
        quarantine_edge_id: str,
    ) -> RowResult:
        raise NotImplementedError

    @property
    def coordination_token(self) -> CoordinationToken | None:
        """Leader fencing token bound at construction."""
        ...


class RowProcessingPort(Protocol):
    """Processor surface for source row execution."""

    def process_row(
        self,
        row_index: int,
        source_row: SourceRow,
        transforms: Sequence[TransformProtocol],
        ctx: PluginContext,
        *,
        coalesce_node_id: NodeID | None = None,
        coalesce_name: CoalesceName | None = None,
        source_node_id: NodeID | None = None,
        source_plugin: SourceProtocol | None = None,
        source_on_success: str | None = None,
        source_row_index: int,
        ingest_sequence: int,
    ) -> list[RowResult]:
        raise NotImplementedError


class AggregationProcessorPort(Protocol):
    """Processor surface needed by aggregation timeout and EOF flushing."""

    def drain_released_continuations(self, continuations: Sequence[WorkItem], ctx: PluginContext) -> list[RowResult]:
        """Advance every continuation of one out-of-claim flush in one drain."""
        ...

    def check_aggregation_timeout(self, node_id: NodeID) -> tuple[bool, TriggerType | None]:
        raise NotImplementedError

    def get_aggregation_buffer_count(self, node_id: NodeID) -> int:
        raise NotImplementedError

    def handle_timeout_flush(
        self, node_id: NodeID, transform: TransformProtocol, ctx: PluginContext, trigger_type: TriggerType
    ) -> tuple[tuple[RowResult, ...], list[WorkItem]]:
        raise NotImplementedError


class SchedulerDrainPort(Protocol):
    """Processor surface for durable scheduler drains."""

    def drain_scheduled_work(self, ctx: PluginContext) -> list[RowResult]:
        """Drain recoverable durable scheduler work during resume."""
        ...

    def has_scheduled_work(self) -> bool:
        """Return whether the durable scheduler has active non-terminal work."""
        ...


class SchedulerQuiescencePort(RunIdentityPort, Protocol):
    """Processor surface for scheduler quiescence and peer-lease checks."""

    def has_unresolved_scheduler_work(self) -> bool:
        """Return whether scheduler work remains short of a durable sink handoff."""
        ...

    def has_peer_active_leases(self) -> bool:
        """Return whether any peer worker holds an unexpired LEASED item."""
        ...

    def peer_lease_wait_budget_seconds(self) -> float:
        """Return bounded wait budget for peer-held active item leases."""
        ...

    def peer_active_lease_owners(self) -> tuple[str, ...]:
        """Return distinct peer lease owners holding unexpired LEASED rows."""
        ...

    def remaining_work(self) -> RemainingWork:
        """Measure the work the run still owes."""
        ...

    def seconds_until_open_write_rows_are_free(self) -> float | None:
        """Time left on another worker's last lease of a row of an unfinished output write, or None."""
        ...

    def peers_that_left_failed_work(self) -> Mapping[str, bool]:
        """Other workers behind a failed row that still owes work, each with whether it has left the run."""
        ...

    def requeue_rows_of_departed_workers(self) -> int:
        """Return to READY the rows that other workers failed without an outcome before they left the run."""
        ...

    def peer_claim_deadlines(self) -> Mapping[str, datetime]:
        """Lease deadlines of the producer claims peers hold, by work item id."""
        ...

    def reap_expired_peer_leases(self) -> int:
        """Drive lease maintenance once so dead peers are reaped."""
        ...

    def summarize_unresolved_scheduler_work(self) -> tuple[str, ...]:
        """Return grouped unresolved scheduler work for invariant diagnostics."""
        ...


class SchedulerJournalPort(SchedulerDrainPort, SchedulerQuiescencePort, Protocol):
    """Processor surface for scheduler journal drains and quiescence checks."""


class WorkPreventedSource(Protocol):
    """Access to the run's record of work a cooperative stop kept from running."""

    @property
    def work_prevented(self) -> WorkPrevented: ...


class LateWorkDrainPort(SchedulerDrainPort, WorkPreventedSource, Protocol):
    """Surface needed to drain work that arrived after the final source flush."""


class BarrierIntakePort(RunIdentityPort, Protocol):
    """Processor surface for journal-first barrier intake and quiescence."""

    @property
    def scheduler_drain_generation(self) -> int: ...

    def drain_ready_continuations(self, ctx: PluginContext) -> list[RowResult]: ...

    def run_barrier_intake(self, ctx: PluginContext) -> list[RowResult]:
        """Run one journal-first barrier intake pass."""
        ...

    def has_blocked_barrier_work(self) -> bool:
        """Return whether durable BLOCKED barrier holds remain."""
        ...

    def owes_escalation(self) -> bool:
        """Return whether a group failure has not yet reached its enclosing closer."""
        ...

    def count_unquiesced_scheduler_work(self) -> int:
        """Count scheduler work that could still deposit barrier arrivals."""
        ...

    def owed_barrier_work(self) -> OwedWork:
        """Count everything the run still owes, from durable state."""
        ...

    def summarize_unquiesced_scheduler_work(self) -> tuple[str, ...]:
        """Return grouped unquiesced scheduler work for invariant diagnostics."""
        ...


class CoalesceCompletionPort(Protocol):
    """Processor surface for durable coalesce barrier completion."""

    def mark_blocked_barrier_terminal(
        self,
        barrier_key: str,
        token_ids: tuple[str, ...],
        *,
        group_losses: tuple[GroupLossSpec, ...] = (),
    ) -> int:
        """Mark durable scheduler work consumed by a barrier as terminal.

        Returns exactly the number of distinct ``token_ids``: the scheduler
        repository raises ``AuditIntegrityError`` inside its transaction on
        an empty, duplicated, not-BLOCKED or short-terminalized set, so
        callers do not re-check the count."""
        ...

    def complete_coalesce_merge(
        self,
        *,
        coalesce_name: CoalesceName,
        consumed_tokens: tuple[TokenInfo, ...],
        merged_token: TokenInfo,
        join_group_id: str,
        coalesce_node_id: NodeID,
        ctx: PluginContext,
    ) -> list[RowResult]:
        """Atomically consume coalesce inputs, emit the merge, and continue."""
        raise NotImplementedError

    def settle_failed_coalesce_group(
        self,
        consumed_tokens: tuple[TokenInfo, ...],
        *,
        coalesce_name: CoalesceName,
        group_id: str,
        failure_reason: str,
        child_items: list[WorkItem],
        losses_ride_claim: bool,
    ) -> list[RowResult]:
        """Terminalize and surface a FAILED coalesce group — the one seam every
        coalesce group-failure arm uses: record each consumed token's
        terminal through the settlement channel (escalating to an enclosing
        bound frame; cascaded RowResults/child_items surface), release their
        BLOCKED scheduler rows, emit TokenCompleted per token, and return one
        (FAILURE, UNROUTED) RowResult per consumed token (exactly one
        carrying ``counts_failed_barrier``) followed by any cascaded results.
        Sweep callers pass ``losses_ride_claim=False``: they run outside any
        claim, so a staged escalation loss commits with this release."""
        raise NotImplementedError


class SchedulerTerminalizer(Protocol):
    """Processor surface for terminalizing durable sink scheduler handoffs."""

    def mark_sink_bound_scheduler_terminal_many(self, token_ids: tuple[str, ...]) -> None:
        """Mark scheduler sink handoffs complete after durable batch sink outcomes."""
        ...


class BarrierScalarsSource(Protocol):
    """Narrow processor surface the checkpoint-progress callback needs."""

    def get_barrier_scalars(self) -> BarrierScalars:
        """Compose the underivable barrier scalars from the live executors."""
        ...


class SinkStepResolver(Protocol):
    """Processor surface for sink audit step resolution."""

    def resolve_sink_step(self) -> int:
        raise NotImplementedError


class RowUnionExecutorSource(Protocol):
    """Processor surface exposing the leader's row_union barrier executor.

    ``None`` on followers and on pipelines with no row_union nodes — the
    timeout/EOF sweep arms treat that as nothing-to-sweep.
    """

    @property
    def row_union_executor(self) -> RowUnionExecutor | None: ...


class CollectorExecutorSource(Protocol):
    """Processor surface exposing the leader's collector barrier executor.

    ``None`` on followers and on pipelines with no collector nodes — the
    end-of-input flush loop treats that as no collector holds to wait for.
    """

    @property
    def collector_executor(self) -> CollectorExecutor | None: ...


class EndOfInputBarrierProcessorPort(
    AggregationProcessorPort,
    WorkPreventedSource,
    BarrierIntakePort,
    CoalesceCompletionPort,
    RowUnionExecutorSource,
    CollectorExecutorSource,
    Protocol,
):
    """Combined surface needed by the end-of-input barrier flush loop."""


class RowProcessorHandle(
    TokenCreationPort,
    RowProcessingPort,
    AggregationProcessorPort,
    SchedulerJournalPort,
    BarrierIntakePort,
    CoalesceCompletionPort,
    RowUnionExecutorSource,
    CollectorExecutorSource,
    SchedulerTerminalizer,
    BarrierScalarsSource,
    SinkStepResolver,
    WorkPreventedSource,
    Protocol,
):
    """Composed full processor contract stored in run/loop contexts."""


class CheckpointAfterSinkCallback(Protocol):
    """Post-sink callback with an explicit batch flush boundary."""

    def __call__(self, token: TokenInfo) -> None:
        """Record per-token checkpoint progress after durable sink handling."""
        ...

    def flush(self) -> None:
        """Flush batched post-sink work after callback use."""
        ...


class _CheckpointFactory(Protocol):
    """Factory that creates per-sink checkpoint-PROGRESS callbacks."""

    def __call__(self, sink_node_id: str) -> CheckpointAfterSinkCallback:
        """Return a callback invoked after each token is written to a sink."""
        ...
