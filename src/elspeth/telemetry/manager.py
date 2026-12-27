"""TelemetryManager coordinates event emission to configured exporters.

The TelemetryManager is the central hub for telemetry:
1. Receives telemetry events from EventBus
2. Filters events based on configured granularity
3. Queues events for async export via background thread
4. Dispatches to all exporters with failure isolation
5. Tracks health metrics for monitoring
6. Implements aggregate logging to prevent Warning Fatigue

Design principles:
- Telemetry emitted AFTER Landscape recording (Landscape is the legal record)
- Individual exporter failures don't crash the pipeline
- Aggregate logging every 100 total failures (Warning Fatigue prevention)
- Configurable backpressure behavior (BLOCK vs DROP)

Thread Safety:
    TelemetryManager uses a background export thread for async export.
    - handle_event() is called from the pipeline thread (non-blocking)
    - _export_loop() runs in the background export thread
    - _events_dropped, _queue_drops and _observer_failures are protected by
      _dropped_lock (accessed from both threads)
    - All other metrics are only modified by the export thread
    - health_metrics reads are approximately consistent
"""

import queue
import threading
from collections import defaultdict
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Literal, TypedDict

import structlog

import elspeth.contracts.errors as contract_errors
from elspeth.contracts.config import RuntimeTelemetryProtocol
from elspeth.contracts.config.defaults import INTERNAL_DEFAULTS
from elspeth.contracts.enums import BackpressureMode
from elspeth.contracts.events import RowCreated, TelemetryEvent, TransformCompleted
from elspeth.telemetry.circuit_breaker import CircuitBreaker
from elspeth.telemetry.errors import TELEMETRY_TRANSPORT_ERRORS, TelemetryExporterError
from elspeth.telemetry.filtering import should_emit
from elspeth.telemetry.protocols import (
    ExporterDeliveryMetrics,
    ExporterProtocol,
)

logger = structlog.get_logger(__name__)


def _project_event_for_egress(event: TelemetryEvent) -> TelemetryEvent:
    """Remove row-derived fingerprints before any telemetry consumer sees them.

    Nominal subclasses are collapsed to the exact owned base contract. This
    fails closed if a subclass adds hash-bearing metadata: only explicitly
    copied, bounded base fields can reach observers or exporters.
    """
    if isinstance(event, RowCreated):
        return RowCreated(
            timestamp=event.timestamp,
            run_id=event.run_id,
            row_id=event.row_id,
            token_id=event.token_id,
            content_hash=None,
        )
    if isinstance(event, TransformCompleted):
        return TransformCompleted(
            timestamp=event.timestamp,
            run_id=event.run_id,
            row_id=event.row_id,
            token_id=event.token_id,
            node_id=event.node_id,
            plugin_name=event.plugin_name,
            status=event.status,
            duration_ms=event.duration_ms,
            input_hash=None,
            output_hash=None,
        )
    return event


class HealthMetrics(TypedDict):
    """Typed return value for TelemetryManager.health_metrics.

    Operational counters and configuration gauges constructed by the manager itself.
    This is Tier 1 (our data) — not external input.
    """

    configured_exporters: int
    events_attempted: int
    events_delivered: int
    events_failed: int
    events_emitted: int
    events_dropped: int
    queue_drops: int
    observer_failures: int
    exporter_failures: dict[str, int]
    consecutive_total_failures: int
    queue_depth: int
    queue_maxsize: int
    circuit_breakers: dict[str, dict[str, int | str]]
    exporter_delivery: dict[str, ExporterDeliveryMetrics]


class TelemetryManager:
    """Coordinates event emission to configured exporters.

    The TelemetryManager receives telemetry events, queues them for async
    export via a background thread, and dispatches to all exporters. It
    provides failure isolation (one exporter failing doesn't affect others)
    and tracks health metrics for operational monitoring.

    Backpressure modes:
    - BLOCK: handle_event() blocks when queue is full (pipeline slows)
    - DROP: handle_event() drops events when queue is full (pipeline unaffected)

    Failure handling:
    - Individual exporter failures are logged but don't crash the pipeline
    - Aggregate logging every _LOG_INTERVAL failures prevents Warning Fatigue
    - An exporter that fails with an error of its own (no transport failure) ends
      the export for this process. The error is logged once and every event from
      then on is counted as dropped. The run is not told: telemetry never decides
      about it. Only an error that names a fault of the framework itself
      (TIER_1_ERRORS) is raised, by the next flush() or close()
    - If ALL exporters fail _max_consecutive_failures times in a row:
      - fail_on_total_exporter_failure=True: Raise TelemetryExporterError
      - fail_on_total_exporter_failure=False: Log CRITICAL and continue

    Thread Safety:
        Uses background export thread. handle_event() is thread-safe.
        _events_dropped protected by lock (both threads write).
        Other metrics single-writer (export thread only).

    Example:
        >>> from elspeth.telemetry import TelemetryManager
        >>> manager = TelemetryManager(config, exporters=[console_exporter])
        >>> manager.handle_event(run_started_event)
        >>> manager.flush()
        >>> manager.close()
    """

    _LOG_INTERVAL = 100  # Log every 100 total failures

    def __init__(
        self,
        config: RuntimeTelemetryProtocol,
        exporters: list[ExporterProtocol],
        *,
        event_observers: Sequence[Callable[[TelemetryEvent], None]] = (),
    ) -> None:
        """Initialize the TelemetryManager.

        Args:
            config: Runtime telemetry configuration with granularity,
                backpressure_mode, and fail_on_total_exporter_failure settings
            exporters: List of configured exporter instances. May be empty;
                event observers still receive events, but no export is attempted.
            event_observers: Best-effort projections that receive already-audited
                events before exporter granularity filtering.
        """
        self._config = config
        self._exporters = exporters
        self._event_observers = tuple(event_observers)
        self._consecutive_total_failures = 0
        self._max_consecutive_failures = config.max_consecutive_failures

        # Per-exporter circuit breakers for failure isolation
        # Each exporter gets its own breaker so one failing exporter
        # doesn't block events to healthy exporters.
        # Keyed by id(exporter) to handle same-named instances (e.g., two OTLP endpoints).
        # failure_threshold uses config value so per-exporter and total thresholds align:
        # when all breakers trip after N failures, consecutive_total_failures is exactly N.
        self._circuit_breakers: dict[int, CircuitBreaker] = {
            id(exporter): CircuitBreaker(
                exporter.name,  # Name for logging/metrics
                failure_threshold=config.max_consecutive_failures,
                reset_timeout_seconds=60.0,
            )
            for exporter in exporters
        }

        # Health metrics
        self._events_emitted = 0
        self._events_attempted = 0
        self._events_delivered = 0
        self._events_failed = 0
        self._pending_deferred_events = 0
        self._events_dropped = 0
        self._queue_drops = 0
        self._observer_failures = 0
        self._exporter_failures: defaultdict[str, int] = defaultdict(int)
        self._last_logged_drop_count: int = 0

        # Track whether we've already disabled telemetry
        self._disabled = False

        # Set by the first exporter error that is no transport failure. The
        # export thread then only empties the queue, so that nobody waits for it.
        self._export_ended = False

        # Store exception for fail_on_total=True to re-raise on flush().
        # Typed BaseException (not just TelemetryExporterError) to also capture
        # FrameworkBugError/AuditIntegrityError raised in the background thread,
        # which cannot propagate to the main thread directly.
        self._stored_exception: BaseException | None = None

        # Thread coordination
        self._shutdown_event = threading.Event()
        self._dropped_lock = threading.Lock()
        self._export_thread_ready = threading.Event()  # Signals thread is running

        # Queue for async export - read size from INTERNAL_DEFAULTS
        queue_size = int(INTERNAL_DEFAULTS["telemetry"]["queue_size"])
        self._queue: queue.Queue[TelemetryEvent | None] = queue.Queue(maxsize=queue_size)

        # Start export thread (non-daemon to ensure proper cleanup)
        self._export_thread = threading.Thread(
            target=self._export_loop,
            name="telemetry-export",
            daemon=False,
        )
        self._export_thread.start()
        # Wait for thread to be ready (prevents startup race)
        self._export_thread_ready.wait(timeout=5.0)

    def _export_loop(self) -> None:
        """Background thread: consume queue and export.

        Runs until shutdown sentinel (None) is received, whatever an exporter
        raises: flush() and a full queue wait for this thread. Each event is
        dispatched to all exporters with failure isolation.

        Thread Safety:
            Runs exclusively in the export thread. Metrics updates
            (except _events_dropped on total failure) are single-threaded.
        """
        # Signal that export thread is ready to receive events
        self._export_thread_ready.set()

        while True:
            event = self._queue.get()
            try:
                if event is None:  # Shutdown sentinel
                    break
                self._export_one(event)
            except BaseException as e:
                self._count_dropped()
                if self._end_export(e):
                    # Background thread can't raise to main thread directly.
                    self._stored_exception = e
            finally:
                # ALWAYS call task_done() to prevent join() hangs
                # This runs for ALL cases including sentinel (break still executes finally)
                self._queue.task_done()

    def _export_one(self, event: TelemetryEvent) -> None:
        """Export one event, or count it as dropped once the export has ended."""
        if self._export_ended:
            self._count_dropped()
            return
        try:
            self._dispatch_to_exporters(event)
        except TELEMETRY_TRANSPORT_ERRORS as e:
            # Transport failure escaping per-exporter isolation: the event
            # is lost, so record it in the declared drop accounting
            # (health_metrics events_dropped) — never a silent discard — and
            # keep consuming; the loop itself is healthy.
            self._count_dropped()
            logger.error(
                "Telemetry export transport failure — event dropped",
                error_type=type(e).__name__,
                dropped_total=self._events_dropped,
            )

    def _count_dropped(self) -> None:
        with self._dropped_lock:
            self._events_dropped += 1

    def _end_export(self, error: BaseException) -> bool:
        """Take note of an exporter error that is no transport failure. True: it is one that the run must hear of."""
        told, self._export_ended = self._export_ended, True
        if not told:
            # The log is the last place to say it. If the log fails too, the run still ends.
            with suppress(Exception):
                logger.error(
                    "A telemetry exporter failed with an error of its own. "
                    "No more telemetry is exported by this process; the events are counted as dropped",
                    error_type=type(error).__name__,
                )
        return isinstance(error, contract_errors.TIER_1_ERRORS)

    def _dispatch_to_exporters(self, event: TelemetryEvent) -> None:
        """Export to all exporters with failure isolation via circuit breakers.

        Each exporter has its own circuit breaker. When an exporter fails
        repeatedly, its breaker trips OPEN and calls are skipped until the
        reset timeout expires.

        Thread Safety:
            Called only from export thread. _events_dropped protected by lock
            when incrementing on total failure.

        Args:
            event: The telemetry event to export
        """
        failures = 0
        skipped = 0  # Exporters skipped due to open circuit breaker
        successes = 0
        immediate_success = False
        delivered_counts: list[int] = []
        failed_counts: list[int] = []
        deferred = 0

        for exporter in self._exporters:
            breaker = self._circuit_breakers[id(exporter)]

            # Skip exporters with open circuit breakers
            if breaker.is_open():
                skipped += 1
                logger.debug(
                    "Skipping exporter due to open circuit breaker",
                    exporter=exporter.name,
                    event_type=type(event).__name__,
                )
                continue

            try:
                before = _exporter_delivery_metrics(exporter)
                result = exporter.export(event)
                after = _exporter_delivery_metrics(exporter)
                delivered_delta = _metric_delta(before, after, "delivered")
                failed_delta = _metric_delta(before, after, "failed")
                if result is False:
                    breaker.record_failure()
                    failures += 1
                    self._exporter_failures[exporter.name] += 1
                    if failed_delta:
                        failed_counts.append(failed_delta)
                    logger.warning(
                        "Telemetry exporter reported handled failure",
                        exporter=exporter.name,
                        event_type=type(event).__name__,
                        circuit_state=breaker.state.name,
                    )
                    continue
                if after is not None:
                    if delivered_delta:
                        breaker.record_success()
                        successes += 1
                        delivered_counts.append(delivered_delta)
                    else:
                        deferred += 1
                else:
                    breaker.record_success()
                    successes += 1
                    immediate_success = True
            except TELEMETRY_TRANSPORT_ERRORS as e:
                # Transport/IO failure — isolate this exporter, don't crash.
                # Any other exception is a programming error and propagates.
                breaker.record_failure()
                failures += 1
                self._exporter_failures[exporter.name] += 1
                logger.warning(
                    "Telemetry exporter failed",
                    exporter=exporter.name,
                    event_type=type(event).__name__,
                    error_type=type(e).__name__,
                    circuit_state=breaker.state.name,
                )

        # Update metrics based on outcome
        # "Available exporters" = exporters not skipped by circuit breakers
        available_exporters = len(self._exporters) - skipped

        if successes > 0:
            # At least one exporter succeeded
            delivered = 1 if immediate_success else max(delivered_counts, default=1)
            if not immediate_success:
                delivered = min(delivered, self._pending_deferred_events + 1)
                self._pending_deferred_events = max(0, self._pending_deferred_events - max(0, delivered - 1))
            self._events_emitted += delivered
            self._events_delivered += delivered
            self._consecutive_total_failures = 0
        elif available_exporters == 0:
            # All exporters have open circuit breakers — event is dropped.
            # This is NOT a failure: breakers are deliberately skipping calls to
            # allow recovery. When reset_timeout elapses, HALF_OPEN state allows
            # a probe call. If that probe fails, THAT counts as a failure.
            # Counting breaker-open skips as failures would defeat the circuit
            # breaker's purpose — a 60s timeout with high event rate would hit
            # max_consecutive_failures before recovery is even attempted.
            with self._dropped_lock:
                self._events_dropped += 1
                if self._events_dropped - self._last_logged_drop_count >= self._LOG_INTERVAL:
                    logger.warning(
                        "All circuit breakers open - events dropped (awaiting recovery)",
                        dropped_since_last_log=self._events_dropped - self._last_logged_drop_count,
                        dropped_total=self._events_dropped,
                    )
                    self._last_logged_drop_count = self._events_dropped
        elif failures == available_exporters and deferred == 0:
            # ALL available exporters failed this event
            self._consecutive_total_failures += 1
            # Lock required - pipeline thread also writes in DROP mode.
            # Log check MUST be inside lock to prevent race on _last_logged_drop_count
            with self._dropped_lock:
                failed = max(failed_counts, default=1)
                failed = min(failed, self._pending_deferred_events + 1)
                self._pending_deferred_events = max(0, self._pending_deferred_events - max(0, failed - 1))
                self._events_failed += failed
                self._events_dropped += failed
                if self._events_dropped - self._last_logged_drop_count >= self._LOG_INTERVAL:
                    logger.error(
                        "ALL telemetry exporters failing - events dropped",
                        dropped_since_last_log=self._events_dropped - self._last_logged_drop_count,
                        dropped_total=self._events_dropped,
                        consecutive_failures=self._consecutive_total_failures,
                    )
                    self._last_logged_drop_count = self._events_dropped

            # Check if we should crash or disable
            if self._consecutive_total_failures >= self._max_consecutive_failures:
                if self._config.fail_on_total_exporter_failure:
                    # For flush() to raise. Not raised here, where an exporter's own error of this type arrives too.
                    self._stored_exception = TelemetryExporterError(
                        "all",
                        f"All {len(self._exporters)} exporters failed {self._max_consecutive_failures} consecutive times.",
                    )
                    logger.error(
                        "All telemetry exporters failed too often, and the settings make that an error of the command",
                        consecutive_failures=self._consecutive_total_failures,
                    )
                else:
                    logger.critical(
                        "Telemetry disabled after repeated total failures",
                        consecutive_failures=self._consecutive_total_failures,
                        events_dropped=self._events_dropped,
                    )
                    self._disabled = True
        elif deferred:
            # A buffered exporter accepted the event, but no destination has
            # acknowledged delivery yet.  Flush/batch completion resolves it.
            self._pending_deferred_events += 1

    def handle_event(self, event: TelemetryEvent) -> None:
        """Queue event for async export.

        Events are filtered by granularity before queuing. Queue behavior
        depends on backpressure_mode config:
        - BLOCK: Blocks until queue has space (may slow pipeline), with timeout
        - DROP: Drops event if queue is full (pipeline unaffected)

        Thread Safety:
            Safe to call from any thread. Uses thread-safe Event check
            and Queue operations. _events_dropped protected by lock.

        Args:
            event: The telemetry event to process
        """
        # Thread-safe shutdown check
        if self._shutdown_event.is_set():
            return

        export_event = _project_event_for_egress(event)

        # Operator metrics project bounded facts from already-audited events.
        # This intentionally precedes exporter granularity filtering: the AWS
        # lifecycle policy must not enable content-bearing FULL spans merely to
        # retain aggregate external-call metrics.
        for observer in self._event_observers:
            try:
                observer(export_event)
            except Exception as exc:
                # Isolation, not silence: an operator-supplied observer must
                # never break the row, so the failure is contained here — but
                # it is COUNTED into health_metrics["observer_failures"] as
                # well as logged, so a permanently broken observer is visible
                # on the operational surface rather than only in the log
                # stream. Exporter failures are already counted this way; a
                # swallowed observer failure that nothing counted would be the
                # only unrecorded loss in this class.
                with self._dropped_lock:
                    self._observer_failures += 1
                logger.error(
                    "Telemetry event observer failed",
                    observer_type=type(observer).__name__,
                    event_type=type(export_event).__name__,
                    error_type=type(exc).__name__,
                )

        # Skip if telemetry was disabled due to repeated failures
        if self._disabled:
            return

        # Skip if no exporters configured
        if not self._exporters:
            return

        # Filter by granularity
        if not should_emit(export_event, self._config.granularity):
            return

        self._events_attempted += 1

        if self._export_ended:
            self._count_dropped()
            return

        # Check thread readiness and liveness
        if not self._export_thread_ready.is_set():
            logger.warning("Export thread not ready, dropping event")
            with self._dropped_lock:
                self._events_dropped += 1
                self._queue_drops += 1
            return

        if not self._export_thread.is_alive():
            logger.critical("Export thread died, disabling telemetry")
            self._disabled = True
            return

        # Queue event based on backpressure mode
        if self._config.backpressure_mode == BackpressureMode.DROP:
            try:
                self._queue.put_nowait(export_event)
            except queue.Full:
                self._drop_oldest_and_enqueue_newest(export_event)
        else:  # BLOCK (default)
            # Timeout prevents permanent deadlock if export thread dies
            try:
                self._queue.put(export_event, timeout=30.0)
            except queue.Full:
                # Timeout hit - thread may be dead or stuck
                logger.error("BLOCK mode put() timed out - export thread may be stuck")
                with self._dropped_lock:
                    self._events_dropped += 1
                    self._queue_drops += 1

    def _drop_oldest_and_enqueue_newest(self, event: TelemetryEvent) -> None:
        """DROP mode overflow strategy: evict oldest queued event, keep newest.

        Must maintain queue unfinished-task accounting when evicting an item.
        """
        with self._dropped_lock:
            try:
                evicted = self._queue.get_nowait()
                had_evicted = True
            except queue.Empty:
                evicted = None
                had_evicted = False

            try:
                if had_evicted and evicted is None:
                    # Preserve shutdown sentinel if we raced with close().
                    if not TelemetryManager._requeue_shutdown_sentinel(self):
                        # Sentinel could not be restored after bounded retries.
                        # This is recoverable: close() will retry sentinel insertion
                        # independently, and the export thread join has a timeout.
                        # Log and drop the incoming event — never propagate to callers.
                        logger.warning("Could not restore shutdown sentinel during DROP overflow; close() will retry independently")
                        self._events_dropped += 1
                        self._queue_drops += 1
                        self._log_drops_if_needed()
                        return
                elif had_evicted:
                    self._events_dropped += 1
                    self._queue_drops += 1
                    self._log_drops_if_needed()

                try:
                    self._queue.put_nowait(event)
                except queue.Full:
                    # Race: queue refilled before we could enqueue the newest.
                    # Count the incoming event as dropped.
                    self._events_dropped += 1
                    self._queue_drops += 1
                    self._log_drops_if_needed()
                    return
            finally:
                if had_evicted:
                    # Decrement evicted unfinished task AFTER enqueue attempt.
                    # This prevents queue.join() from observing a transient zero
                    # while the replacement event is being queued.
                    self._queue.task_done()

    def _requeue_shutdown_sentinel(self) -> bool:
        """Reinsert shutdown sentinel evicted during DROP-mode overflow.

        Must be called while holding _dropped_lock.

        Returns:
            True if the sentinel was re-enqueued; False if it could not be
            restored after bounded retries. Callers must degrade gracefully on
            False — telemetry must never propagate failures to pipeline code.
        """
        pending_task_done = 0
        max_attempts = self._queue.maxsize + 10  # Safety margin for close races

        try:
            for _ in range(max_attempts):
                try:
                    self._queue.put_nowait(None)
                    return True
                except queue.Full:
                    # Queue refilled by in-flight producer. Evict one item and retry.
                    try:
                        displaced = self._queue.get_nowait()
                        pending_task_done += 1
                    except queue.Empty:
                        continue

                    if displaced is not None:
                        self._events_dropped += 1
                        self._queue_drops += 1
                        self._log_drops_if_needed()
        finally:
            # Keep unfinished-task accounting balanced for any displaced items.
            for _ in range(pending_task_done):
                self._queue.task_done()

        return False

    def _log_drops_if_needed(self) -> None:
        """Log aggregate drop message if threshold reached.

        Must be called while holding _dropped_lock.
        """
        if self._events_dropped - self._last_logged_drop_count >= self._LOG_INTERVAL:
            logger.warning(
                "Telemetry events dropped due to backpressure",
                dropped_since_last_log=self._events_dropped - self._last_logged_drop_count,
                dropped_total=self._events_dropped,
                backpressure_mode="drop",
            )
            self._last_logged_drop_count = self._events_dropped

    @property
    def health_metrics(self) -> HealthMetrics:
        """Return telemetry health metrics for monitoring.

        Returns a snapshot of telemetry health:
        - configured_exporters: Number of configured exporter instances, including
          same-named destinations. Zero explicitly identifies an enabled manager
          with no export destination; disabled telemetry returns no manager.
          This is configuration, not availability or delivery success, and remains
          unchanged by circuit failures or shutdown.
        - events_emitted: Successfully delivered to at least one exporter
        - events_dropped: Failed to deliver (queue full or all exporters failed)
        - queue_drops: Enqueue/backpressure losses only; excludes exporter failures
        - observer_failures: Event-observer callbacks that raised; the raise is
          contained so it cannot break a row, and counted here so it is not silent
        - exporter_failures: Per-exporter failure counts
        - consecutive_total_failures: Current streak of total failures
        - queue_depth: Current number of events in queue
        - queue_maxsize: Maximum queue capacity
        - circuit_breakers: Per-exporter circuit breaker state and metrics

        Thread Safety:
            Reads are approximately consistent. _events_dropped and
            _queue_drops use a lock for consistency with concurrent writes.
            Other metrics may be slightly stale but this is acceptable for
            operational monitoring.

        Returns:
            Typed health metrics snapshot.
        """
        with self._dropped_lock:
            events_dropped = self._events_dropped
            queue_drops = self._queue_drops
            observer_failures = self._observer_failures
        return {
            "configured_exporters": len(self._exporters),
            "events_attempted": self._events_attempted,
            "events_delivered": self._events_delivered,
            "events_failed": self._events_failed,
            "events_emitted": self._events_emitted,
            "events_dropped": events_dropped,
            "queue_drops": queue_drops,
            "observer_failures": observer_failures,
            "exporter_failures": dict(self._exporter_failures),
            "consecutive_total_failures": self._consecutive_total_failures,
            "queue_depth": self._queue.qsize(),
            "queue_maxsize": self._queue.maxsize,
            # Use indexed keys to preserve same-named exporters (e.g., two OTLP endpoints).
            # The internal _circuit_breakers is keyed by id(exporter) which isn't serializable,
            # so we use sequential indexing with the name for human readability.
            "circuit_breakers": {f"{breaker.name}_{i}": breaker.metrics for i, breaker in enumerate(self._circuit_breakers.values())},
            "exporter_delivery": {
                f"{exporter.name}_{i}": metrics
                for i, exporter in enumerate(self._exporters)
                if (metrics := _exporter_delivery_metrics(exporter)) is not None
            },
        }

    def _reconcile_deferred_delivery(self, *, delivered: int, failed: int, dropped: int) -> None:
        """Resolve shared pending events once after all exporters report deltas."""

        delivered = min(delivered, self._pending_deferred_events)
        unresolved = self._pending_deferred_events - delivered
        failed = min(failed, unresolved)
        dropped = min(dropped, unresolved)
        self._events_delivered += delivered
        self._events_emitted += delivered
        self._events_failed += failed
        with self._dropped_lock:
            self._events_dropped += dropped
        self._pending_deferred_events -= delivered + max(failed, dropped)

    def flush(self) -> None:
        """Wait for queue to drain, then flush exporters.

        Blocks until all queued events have been processed by the export
        thread, then flushes each exporter's internal buffer.

        Exporter flush failures are logged but don't raise - telemetry
        should not crash the pipeline.

        Raises:
            TelemetryExporterError: If fail_on_total_exporter_failure=True
                and all exporters failed repeatedly during processing.
            One of TIER_1_ERRORS: If an exporter raised it. Any other error of
                an exporter is logged and counted, and is not raised.
        """
        if not self._shutdown_event.is_set():
            self._queue.join()  # Wait for all queued events to be processed

        # Re-raise stored exception from background thread (fail_on_total=True)
        if self._stored_exception is not None:
            exc = self._stored_exception
            try:
                raise exc
            finally:
                self._stored_exception = None  # Clear to allow recovery

        delivered_on_flush = 0
        failed_on_flush = 0
        dropped_on_flush = 0
        for exporter in self._exporters:
            try:
                before = _exporter_delivery_metrics(exporter)
                result = exporter.flush()
                after = _exporter_delivery_metrics(exporter)
                delivered_delta = _metric_delta(before, after, "delivered")
                delivered_on_flush = max(delivered_on_flush, delivered_delta)
                failed_on_flush = max(failed_on_flush, _metric_delta(before, after, "failed"))
                dropped_on_flush = max(dropped_on_flush, _metric_delta(before, after, "dropped"))
                if result is False:
                    breaker = self._circuit_breakers[id(exporter)]
                    breaker.record_failure()
                    self._exporter_failures[exporter.name] += 1
                    logger.warning(
                        "Exporter reported handled flush failure",
                        exporter=exporter.name,
                        circuit_state=breaker.state.name,
                    )
                elif delivered_delta:
                    self._circuit_breakers[id(exporter)].record_success()
            except TELEMETRY_TRANSPORT_ERRORS as e:
                # Transport/IO failure — log, don't crash.
                logger.warning(
                    "Exporter flush failed",
                    exporter=exporter.name,
                    error_type=type(e).__name__,
                )
            except Exception as e:
                if self._end_export(e):
                    raise

        self._reconcile_deferred_delivery(delivered=delivered_on_flush, failed=failed_on_flush, dropped=dropped_on_flush)
        if delivered_on_flush:
            self._consecutive_total_failures = 0

    def close(self) -> None:
        """Shutdown export thread and close exporters.

        Shutdown Sequence (order is critical to avoid deadlock/data loss):
        1. Signal shutdown to reject new events
        2. Send sentinel FIRST (before waiting) - thread processes remaining
           events then exits when it sees the sentinel
        3. Wait for thread to exit (implicitly waits for queue drain)
        4. Close exporters

        CRITICAL: Do NOT call queue.join() before sending sentinel - this
        creates a race condition where the thread may block on get() after
        join() completes but before sentinel arrives.

        Should be called at pipeline shutdown. Releases exporter resources, and
        logs the number of lost events if an exporter error ended the export.
        Close failures are logged but don't raise, except TIER_1_ERRORS.
        """
        # 1. Signal shutdown - prevents new events from being queued
        self._shutdown_event.set()

        # 2. Send sentinel FIRST - thread will process remaining events
        #    then exit when it sees the sentinel.
        #
        #    CRITICAL: We MUST guarantee sentinel insertion. If queue is full,
        #    drain items until we can insert. Since shutdown is signaled, no
        #    new events will be queued, so draining is safe.
        sentinel_sent = False
        for _ in range(self._queue.maxsize + 10):  # +10 for safety margin
            try:
                self._queue.put(None, timeout=0.1)
                sentinel_sent = True
                break
            except queue.Full:
                # Queue full - drain one item and retry
                try:
                    discarded = self._queue.get_nowait()
                    self._queue.task_done()
                    if discarded is not None:
                        logger.debug(
                            "Discarded event during shutdown drain",
                            event_type=type(discarded).__name__,
                        )
                except queue.Empty:
                    # Queue became empty between put and get - try put again
                    pass

        if not sentinel_sent:
            logger.error("Failed to send shutdown sentinel after drain attempts - export thread may hang")

        # 3. Wait for thread to exit (this implicitly waits for queue drain
        #    because thread processes all events before exiting on sentinel)
        self._export_thread.join(timeout=5.0)
        if self._export_thread.is_alive():
            logger.error("Export thread did not exit cleanly within timeout")

        # 4. Close exporters. Successful infrastructure lifecycle is not
        # duplicated into logs; only telemetry-system failures below are logged.
        delivered_on_close = 0
        failed_on_close = 0
        dropped_on_close = 0
        for exporter in self._exporters:
            try:
                before = _exporter_delivery_metrics(exporter)
                exporter.close()
                after = _exporter_delivery_metrics(exporter)
                delivered_on_close = max(delivered_on_close, _metric_delta(before, after, "delivered"))
                failed_on_close = max(failed_on_close, _metric_delta(before, after, "failed"))
                dropped_on_close = max(dropped_on_close, _metric_delta(before, after, "dropped"))
                lifecycle_failures = _metric_delta(before, after, "lifecycle_failures")
                if lifecycle_failures:
                    breaker = self._circuit_breakers[id(exporter)]
                    breaker.record_failure()
                    self._exporter_failures[exporter.name] += lifecycle_failures
            except TELEMETRY_TRANSPORT_ERRORS as e:
                # Transport/IO failure — log, don't crash.
                logger.warning(
                    "Exporter close failed",
                    exporter=exporter.name,
                    error_type=type(e).__name__,
                )
            except Exception as e:
                if self._end_export(e):
                    raise

        self._reconcile_deferred_delivery(delivered=delivered_on_close, failed=failed_on_close, dropped=dropped_on_close)
        if self._export_ended and self._events_dropped:
            with suppress(Exception):
                logger.warning("Telemetry events were lost in this process", events_dropped=self._events_dropped)


_DELIVERY_METRICS_ABSENT = object()


def _exporter_delivery_metrics(exporter: ExporterProtocol) -> ExporterDeliveryMetrics | None:
    """Read and validate the optional exporter-native delivery capability.

    The capability is probed with ``getattr(..., _DELIVERY_METRICS_ABSENT)``
    and NEVER with a ``runtime_checkable`` ``Protocol`` ``isinstance()``
    check. Exporters reach here from third-party pluggy plugins via
    ``elspeth_get_exporters`` with no type gate in front of them, and since
    Python 3.12 a runtime-checkable Protocol's ``__instancecheck__`` resolves
    members through ``inspect.getattr_static``, which deliberately bypasses
    ``__getattr__``. A perfectly valid third-party exporter that forwards
    ``delivery_metrics`` from a wrapped implementation therefore failed the
    check and its delivery accounting vanished silently — no error, no log
    (ADR-032, same defect class as elspeth-9ea866438b). Do not "harden" this
    back into a Protocol check.

    Absence stays a legitimate answer: this is an OPTIONAL capability and
    ``None`` means "this exporter does not report delivery metrics", which
    every caller already handles. Malformed metrics that ARE present remain a
    hard raise here, so a broken exporter is loud rather than silently ignored:
    the manager then ends the export and says so in the log.

    ``getattr`` absorbs only ``AttributeError``. An exporter whose
    ``delivery_metrics`` raises anything else propagates that exception rather
    than being downgraded to "capability absent".
    """
    metrics = getattr(exporter, "delivery_metrics", _DELIVERY_METRICS_ABSENT)
    if metrics is _DELIVERY_METRICS_ABSENT:
        return None

    if type(metrics) is not dict:
        raise TypeError("delivery_metrics must be a dict")

    attempted = metrics["attempted"]
    delivered = metrics["delivered"]
    failed = metrics["failed"]
    dropped = metrics["dropped"]
    pending = metrics["pending"]
    consecutive_failures = metrics["consecutive_failures"]
    last_success_unix_nano = metrics["last_success_unix_nano"]
    lifecycle_failures = metrics["lifecycle_failures"]

    counters = (
        ("attempted", attempted),
        ("delivered", delivered),
        ("failed", failed),
        ("dropped", dropped),
        ("pending", pending),
        ("consecutive_failures", consecutive_failures),
        ("lifecycle_failures", lifecycle_failures),
    )
    for key, value in counters:
        if type(value) is not int:
            raise TypeError(f"delivery_metrics[{key!r}] must be an int")
        if value < 0:
            raise ValueError(f"delivery_metrics[{key!r}] must be non-negative")
    if last_success_unix_nano is not None and type(last_success_unix_nano) is not int:
        raise TypeError("delivery_metrics['last_success_unix_nano'] must be an int or None")
    if last_success_unix_nano is not None and last_success_unix_nano < 0:
        raise ValueError("delivery_metrics['last_success_unix_nano'] must be non-negative")

    return {
        "attempted": attempted,
        "delivered": delivered,
        "failed": failed,
        "dropped": dropped,
        "pending": pending,
        "consecutive_failures": consecutive_failures,
        "last_success_unix_nano": last_success_unix_nano,
        "lifecycle_failures": lifecycle_failures,
    }


def _metric_delta(
    before: ExporterDeliveryMetrics | None,
    after: ExporterDeliveryMetrics | None,
    key: Literal["delivered", "failed", "dropped", "lifecycle_failures"],
) -> int:
    if before is None or after is None:
        return 0
    old = before[key]
    new = after[key]
    if type(old) is not int:
        raise TypeError(f"delivery_metrics[{key!r}] before value must be an int")
    if type(new) is not int:
        raise TypeError(f"delivery_metrics[{key!r}] after value must be an int")
    delta = new - old
    if delta < 0:
        raise ValueError(f"delivery_metrics[{key!r}] regressed from {old} to {new}")
    return delta
