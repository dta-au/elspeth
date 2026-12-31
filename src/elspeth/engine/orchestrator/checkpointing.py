"""CheckpointCoordinator: checkpoint sequencing and creation helpers.

Extracted from Orchestrator (core.py) — these methods own:
- ``_sequence_number``: monotonic counter for checkpoint ordering
- ``_active_graph``: the current ExecutionGraph (late-bound at fire time)
- ``_active_topology_hash``: the run's checkpoint topology hash, computed
  when ``set_active_graph`` installs a graph and reused by every checkpoint of
  that run (maintainer ruling 2026-11-20: the topology hash is fixed at run
  start); every install or clear resets it
- ``_checkpoint_manager``: persists checkpoints to the database
- ``_checkpoint_config``: determines whether/how often to checkpoint

ADR-048 §3: the leader ``CoordinationToken`` reaches every checkpoint write as
a PARAMETER of the call that performs it, carried by value from the seat mint
(``begin_run`` / ``acquire_run_leadership``) through the orchestrator's drain
and flush collaborators. The coordinator holds no token of its own, so no
write can run under a token bound earlier for a different run or epoch. The
run a checkpoint belongs to is ``coordination_token.run_id`` (ADR-048 §2).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from elspeth.contracts import CheckpointDraft
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.core.checkpoint.compatibility import CheckpointCompatibilityValidator

if TYPE_CHECKING:
    from elspeth.contracts.barrier_scalars import BarrierScalars
    from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
    from elspeth.contracts.identity import TokenInfo
    from elspeth.core.checkpoint import CheckpointManager
    from elspeth.core.dag import ExecutionGraph
    from elspeth.engine.orchestrator.ports import (
        BarrierScalarsSource,
        CheckpointAfterSinkCallback,
        _CheckpointFactory,
    )
    from elspeth.engine.orchestrator.run_state import (
        LoopContext,
    )


class CheckpointCoordinator:
    def __init__(
        self,
        *,
        checkpoint_manager: CheckpointManager | None,
        checkpoint_config: RuntimeCheckpointConfig | None,
    ) -> None:
        self._checkpoint_manager = checkpoint_manager
        self._checkpoint_config = checkpoint_config
        self._sequence_number = 0
        self._active_graph: ExecutionGraph | None = None  # relocated from Orchestrator._current_graph; late-bound at fire time
        self._active_topology_hash: str | None = None

    def set_active_graph(self, graph: ExecutionGraph | None) -> None:
        """Set (or clear) the active execution graph for late-bound checkpoint calls.

        Installing or clearing a graph discards the cached topology hash.
        When checkpointing can write, installing a graph also hashes it here,
        once: this is run start (maintainer ruling 2026-11-20). A fresh run
        installs immediately before its sequence-0 checkpoint; a resumed run
        installs the graph that resume has just validated against the run's
        latest checkpoint, before any plugin lifecycle code runs, so every
        checkpoint of both segments stores the run-start hash.
        """
        self._active_graph = graph
        self._active_topology_hash = None
        if graph is not None and self._checkpoint_config and self._checkpoint_config.enabled and self._checkpoint_manager is not None:
            self._active_topology_hash = CheckpointCompatibilityValidator().compute_full_topology_hash(graph)

    def _checkpoint_gate(self, *, action: str) -> tuple[RuntimeCheckpointConfig, CheckpointManager, ExecutionGraph] | None:
        """Shared enabled/manager/graph precondition gate for checkpoint writes.

        Returns the narrowed (config, manager, graph) triple when checkpointing
        should proceed, or None when checkpointing is disabled/unconfigured. A
        missing graph with checkpointing enabled should never happen — the
        graph is set during execution — so that arm raises instead of silently
        skipping.
        """
        if not self._checkpoint_config or not self._checkpoint_config.enabled:
            return None
        if self._checkpoint_manager is None:
            return None
        if self._active_graph is None:
            raise OrchestrationInvariantError(f"Cannot create {action}: execution graph not available")
        return self._checkpoint_config, self._checkpoint_manager, self._active_graph

    def _build_checkpoint_draft(
        self,
        *,
        coordination_token: CoordinationToken,
        sequence_number: int,
        barrier_scalars: BarrierScalars | None,
        graph: ExecutionGraph,
    ) -> CheckpointDraft:
        """Build persistence-ready checkpoint data at the topology boundary.

        The topology hash is fixed at run start (maintainer ruling
        2026-11-20): ``set_active_graph`` computes it at install and every
        draft of the run, including the graceful-shutdown checkpoint, reuses
        it. It therefore records the configuration as of run start, as the
        Landscape ``nodes`` rows do. The fallback below fills the cache only
        for a graph that did not arrive through ``set_active_graph``.
        """
        topology_hash = self._active_topology_hash
        if topology_hash is None:
            topology_hash = CheckpointCompatibilityValidator().compute_full_topology_hash(graph)
            self._active_topology_hash = topology_hash
        return CheckpointDraft(
            run_id=coordination_token.run_id,
            sequence_number=sequence_number,
            barrier_scalars=barrier_scalars,
            upstream_topology_hash=topology_hash,
        )

    def reset_sequence(self) -> None:
        """Reset checkpoint ordering for a fresh run."""
        self._sequence_number = 0

    def rebase_sequence(self, sequence_number: int) -> None:
        """Continue checkpoint ordering from a previously persisted checkpoint."""
        self._sequence_number = sequence_number

    def checkpoint_run_start(self, *, coordination_token: CoordinationToken) -> None:
        """Write the sequence-0 run-start checkpoint (F1 design D4).

        Called once per fresh run, before source iteration. Every
        checkpointing-enabled run therefore has a baseline checkpoint row,
        so resume topology validation is unconditional and ``can_resume``'s
        missing-baseline arm is a genuine "run predates run-start
        checkpointing or checkpointing was disabled" refusal.

        Sequencing: the post-sink and shutdown paths PRE-increment
        ``_sequence_number`` (0 -> 1 on first fire), so the baseline's
        sequence 0 never collides; the manager's duplicate-sequence guard
        is the backstop. The resume path must NOT call this — it rebases
        onto the persisted sequence via :meth:`rebase_sequence`.

        Errors propagate deliberately: a run that cannot persist its
        baseline cannot checkpoint at all, so it crashes before any source
        row is processed rather than running un-resumable.
        """
        gate = self._checkpoint_gate(action="run-start checkpoint")
        if gate is None:
            return
        _config, manager, graph = gate

        manager.create_checkpoint(
            draft=self._build_checkpoint_draft(
                coordination_token=coordination_token,
                sequence_number=0,
                barrier_scalars=None,
                graph=graph,
            ),
            coordination_token=coordination_token,
        )

    def maybe_checkpoint(
        self,
        *,
        coordination_token: CoordinationToken,
        barrier_scalars_source: BarrierScalarsSource | None,
    ) -> bool:
        """Count one durably written token, and create a checkpoint when it is due.

        Returns whether a checkpoint was created. The caller asks for the
        tokens of one output write until one is created, and only counts the
        others with :meth:`_count_written_token`.

        IMPORTANT: Checkpoints are created AFTER sink writes, not during
        the main processing loop. This ensures the checkpoint represents
        actual durable output, not just processing completion.

        Args:
            coordination_token: The run's current leader token; the run
                being checkpointed is ``coordination_token.run_id``.
            barrier_scalars_source: Supplies the live executors' barrier state
                when this token is due for a checkpoint.

        F1: only scalar barrier metadata is persisted; buffered tokens live in
        journal BLOCKED rows.
        """
        gate = self._checkpoint_gate(action="checkpoint")
        if gate is None:
            return False
        config, manager, graph = gate

        self._count_written_token()

        # RuntimeCheckpointConfig.frequency is an int:
        # - 1 = every_row, so at the first row of each write
        # - 0 = aggregation_only
        # - N = every N rows
        frequency = config.frequency
        should_checkpoint = False
        if frequency == 0:
            # aggregation_only: checkpoint unconditionally. In the post-sink
            # architecture (elspeth-rapid-xtmo), _maybe_checkpoint is only
            # called from checkpoint_after_sink — i.e., after sink durability.
            # Aggregation already reduces cardinality (many rows → fewer
            # aggregated results), so the I/O reduction is inherent.
            should_checkpoint = True
        elif frequency == 1:
            should_checkpoint = True  # every_row
        elif frequency > 1:
            should_checkpoint = (self._sequence_number % frequency) == 0  # every_n

        if not should_checkpoint:
            return False
        barrier_scalars = barrier_scalars_source.get_barrier_scalars() if barrier_scalars_source is not None else None
        manager.create_checkpoint(
            draft=self._build_checkpoint_draft(
                coordination_token=coordination_token,
                sequence_number=self._sequence_number,
                barrier_scalars=barrier_scalars,
                graph=graph,
            ),
            coordination_token=coordination_token,
        )
        return True

    def _count_written_token(self) -> None:
        """Advance the sequence for a token whose output is durable. ``every_n`` counts these."""
        self._sequence_number += 1

    def make_checkpoint_after_sink_factory(
        self,
        barrier_scalars_source: BarrierScalarsSource,
        *,
        coordination_token: CoordinationToken,
    ) -> _CheckpointFactory:
        """Create a per-sink checkpoint-PROGRESS callback factory.

        Returns a factory that, given a sink_node_id, produces the callback of
        ONE output write, invoked for each token once the write is durable. The
        callback records checkpoint progress ONLY — scheduler terminalization used to
        share this callback but is now a separate lifecycle composed at the
        sink-write call site (``SinkFlushCoordinator.flush_and_write_sinks``,
        elspeth-107a29d02e). Used by both the normal execution path and resume.

        The leader token is captured by value at factory construction: every
        progress checkpoint the callbacks write runs under the seat the
        caller holds, never one re-read later (ADR-030 §G).

        Depends on the narrow :class:`BarrierScalarsSource` slice of the
        processor rather than the broad ``RowProcessorHandle``.
        """

        coordinator = self

        class CheckpointProgressCallback:
            """Record checkpoint progress of one durable output write, at most once.

            A checkpoint does not say which rows are done: the recorded write,
            the outcomes and the work items do. It holds the barrier scalars
            and the run-start topology hash, and no row is processed between
            two calls, so a second checkpoint of the same write would differ
            from the first only in its number, at the price of one synced
            commit per row. It is made at the first token that is due, not
            after the last, so the trigger times of an open batch are safe as
            early as possible.

            One of the two lifecycles that used to share the post-sink callback
            (elspeth-107a29d02e); the scheduler-terminalization sibling lives in
            sink_flush.py. The progress checkpoint is created inside a call, so
            ``flush`` is a no-op — the explicit flush boundary exists only to
            satisfy the :class:`CheckpointAfterSinkCallback` protocol shared with
            the batched terminalization callback.
            """

            def __init__(self) -> None:
                self._recorded = False

            def __call__(self, token: TokenInfo) -> None:
                # token identity is not needed for checkpoint progress (it was
                # only consumed by the terminalization lifecycle, now split out).
                del token
                if self._recorded:
                    coordinator._count_written_token()
                    return
                self._recorded = coordinator.maybe_checkpoint(
                    coordination_token=coordination_token,
                    barrier_scalars_source=barrier_scalars_source,
                )

            def flush(self) -> None:
                # The progress checkpoint is written inside a call; nothing is
                # batched, so there is no deferred work to flush.
                return

        def factory(sink_node_id: str) -> CheckpointAfterSinkCallback:
            # sink_node_id is the factory's per-sink discriminator; the callback
            # itself no longer persists a per-sink anchor (F2). A new callback
            # each time: SinkFlushCoordinator asks once for every output write.
            del sink_node_id
            return CheckpointProgressCallback()

        return factory

    def checkpoint_interrupted_progress(
        self,
        loop_ctx: LoopContext,
        *,
        coordination_token: CoordinationToken,
    ) -> None:
        """Persist a resumable checkpoint for graceful shutdown.

        Shutdown is an explicit operator action, so it creates a recovery
        checkpoint even if normal checkpoint frequency would skip this row.
        This preserves resumability for runs that stop before any sink-token
        checkpoint has been emitted, especially buffered aggregation/coalesce
        pipelines that intentionally skip end-of-source flushes on shutdown.
        """
        gate = self._checkpoint_gate(action="shutdown checkpoint")
        if gate is None:
            return
        _config, manager, graph = gate

        self._sequence_number += 1
        manager.create_checkpoint(
            draft=self._build_checkpoint_draft(
                coordination_token=coordination_token,
                sequence_number=self._sequence_number,
                barrier_scalars=loop_ctx.processor.get_barrier_scalars(),
                graph=graph,
            ),
            coordination_token=coordination_token,
        )

    def delete_checkpoints(self, *, coordination_token: CoordinationToken) -> None:
        """Delete all checkpoints of the run the token leads, after successful completion.

        LEADER WORK (ADR-030 §C.4 row 5): the delete is epoch-fenced, so the
        caller must run it BEFORE the seat release vacates the fence's CAS
        target. ``delete`` has no ``_checkpoint_gate`` by design — a run whose
        checkpointing was disabled mid-way still cleans up what it wrote — so
        only the manager-None arm short-circuits.
        """
        if self._checkpoint_manager is not None:
            self._checkpoint_manager.delete_checkpoints(coordination_token=coordination_token)
