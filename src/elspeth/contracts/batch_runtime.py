"""Nominal runtime contract for row-pipelined batch transforms.

This contract is intentionally lower-level than ``BatchTransformProtocol``:
``BatchTransformProtocol`` models aggregation-style batch plugins, while this
contract models transforms that accept one row, do concurrent internal work,
and emit the row result through an output adapter.

``BatchTransformRuntime`` is a NOMINAL opt-in base class, not a structural
Protocol (ADR-032: never dispatch on a ``runtime_checkable`` Protocol — an
impostor passes and a widened Protocol silently reclassifies every
implementation tree-wide). The engine's transform executor dispatches with
``isinstance(transform, BatchTransformRuntime)``; a transform participates in
the row-pipelined batch runtime by inheriting this class (in practice via
``BatchTransformMixin``, which subclasses it and supplies the machinery).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from elspeth.contracts.contexts import TransformContext
    from elspeth.contracts.schema_contract import PipelineRow


class BatchCompletionSink:
    """Optional output capability for verified worker successes awaiting FIFO delivery."""

    def record_completed_success(self, *, token_id: str, state_id: str, flight_id: str, replay_timeout: bool) -> None:
        """Publish once after final audit, before releasing this attempt's result.

        The flight identifies the producing attempt, which may be a different
        row or a prior retry. Only a validated replay decision sets replay_timeout.
        Publication does not wake the waiter.
        """
        raise NotImplementedError


class TimeBoundedCall:
    """Nominal opt-in of a transform that states how long one call of it can take.

    The leader derives from it how long a living worker may keep a row without
    a sign of progress (``engine/item_stall.py``). A transform that can work on
    one row for longer than quick local work states it.
    """

    @property
    def longest_call_seconds(self) -> float:
        """Upper bound of one call for one row, with every retry inside the call.

        Time spent waiting for the local rate limiter is not part of it.
        """
        raise NotImplementedError


class BatchTransformRuntime(TimeBoundedCall):
    """Nominal opt-in consumed by the engine's single-row transform executor.

    Subclasses must implement every member; the defaults raise so a partial
    implementation fails loudly at first use instead of degrading silently.
    """

    node_id: str | None

    @property
    def batch_runtime_enabled(self) -> bool:
        """Whether this transform participates in row-pipelined batch runtime."""
        raise NotImplementedError

    @property
    def batch_pool_size(self) -> int:
        """Preferred number of pending row submissions."""
        raise NotImplementedError

    @property
    def batch_wait_timeout(self) -> float:
        """Maximum seconds the executor should wait for one row result."""
        raise NotImplementedError

    def accept(self, row: PipelineRow, ctx: TransformContext) -> None:
        """Submit one row to the transform's internal batch runtime."""
        raise NotImplementedError

    def connect_output(self, output: Any, max_pending: int = 30) -> None:
        """Connect the engine-owned output adapter."""
        raise NotImplementedError

    def evict_submission(self, token_id: str, state_id: str) -> bool:
        """Evict a timed-out token/state submission from the internal buffer."""
        raise NotImplementedError
