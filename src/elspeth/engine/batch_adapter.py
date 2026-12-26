"""Adapter for batch transform integration with TransformExecutor.

Allows TransformExecutor to call accept() and wait for results while
maintaining concurrency across multiple rows.

Architecture:
    Orchestrator → TransformExecutor → [BatchTransformMixin] → Worker Pool
                                             ↓
                                    SharedBatchAdapter (this file)
                                             ↓
                                    Multiple RowWaiters registered by (token_id, state_id)
                                             ↓
                                    emit() routes results to correct waiter
                                             ↓
                                    Each waiter.wait() returns its result

The key insight is that ONE adapter is connected to the transform's output port,
but MULTIPLE waiters can be registered (one per in-flight row). The emit() method
routes each result to the correct waiter based on (token_id, state_id).

Retry Safety:
    Waiters are keyed by (token_id, state_id) to prevent stale results from being
    delivered to retry attempts. If a timeout occurs and a retry happens, the new
    attempt gets a new state_id, so the old worker's result goes to the orphaned
    waiter (which will be garbage collected), not to the retry's waiter.

Exception Propagation:
    Plugin bugs should crash the orchestrator (see
    docs/guides/data-trust-and-error-handling.md §Plugin Ownership). Worker threads
    wrap uncaught exceptions in ExceptionResult so they propagate through the async
    pattern. RowWaiter.wait() detects these and re-raises the original exception.
"""

from __future__ import annotations

__all__ = ["ExceptionResult", "RowWaiter", "SharedBatchAdapter", "WaiterKey", "_WaiterEntry"]

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from elspeth.contracts import ExceptionResult
from elspeth.contracts import errors as contract_errors
from elspeth.contracts.batch_runtime import BatchCompletionSink
from elspeth.contracts.errors import BatchDeliveryTimeout, OrchestrationInvariantError
from elspeth.contracts.limiter_wait import limiter_wait_renewal

if TYPE_CHECKING:
    from elspeth.contracts import TransformResult
    from elspeth.contracts.identity import TokenInfo
    from elspeth.contracts.limiter_wait import LimiterWaitClock

# Type alias for waiter keys: (token_id, state_id)
WaiterKey = tuple[str, str]

# Cancellation must not inherit the paused admission clock or an unbounded
# provider wait. A cooperative worker only needs time to finish its audit.
_SHUTDOWN_DRAIN_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class _CompletedSuccess:
    flight_id: str
    replay_timeout: bool


@dataclass
class _WaiterEntry:
    """Consolidated state for a single registered waiter.

    Replaces two parallel dicts (_waiters + _results) that were
    both keyed by WaiterKey. The event is set when a result arrives;
    result starts as None and is populated by deliver().

    The deliver() method atomically sets result and signals the event,
    enforcing the invariant that result is always set before the event
    is signaled.
    """

    event: threading.Event = field(default_factory=threading.Event)
    result: TransformResult | ExceptionResult | None = None
    completion: _CompletedSuccess | None = None
    release_failed: bool = False

    def deliver(self, result: TransformResult | ExceptionResult) -> None:
        """Atomically set result and signal the event.

        Enforces the invariant: result MUST be set before event.set().
        This replaces the two-step pattern (entry.result = x; entry.event.set())
        that relied on callers to maintain ordering.
        """
        self.result = result
        self.event.set()


class RowWaiter:
    """Waiter for a specific row's result.

    Created by SharedBatchAdapter.register() and returned to the caller.
    The caller blocks on wait() until emit() delivers the matching result.
    """

    def __init__(
        self,
        key: WaiterKey,
        entry: _WaiterEntry,
        wait_for: Callable[[WaiterKey, threading.Event, float, threading.Event | None, LimiterWaitClock | None], TransformResult],
    ):
        """Initialize waiter for a specific token and attempt.

        Args:
            key: (token_id, state_id) tuple identifying this waiter
            entry: The waiter entry containing event and result slot
            wait_for: Adapter-owned wait operation for this waiter key
        """
        self._key = key
        self._event = entry.event
        self._wait_for = wait_for

    def wait(
        self, timeout: float = 300.0, shutdown_event: threading.Event | None = None, *, waits: LimiterWaitClock | None = None
    ) -> TransformResult:
        """Block until this row's result arrives.

        Args:
            timeout: Maximum seconds to wait outside local rate-limiter admission.
            waits: This attempt's budget, including its workers' in-progress waits.
            shutdown_event: Optional run-cancellation signal. A worker
                interrupted during admission gets a bounded interval to
                finish recording its calls before the row is released.

        Returns:
            TransformResult for this row

        Raises:
            TimeoutError: If result not received within timeout
            InterruptedError: Run cancellation observed while waiting. The
                waiter is a delivery primitive — it signals cancellation with
                the same typed exception the sync path uses (retry.py) and the
                processor translates it into the row-scoped
                ``shutdown_requested`` error result
                (``_convert_retryable_to_error_result``), so shutdown policy
                lives in one layer (archived issue elspeth-14571961a6).
            Exception: Re-raised from worker thread if plugin bug occurred
        """
        return self._wait_for(self._key, self._event, timeout, shutdown_event, waits)


class SharedBatchAdapter(BatchCompletionSink):
    """Shared output port adapter for batch transforms.

    Allows multiple rows to be in flight concurrently while routing
    results back to the correct waiter based on (token_id, state_id).

    This solves the deadlock in the previous BlockingResultAdapter design,
    where one adapter per row was created but only the first was connected
    to the transform's output port.

    Retry Safety:
        Waiters are keyed by (token_id, state_id) to prevent stale results
        from being delivered to retry attempts. Each attempt gets a unique
        state_id from begin_node_state(), so:
        - First attempt: state_id=abc → waiter keyed by (token, abc)
        - Timeout → waiter times out
        - Retry: state_id=def → NEW waiter keyed by (token, def)
        - First worker finishes → emit with state_id=abc → no matching waiter
        - Retry worker finishes → emit with state_id=def → correct waiter

    Thread Safety:
        - register() called by orchestrator thread (sequential)
        - emit() called by BatchTransformMixin's release thread
        - wait() called by orchestrator thread (blocks until result)
        - All shared state protected by self._lock

    Usage:
        adapter = SharedBatchAdapter()
        transform.connect_output(adapter, max_pending=30)

        # For each row (sequential in orchestrator):
        waiter = adapter.register(token.token_id, ctx.state_id)
        transform.accept(row, ctx)
        result = waiter.wait()  # Blocks until THIS attempt's result arrives
    """

    def __init__(self) -> None:
        """Initialize adapter."""
        self._entries: dict[WaiterKey, _WaiterEntry] = {}
        self._lock = threading.Lock()

    def register(self, token_id: str, state_id: str) -> RowWaiter:
        """Register a waiter for a specific token and attempt.

        Must be called BEFORE accept() for the corresponding row.
        The returned RowWaiter can then be used to wait() for the result.

        Args:
            token_id: Token ID to wait for
            state_id: State ID for this attempt (unique per retry)

        Returns:
            RowWaiter that can wait() for the result
        """
        key: WaiterKey = (token_id, state_id)
        with self._lock:
            if key in self._entries:
                raise OrchestrationInvariantError(
                    "SharedBatchAdapter.register() called for an already registered waiter "
                    f"with token_id={token_id!r}, state_id={state_id!r}. The existing waiter "
                    "must receive a result, time out, or be cancelled before the same attempt "
                    "can be registered again."
                )
            entry = _WaiterEntry()
            self._entries[key] = entry
            return RowWaiter(key, entry, self._wait_for)

    def record_completed_success(self, *, token_id: str, state_id: str, flight_id: str, replay_timeout: bool) -> None:
        """Bind a finished worker to its still-waiting attempt before FIFO release."""
        key = (token_id, state_id)
        with self._lock:
            if key not in self._entries:
                return  # Expired or cancelled. A retry has its own state_id.
            entry = self._entries[key]
            if entry.completion is not None:
                raise OrchestrationInvariantError("Batch worker published a second completion for one attempt")
            if entry.event.is_set():
                return  # Release failure or delivery already settled this entry.
            if type(replay_timeout) is not bool or type(flight_id) is not str or not flight_id:
                raise OrchestrationInvariantError("Invalid batch completion evidence")
            entry.completion = _CompletedSuccess(flight_id, replay_timeout)

    def _wait_for(
        self,
        key: WaiterKey,
        event: threading.Event,
        timeout: float,
        shutdown_event: threading.Event | None,
        waits: LimiterWaitClock | None,
    ) -> TransformResult:
        """Wait for a registered key and own all registry lifecycle operations."""
        token_id, state_id = key
        now = time.monotonic if waits is None else waits.monotonic
        deadline = now() + timeout
        expired = False
        renew_claim = limiter_wait_renewal()
        while not event.is_set():
            if shutdown_event is not None and shutdown_event.is_set():
                # Releasing the row's claim now can fence out an interrupted
                # worker between its call insert and payload materialization.
                drain = waits is not None and waits.needs_shutdown_drain()
                if drain and not event.wait(timeout=_SHUTDOWN_DRAIN_SECONDS):
                    self._take_waiter(key, abandoned=True)
                    raise OrchestrationInvariantError(
                        f"Failed to drain interrupted workers for token {token_id} (state {state_id}) "
                        f"within {_SHUTDOWN_DRAIN_SECONDS}s. Call evidence may be incomplete."
                    )
                self._take_waiter(key, abandoned=not drain)
                raise InterruptedError(f"Shutdown requested while waiting for token {token_id} (state {state_id})")

            if renew_claim is not None and waits is not None and waits.holds_claim():
                try:
                    renew_claim()
                except Exception:
                    self._take_waiter(key, abandoned=True)
                    raise

            remaining = deadline - now()
            if remaining <= 0:
                expired = True
                break

            event.wait(timeout=min(remaining, 0.05))

        # Removal under the publication lock freezes the receipt at expiry.
        result, completion = self._take_waiter(key, abandoned=expired)
        if completion is not None:
            if result is not None and result.status == "error":
                return result
            if expired or (completion.replay_timeout and result is not None):
                if shutdown_event is not None and shutdown_event.is_set():
                    raise InterruptedError(f"Shutdown requested while waiting for token {token_id} (state {state_id})")
                raise BatchDeliveryTimeout(token_id=token_id, state_id=state_id, flight_id=completion.flight_id)
        if expired:
            raise TimeoutError(
                f"No result received for token {token_id} (state {state_id}) within {timeout}s. "
                f"This may indicate a hung transform or insufficient timeout."
            )
        if result is None:
            raise OrchestrationInvariantError("BatchAdapter waiter signaled but result is None — emit() must set result before event.set()")
        return result

    def _take_waiter(self, key: WaiterKey, *, abandoned: bool) -> tuple[TransformResult | None, _CompletedSuccess | None]:
        """Detach the attempt, retaining release failures and completed worker evidence."""
        with self._lock:
            if key not in self._entries:
                return None, None  # clear() raced shutdown.
            entry = self._entries.pop(key)
        if isinstance(entry.result, ExceptionResult):
            failure = entry.result.exception
            # A late row failure cannot displace cancellation or expiry. A
            # failed release thread can itself raise a timeout, so its origin
            # matters independently of the exception class.
            if (
                abandoned
                and entry.completion is None
                and not entry.release_failed
                and not isinstance(failure, contract_errors.TIER_1_ERRORS)
                and isinstance(failure, contract_errors.ROW_SCOPED_PLUGIN_ERRORS)
            ):
                return None, None
            raise failure
        return entry.result, entry.completion

    def emit(self, token: TokenInfo, result: TransformResult | ExceptionResult, state_id: str | None) -> None:
        """Receive result from batch transform's release thread.

        Routes result to the correct waiter based on (token_id, state_id).
        Called by BatchTransformMixin._release_loop() via output port.

        If no entry exists for this (token_id, state_id), the result is
        discarded. This happens when:
        - A timeout occurred and a retry is in progress (correct behavior)
        - A bug caused mismatched state_ids (should not happen)

        Args:
            token: Token for this row
            result: Transform result or wrapped exception
            state_id: State ID for the attempt that produced this result.

        Raises:
            OrchestrationInvariantError: If state_id is None AND no waiter can
                be found by token_id fallback — indicates an executor bug that
                cannot be recovered.
        """
        if state_id is None:
            # state_id=None is an executor bug (state_id should be set by
            # begin_node_state before calling the batch transform). Instead of
            # raising here (which the release loop would catch, retry with the
            # same None, and ultimately leave the waiter hanging until timeout),
            # find the waiter by token_id and deliver the error directly.
            error = OrchestrationInvariantError(
                f"SharedBatchAdapter.emit() called with state_id=None for token "
                f"{token.token_id}. This indicates an executor bug: state_id must "
                f"be set by begin_node_state() before calling the batch transform."
            )
            self._signal_waiters_by_token_id(token.token_id, error)
            return

        key: WaiterKey = (token.token_id, state_id)
        with self._lock:
            if key in self._entries and not self._entries[key].event.is_set():
                # First delivery: store result and wake the waiter.
                # Entry stays until wait() pops it to retrieve the result.
                self._entries[key].deliver(result)
            # If no entry exists or already signaled, result is discarded.
            # No entry: stale result from timed-out attempt.
            # Already signaled: duplicate emit — preserve first-result-wins.

    def fail_pending(self, failure: Exception) -> None:
        """Wake every waiter still blocked on a result with ``failure``.

        Called by the batch transform when its release thread has died: no
        result can arrive any more, so each pending ``wait()`` re-raises the
        failure now instead of timing out after ``batch_wait_timeout``. An
        entry already holding a result keeps it (first result wins).
        """
        import traceback as tb_mod

        exception_result = ExceptionResult(
            exception=failure,
            traceback="".join(tb_mod.format_exception(failure)),
        )
        with self._lock:
            for entry in self._entries.values():
                if not entry.event.is_set():
                    entry.release_failed = True
                    entry.deliver(exception_result)

    def clear(self) -> None:
        """Clear all pending entries.

        For testing and cleanup. In production, normal flow ensures
        all waiters receive results before shutdown.
        """
        with self._lock:
            self._entries.clear()

    def _signal_waiters_by_token_id(self, token_id: str, error: Exception) -> None:
        """Signal all waiters for a token_id with an error when state_id is unknown.

        This handles the case where emit() is called with state_id=None (an
        executor bug). Without state_id we can't construct the exact WaiterKey,
        so we scan all registered entries for matching token_id and deliver
        the error as an ExceptionResult. This ensures waiters fail fast instead
        of hanging until batch_wait_timeout.

        If no matching entry is found, the error is raised (no recovery possible).
        """
        import traceback as tb_mod

        exception_result = ExceptionResult(
            exception=error,
            traceback="".join(tb_mod.format_exception(error)),
        )
        with self._lock:
            matched_keys = [k for k in self._entries if k[0] == token_id]
            if not matched_keys:
                raise error
            for key in matched_keys:
                self._entries[key].deliver(exception_result)
                # Entry stays until wait() pops it
