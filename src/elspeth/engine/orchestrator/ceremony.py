"""RunCeremony: telemetry emission and run lifecycle event helpers.

Extracted from Orchestrator (core.py) — these methods touch only
``self._telemetry`` and ``self._events`` and have no dependencies on
the rest of the Orchestrator state.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError
from elspeth.contracts.events import (
    PhaseError,
    PipelinePhase,
    RunCompletionStatus,
    RunFinished,
    RunSummary,
)
from elspeth.contracts.run_result import RunResult
from elspeth.contracts.source_end import SourceCutShort
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.engine._best_effort import best_effort
from elspeth.engine.orchestrator.counter_classification import TERMINAL_PAIR_COUNTER_EFFECTS
from elspeth.engine.orchestrator.run_status import cli_completion_for, derive_terminal_status_from_audit

if TYPE_CHECKING:
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.contracts.events import TelemetryEvent
    from elspeth.contracts.scheduler import FollowerResultFact
    from elspeth.core.events import EventBusProtocol
    from elspeth.engine.orchestrator.ports import TelemetryManagerProtocol
    from elspeth.engine.orchestrator.run_finalization import RunFinalization


def _failed_result_from_audit(factory: RecorderFactory, run_id: str) -> tuple[RunResult, int] | None:
    """Derive a FAILED run's outcome counts and its rows discarded by a source from the durable audit, or None.

    Sink-bound outcomes enter the audit only at sink finalization, so the live
    result can include rows that never reached their sink. ``None`` means the
    derive failed and the counts are unknown. ``best_effort`` re-raises Tier-1
    errors, exactly as a ``finalize_run`` failure propagates.
    """
    derived: tuple[RunResult, int] | None = None
    with best_effort("Failed run audit summary derive", run_id=run_id):
        _, audit_counters = derive_terminal_status_from_audit(factory, run_id, allow_finalization_abandonment=True)
        discarded = factory.run_status_projection.count_rows_discarded_by_source(run_id)
        derived = audit_counters.to_run_result(run_id, RunStatus.FAILED), discarded
    return derived


class RunCeremony:
    def __init__(
        self,
        *,
        events: EventBusProtocol,
        telemetry: TelemetryManagerProtocol | None,
    ) -> None:
        self._events = events
        self._telemetry = telemetry

    def emit_telemetry(self, event: TelemetryEvent) -> None:
        """Emit telemetry event if manager is configured.

        Telemetry is emitted AFTER Landscape recording succeeds. Landscape is
        the legal record; telemetry is operational visibility.

        Args:
            event: The telemetry event to emit
        """
        if self._telemetry is not None:
            self._telemetry.handle_event(event)

    def flush_telemetry(self) -> None:
        """Flush telemetry events if manager is configured.

        Ensures queued telemetry is exported before returning control to caller.
        """
        if self._telemetry is not None:
            self._telemetry.flush()

    def emit_run_finished(
        self,
        *,
        run_id: str,
        status: RunStatus,
        row_count: int,
        duration_seconds: float,
    ) -> None:
        """Emit the terminal RunFinished telemetry event."""
        self.emit_telemetry(
            RunFinished(
                timestamp=datetime.now(UTC),
                run_id=run_id,
                status=status,
                row_count=row_count,
                duration_ms=duration_seconds * 1000,
            )
        )

    def emit_run_summary(
        self,
        *,
        run_id: str,
        status: RunCompletionStatus,
        rows_processed: int,
        rows_succeeded: int,
        rows_failed: int,
        rows_quarantined: int,
        rows_sent_to_fallback: int,
        rows_split_or_combined: bool,
        rows_discarded_by_source: int,
        duration_seconds: float,
        exit_code: int,
        rows_routed_success: int = 0,
        rows_routed_failure: int = 0,
        routed_destinations: Mapping[str, int] | tuple[tuple[str, int], ...] = (),
        collector_groups_failed: int = 0,
        outcome_counts_known: bool = True,
        rows_processed_known: bool = True,
        sources_cut_short: tuple[SourceCutShort, ...],
    ) -> None:
        """Emit the terminal operator-facing RunSummary event."""
        if isinstance(routed_destinations, Mapping):
            destination_items = tuple(routed_destinations.items())
        else:
            destination_items = tuple(routed_destinations)
        self._events.emit(
            RunSummary(
                run_id=run_id,
                status=status,
                total_rows=rows_processed,
                succeeded=rows_succeeded,
                failed=rows_failed,
                quarantined=rows_quarantined,
                sent_to_fallback=rows_sent_to_fallback,
                rows_split_or_combined=rows_split_or_combined,
                discarded_by_source=rows_discarded_by_source,
                duration_seconds=duration_seconds,
                exit_code=exit_code,
                routed_success=rows_routed_success,
                routed_failure=rows_routed_failure,
                routed_destinations=destination_items,
                collector_groups_failed=collector_groups_failed,
                outcome_counts_known=outcome_counts_known,
                total_rows_known=rows_processed_known,
                sources_cut_short=sources_cut_short,
            )
        )

    def emit_partial_summary(
        self,
        *,
        run_id: str,
        result: RunResult,
        rows_discarded_by_source: int,
        start_time: float,
    ) -> None:
        """Emit a PARTIAL summary for post-completion failures such as export."""
        total_duration = time.perf_counter() - start_time
        self.emit_run_summary(
            run_id=run_id,
            status=RunCompletionStatus.PARTIAL,
            rows_processed=result.rows_processed,
            rows_succeeded=result.rows_succeeded,
            rows_failed=result.rows_failed,
            rows_quarantined=result.rows_quarantined,
            rows_sent_to_fallback=result.rows_sent_to_fallback,
            rows_split_or_combined=result.rows_split_or_combined,
            rows_discarded_by_source=rows_discarded_by_source,
            duration_seconds=total_duration,
            exit_code=1,
            rows_routed_success=result.rows_routed_success,
            rows_routed_failure=result.rows_routed_failure,
            routed_destinations=result.routed_destinations,
            collector_groups_failed=result.collector_groups_failed,
            sources_cut_short=result.sources_cut_short,
        )

    def emit_phase_error(
        self,
        phase: PipelinePhase,
        error: BaseException,
        target: str | None = None,
    ) -> None:
        """Best-effort PhaseError emission that never masks the original exception.

        Called from except blocks before re-raise. If PhaseError construction
        or EventBus.emit() fails (e.g., handler bug), the original exception
        must take precedence — observable telemetry is secondary to preserving
        the actual error.
        """
        with best_effort(
            "PhaseError emission",
            phase=phase.value,
            original_error=type(error).__name__,
            target=target,
        ):
            self._events.emit(PhaseError.from_exception(phase=phase, error=error, target=target))

    def safe_flush_telemetry(self) -> None:
        """Flush telemetry in a finally block, preserving any pending exception.

        flush_telemetry() can raise more than TelemetryExporterError: the
        TelemetryManager re-raises ANY exception stored by its export thread on
        flush() (manager.py), including non-transport programming errors. When a
        run exception is already in flight, none of these may replace it —
        telemetry failures must not mask run errors — so the flush runs inside
        best_effort, which logs and suppresses any Exception. When no run
        exception is pending, a telemetry failure should surface rather than
        vanish, so the flush runs raw and propagates.

        EXCEPTION: Tier-1 / audit-integrity errors always propagate, even with a
        run exception pending — audit corruption outranks even the primary
        failure. The export thread stores FrameworkBugError/AuditIntegrityError
        (manager.py types _stored_exception as BaseException for exactly this),
        and these are not-yet-surfaced audit signals; best_effort's broad
        suppression would silently discard them, so they are re-raised before it.
        Mirrors the cli.py _close_orchestrator_resources teardown guard.

        (Previously this caught only TelemetryExporterError, so a stored
        programming error escaped the finally and replaced the run error —
        elspeth-1e4ca5b1db.)
        """
        import sys

        # Live attribute access of the lazily materialized TIER_1_ERRORS tuple —
        # never a from-import snapshot (which would capture an empty/stale tuple
        # and let Tier-1 errors fall through to best_effort's broad suppression).
        import elspeth.contracts.errors as contract_errors

        if sys.exc_info()[0] is not None:
            try:
                self.flush_telemetry()
            except contract_errors.TIER_1_ERRORS:
                raise
            except Exception:
                # Re-raise inside best_effort so its safe, class-only logging and
                # suppression apply to non-Tier-1 telemetry failures.
                with best_effort("Telemetry flush during exception cleanup"):
                    raise
        else:
            self.flush_telemetry()

    def emit_interrupted_ceremony(
        self,
        run_id: str,
        factory: RecorderFactory,
        shutdown_exc: GracefulShutdownError,
        start_time: float,
        *,
        finalization: RunFinalization,
        coordination_token: CoordinationToken,
        prior_follower_results: Counter[FollowerResultFact] | None = None,
    ) -> None:
        """Emit telemetry and EventBus events for a gracefully interrupted run.

        Shared between run() and resume() — the interrupted ceremony is identical
        in both paths: finalize as INTERRUPTED, emit RunFinished, emit RunSummary.

        ``coordination_token`` (ADR-030) is threaded into the finalize, whose
        epoch fence refuses a deposed leader's ceremony — "the run is no
        longer its to fail" (§C.4 row 4). Every ceremony call site wraps this
        in ``best_effort``, which logs-and-suppresses: a deposed leader's
        ``RunLeadershipLostError`` is swallowed and the process exits WITHOUT
        stamping INTERRUPTED over the new leader's progress. That is the
        designed semantics; the ``fence_refusal`` event (written by the
        fenced verb before the raise propagates into ``best_effort``) is the
        audit trace.
        """

        total_duration = time.perf_counter() - start_time
        finalization.finalize(factory, RunStatus.INTERRUPTED, coordination_token=coordination_token)
        # Finalization fences further follower writes. Only the decisions since
        # this attempt began belong beside its live leader counters. The caller
        # re-raises this same exception after publishing the summary.
        decisions = Counter(factory.scheduler.reads.follower_results(run_id=run_id))
        if prior_follower_results is not None:
            decisions.subtract(prior_follower_results)
        increments: Counter[str] = Counter()
        for fact, count in decisions.items():
            if count < 0:
                raise AuditIntegrityError(f"Run {run_id!r} lost committed follower decisions during resume.")
            for field in TERMINAL_PAIR_COUNTER_EFFECTS[(fact.outcome, fact.path)].increments:
                increments[field] += count
        shutdown_exc.rows_succeeded += increments["rows_succeeded"]
        shutdown_exc.rows_failed += increments["rows_failed"]
        shutdown_exc.rows_quarantined += increments["rows_quarantined"]
        shutdown_exc.rows_sent_to_fallback += increments["rows_sent_to_fallback"]
        if any(increments[name] for name in ("rows_forked", "rows_expanded", "rows_coalesced", "rows_buffered")):
            shutdown_exc.rows_split_or_combined = True

        summary_status, exit_code = cli_completion_for(RunStatus.INTERRUPTED)
        collector_groups_failed = factory.run_status_projection.count_failed_collector_groups(run_id)
        rows_discarded_by_source = factory.run_status_projection.count_rows_discarded_by_source(run_id)

        self.emit_run_finished(
            run_id=run_id,
            status=RunStatus.INTERRUPTED,
            row_count=shutdown_exc.rows_processed,
            duration_seconds=total_duration,
        )
        self.emit_run_summary(
            run_id=run_id,
            status=summary_status,
            rows_processed=shutdown_exc.rows_processed,
            rows_succeeded=shutdown_exc.rows_succeeded,
            rows_failed=shutdown_exc.rows_failed,
            rows_quarantined=shutdown_exc.rows_quarantined,
            rows_sent_to_fallback=shutdown_exc.rows_sent_to_fallback,
            rows_split_or_combined=shutdown_exc.rows_split_or_combined,
            rows_discarded_by_source=rows_discarded_by_source,
            duration_seconds=total_duration,
            exit_code=exit_code,
            rows_routed_success=shutdown_exc.rows_routed_success,
            rows_routed_failure=shutdown_exc.rows_routed_failure,
            routed_destinations=shutdown_exc.routed_destinations,
            collector_groups_failed=collector_groups_failed,
            sources_cut_short=factory.run_status_projection.sources_cut_short(run_id),
        )

    def emit_failed_ceremony(
        self,
        run_id: str,
        factory: RecorderFactory,
        start_time: float,
        result: RunResult | None = None,
        *,
        finalization: RunFinalization,
        coordination_token: CoordinationToken,
    ) -> None:
        """Emit telemetry and EventBus events for a failed run.

        Finalizes the run as FAILED, emits RunFinished telemetry and RunSummary
        with the best available metrics. Shared between run() (when
        run_completed=False) and resume().

        ``coordination_token`` (ADR-030) is threaded into the finalize, whose epoch fence
        refuses a deposed leader's ceremony — "the run is no longer its to
        fail" (§C.4 row 4). Every ceremony call site wraps this in
        ``best_effort``, which logs-and-suppresses: a deposed leader's
        ``RunLeadershipLostError`` is swallowed and the process exits WITHOUT
        stamping FAILED over the new leader's progress. That is the designed
        semantics; the ``fence_refusal`` event (written by the fenced verb
        before the raise propagates into ``best_effort``) is the audit trace.
        """

        total_duration = time.perf_counter() - start_time
        finalization.finalize(factory, RunStatus.FAILED, coordination_token=coordination_token)
        self.emit_failed_summary(run_id, factory, total_duration, result)

    def emit_failed_summary(self, run_id: str, factory: RecorderFactory, total_duration: float, result: RunResult | None = None) -> None:
        """Publish RunFinished and RunSummary for a durably failed run."""
        # Rows processed: the live counter is the canonical per-source-row
        # figure (one per row pulled from the source). The audit's figure counts
        # only rows with a completed outcome, which a failed run's in-flight
        # rows lack, so it is used only when there is no live result.
        live_rows_processed = None if result is None else result.rows_processed
        # A Tier-1 error from this derive ends the ceremony here, before
        # RunFinished, as a Tier-1 ``finalize_run`` error does.
        audit_result = _failed_result_from_audit(factory, run_id)
        summary_status, exit_code = cli_completion_for(RunStatus.FAILED)

        if audit_result is None:
            # The FAILED stamp is durable but the outcome counts are unknown;
            # the summary says so rather than reporting zero as confirmed.
            # Without a live result the rows processed are unknown too.
            # RunFinished.row_count has no unknown form, so it keeps 0 then.
            self.emit_run_finished(
                run_id=run_id,
                status=RunStatus.FAILED,
                row_count=0 if live_rows_processed is None else live_rows_processed,
                duration_seconds=total_duration,
            )
            self.emit_run_summary(
                run_id=run_id,
                status=summary_status,
                rows_processed=0 if live_rows_processed is None else live_rows_processed,
                rows_succeeded=0,
                rows_failed=0,
                rows_quarantined=0,
                rows_sent_to_fallback=0,
                rows_split_or_combined=False,
                rows_discarded_by_source=0,
                duration_seconds=total_duration,
                exit_code=exit_code,
                outcome_counts_known=False,
                rows_processed_known=live_rows_processed is not None,
                sources_cut_short=(),
            )
            return
        failed_result, rows_discarded_by_source = audit_result
        rows_processed = failed_result.rows_processed if live_rows_processed is None else live_rows_processed
        self.emit_run_finished(
            run_id=run_id,
            status=RunStatus.FAILED,
            row_count=rows_processed,
            duration_seconds=total_duration,
        )
        self.emit_run_summary(
            run_id=run_id,
            status=summary_status,
            rows_processed=rows_processed,
            rows_succeeded=failed_result.rows_succeeded,
            rows_failed=failed_result.rows_failed,
            rows_quarantined=failed_result.rows_quarantined,
            rows_sent_to_fallback=failed_result.rows_sent_to_fallback,
            rows_split_or_combined=failed_result.rows_split_or_combined,
            rows_discarded_by_source=rows_discarded_by_source,
            duration_seconds=total_duration,
            exit_code=exit_code,
            rows_routed_success=failed_result.rows_routed_success,
            rows_routed_failure=failed_result.rows_routed_failure,
            routed_destinations=failed_result.routed_destinations,
            collector_groups_failed=failed_result.collector_groups_failed,
            sources_cut_short=failed_result.sources_cut_short,
        )
