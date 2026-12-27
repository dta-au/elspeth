"""CLI event formatter factories for pipeline execution output.

Provides factory functions that return event handler maps for console
(human-readable) and JSON (structured) output formats. Each factory
returns a dict mapping event types to handler callables, suitable for
subscribing to an EventBus.

Extracted from cli.py to eliminate ~200 lines of duplicated formatters
between _execute_pipeline_with_instances() and _execute_resume_with_instances().
"""

from __future__ import annotations

import json
from collections.abc import Callable

import typer

from elspeth.cli_output import machine_document
from elspeth.contracts.cli import ProgressEvent
from elspeth.contracts.events import (
    PhaseCompleted,
    PhaseError,
    PhaseStarted,
    RunCompletionStatus,
    RunStarted,
    RunSummary,
)
from elspeth.core.events import EventBusProtocol


def create_console_formatters(prefix: str = "Run") -> dict[type, Callable[..., None]]:
    """Create console formatters for human-readable CLI output.

    Args:
        prefix: Label for the summary line (e.g. "Run" or "Resume").
    """

    def _format_run_started(event: RunStarted) -> None:
        policy = event.rate_limit_policy
        if not policy.enabled:
            typer.echo("Rate limits: disabled")
            return
        cap = policy.default_limiter_wait_seconds
        wait = "no wait cap" if cap is None else f"{cap}s wait cap"
        noun = "service" if policy.service_count == 1 else "services"
        typer.echo(f"Rate limits: {policy.default_requests_per_minute}/min default, {wait}; {policy.service_count} {noun} configured")

    def _format_phase_started(event: PhaseStarted) -> None:
        target_info = f" → {event.target}" if event.target else ""
        typer.echo(f"[{event.phase.value.upper()}] {event.action.value.capitalize()}{target_info}...")

    def _format_phase_completed(event: PhaseCompleted) -> None:
        duration_str = f"{event.duration_seconds:.2f}s" if event.duration_seconds < 60 else f"{event.duration_seconds / 60:.1f}m"
        typer.echo(f"[{event.phase.value.upper()}] ✓ Completed in {duration_str}")

    def _format_phase_error(event: PhaseError) -> None:
        target_info = f" ({event.target})" if event.target else ""
        typer.echo(f"[{event.phase.value.upper()}] ✗ Error{target_info}: {event.error_type}: {event.error_message}", err=True)

    def _format_run_summary(event: RunSummary) -> None:
        status_symbols = {
            RunCompletionStatus.COMPLETED: "✓",
            RunCompletionStatus.PARTIAL: "⚠",
            RunCompletionStatus.FAILED: "✗",
            RunCompletionStatus.INTERRUPTED: "⏸",
        }
        symbol = status_symbols[event.status]
        if not event.outcome_counts_known:
            rows_part = f"{event.total_rows:,} rows processed" if event.total_rows_known else "rows processed unknown"
            typer.echo(
                f"\n{symbol} {prefix} {event.status.value.upper()}: "
                f"{rows_part} | "
                "outcome counts unknown (audit summary unavailable) | "
                f"{event.duration_seconds:.2f}s total"
            )
            return
        routed_summary = ""
        if (event.routed_success + event.routed_failure) > 0:
            dest_parts = [f"{name}:{count}" for name, count in event.routed_destinations]
            dest_str = ", ".join(dest_parts) if dest_parts else ""
            routed_summary = f" | →{event.routed_success + event.routed_failure:,} routed"
            if dest_str:
                routed_summary += f" ({dest_str})"
        collector_group_summary = ""
        if event.collector_groups_failed:
            group_label = "group" if event.collector_groups_failed == 1 else "groups"
            collector_group_summary = f" | {event.collector_groups_failed:,} collector {group_label} failed"
        # The quarantined rows are a part of the failed ones; the rows sent to a
        # fallback are neither succeeded nor failed.
        quarantined_part = " (part of the failed)" if event.quarantined else ""
        fallback_summary = f" | ⤷{event.sent_to_fallback:,} sent to a fallback output" if event.sent_to_fallback else ""
        # A row that its source discarded was never processed.
        discarded_summary = f" | {event.discarded_by_source:,} discarded by the source" if event.discarded_by_source else ""
        if event.status is RunCompletionStatus.COMPLETED and event.total_rows == 0:
            # The audit record calls this run empty: say so, and why.
            symbol, cause = ("⚠", "no row was taken") if event.discarded_by_source else ("✓", "the source gave none")
            typer.echo(f"\n{symbol} {prefix} EMPTY: 0 rows processed, {cause}{discarded_summary} | {event.duration_seconds:.2f}s total")
            return
        results = event.succeeded + event.failed + event.sent_to_fallback
        unit_summary = ""
        if event.rows_split_or_combined and results != event.total_rows:
            unit_summary = " | rows were split or combined: the counts are results"
        typer.echo(
            f"\n{symbol} {prefix} {event.status.value.upper()}: "
            f"{event.total_rows:,} rows processed | "
            f"✓{event.succeeded:,} succeeded | "
            f"✗{event.failed:,} failed | "
            f"⚠{event.quarantined:,} quarantined{quarantined_part}"
            f"{fallback_summary}{discarded_summary}{routed_summary}{collector_group_summary}{unit_summary} | "
            f"{event.duration_seconds:.2f}s total"
        )
        for cut in event.sources_cut_short:
            typer.echo(f"  {cut.sentence}")

    def _format_progress(event: ProgressEvent) -> None:
        rate = event.rows_processed / event.elapsed_seconds if event.elapsed_seconds > 0 else 0
        # elspeth-5069612f3c — show the routed split inline so the streaming
        # CLI signal mirrors the terminal RunSummary line. ``↪`` denotes
        # gate-routed MOVE rows, ``↯`` denotes on_error DIVERT rows. ``⤷`` is
        # shown only for rows that an output refused and its fallback took.
        fallback = f" ⤷{event.rows_sent_to_fallback:,}" if event.rows_sent_to_fallback else ""
        typer.echo(
            f"  Processing: {event.rows_processed:,} rows | "
            f"{rate:.0f} rows/sec | "
            f"✓{event.rows_succeeded:,} ✗{event.rows_failed} ⚠{event.rows_quarantined} "
            f"↪{event.rows_routed_success:,} ↯{event.rows_routed_failure:,}{fallback}"
        )

    return {
        RunStarted: _format_run_started,
        PhaseStarted: _format_phase_started,
        PhaseCompleted: _format_phase_completed,
        PhaseError: _format_phase_error,
        RunSummary: _format_run_summary,
        ProgressEvent: _format_progress,
    }


def create_json_formatters() -> dict[type, Callable[..., None]]:
    """Create JSON formatters for structured CLI output."""
    # Event handlers can run on workers outside the command's context.
    document = machine_document()

    def _format_run_started_json(event: RunStarted) -> None:
        document.write(
            json.dumps({"event": "run_started", "run_id": event.run_id, "rate_limit_policy": event.to_dict()["rate_limit_policy"]})
        )

    def _format_phase_started_json(event: PhaseStarted) -> None:
        document.write(
            json.dumps(
                {
                    "event": "phase_started",
                    "phase": event.phase.value,
                    "action": event.action.value,
                    "target": event.target,
                }
            )
        )

    def _format_phase_completed_json(event: PhaseCompleted) -> None:
        document.write(
            json.dumps(
                {
                    "event": "phase_completed",
                    "phase": event.phase.value,
                    "duration_seconds": event.duration_seconds,
                }
            )
        )

    def _format_phase_error_json(event: PhaseError) -> None:
        typer.echo(
            json.dumps(
                {
                    "event": "phase_error",
                    "phase": event.phase.value,
                    "error_type": event.error_type,
                    "error": event.error_message,
                    "target": event.target,
                }
            ),
            err=True,
        )

    def _format_run_summary_json(event: RunSummary) -> None:
        known = event.outcome_counts_known
        # Unknown counts serialize as null, never as a confirmed zero.
        document.write(
            json.dumps(
                {
                    "event": "run_completed",
                    "run_id": event.run_id,
                    "status": event.status.value,
                    "total_rows": event.total_rows if event.total_rows_known else None,
                    "outcome_counts_known": known,
                    "succeeded": event.succeeded if known else None,
                    "failed": event.failed if known else None,
                    "quarantined": event.quarantined if known else None,
                    "sent_to_fallback": event.sent_to_fallback if known else None,
                    "discarded_by_source": event.discarded_by_source if known else None,
                    "rows_split_or_combined": event.rows_split_or_combined if known else None,
                    "collector_groups_failed": event.collector_groups_failed if known else None,
                    "routed_success": event.routed_success if known else None,
                    "routed_failure": event.routed_failure if known else None,
                    "routed_destinations": dict(event.routed_destinations) if known else None,
                    "sources_cut_short": [{"source_name": cut.source_name, "reason": cut.reason} for cut in event.sources_cut_short]
                    if known
                    else None,
                    "duration_seconds": event.duration_seconds,
                    "exit_code": event.exit_code,
                }
            )
        )

    def _format_progress_json(event: ProgressEvent) -> None:
        rate = event.rows_processed / event.elapsed_seconds if event.elapsed_seconds > 0 else 0
        # elspeth-5069612f3c — JSON parity with RunSummary terminal output:
        # both rows_routed_success (MOVE) and rows_routed_failure (DIVERT)
        # are emitted on every streaming progress event so a tail-following
        # JSON consumer sees the same taxonomy in-flight as it does at end.
        document.write(
            json.dumps(
                {
                    "event": "progress",
                    "rows_processed": event.rows_processed,
                    "rows_succeeded": event.rows_succeeded,
                    "rows_failed": event.rows_failed,
                    "rows_quarantined": event.rows_quarantined,
                    "rows_sent_to_fallback": event.rows_sent_to_fallback,
                    "rows_routed_success": event.rows_routed_success,
                    "rows_routed_failure": event.rows_routed_failure,
                    "elapsed_seconds": event.elapsed_seconds,
                    "rows_per_second": rate,
                }
            )
        )

    return {
        RunStarted: _format_run_started_json,
        PhaseStarted: _format_phase_started_json,
        PhaseCompleted: _format_phase_completed_json,
        PhaseError: _format_phase_error_json,
        RunSummary: _format_run_summary_json,
        ProgressEvent: _format_progress_json,
    }


def subscribe_formatters(
    event_bus: EventBusProtocol,
    formatters: dict[type, Callable[..., None]],
) -> None:
    """Subscribe all formatters to the event bus.

    Args:
        event_bus: The event bus to subscribe handlers to.
        formatters: Mapping from event type to handler callable.
    """
    for event_type, handler in formatters.items():
        event_bus.subscribe(event_type, handler)
