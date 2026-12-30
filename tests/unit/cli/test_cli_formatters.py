"""Unit tests for CLI event formatters edge branches."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from elspeth.cli_formatters import create_console_formatters, create_json_formatters, subscribe_formatters
from elspeth.contracts.cli import ProgressEvent
from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.events import RateLimitSummary, RunCompletionStatus, RunStarted, RunSummary
from elspeth.contracts.source_end import SourceCutShort
from elspeth.core.config import RateLimitSettings, ServiceRateLimit
from elspeth.core.events import EventBus, NullEventBus
from elspeth.core.rate_limit import RateLimitRegistry


@pytest.mark.parametrize(
    ("settings", "line"),
    [
        (RateLimitSettings(), "Rate limits: 200/min default, no wait cap; 0 services configured"),
        (RateLimitSettings(enabled=False), "Rate limits: disabled"),
        (
            RateLimitSettings(default_requests_per_minute=81, default_limiter_wait_seconds=2.5, services={"api": ServiceRateLimit()}),
            "Rate limits: 81/min default, 2.5s wait cap; 1 service configured",
        ),
    ],
)
def test_run_started_output_modes(settings: RateLimitSettings, line: str, capsys: pytest.CaptureFixture[str]) -> None:
    policy = RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings)).policy()
    event = RunStarted(datetime.now(UTC), "run", "hash", "csv", RateLimitSummary.from_policy(policy))
    console = EventBus()
    subscribe_formatters(console, create_console_formatters())
    console.emit(event)
    assert capsys.readouterr().out.splitlines() == [line]
    structured = EventBus()
    subscribe_formatters(structured, create_json_formatters())
    structured.emit(event)
    output = json.loads(capsys.readouterr().out)
    assert output["event"] == "run_started"
    assert output["run_id"] == "run"
    assert output["rate_limit_policy"]["enabled"] is policy.enabled
    assert output["rate_limit_policy"]["default_limiter_wait_seconds"] == policy.default_limiter_wait_seconds
    assert output["rate_limit_policy"]["service_count"] == len(policy.services)
    assert output["rate_limit_policy"]["truncated"] is False
    NullEventBus().emit(event)
    assert capsys.readouterr() == ("", "")


class TestConsoleFormatters:
    """Human-readable formatter edge behavior."""

    def test_run_summary_includes_routed_destinations_when_present(self) -> None:
        """Routed destination breakdown should render when destination list is present."""
        summary_handler = create_console_formatters(prefix="Run")[RunSummary]
        event = RunSummary(
            run_id="run-1",
            status=RunCompletionStatus.PARTIAL,
            total_rows=10,
            succeeded=7,
            failed=2,
            quarantined=1,
            duration_seconds=1.5,
            exit_code=1,
            routed_success=3,
            routed_failure=0,
            routed_destinations=(("sink_a", 2), ("sink_b", 1)),
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        rendered = mock_echo.call_args.args[0]
        assert "→3 routed (sink_a:2, sink_b:1)" in rendered
        assert "PARTIAL" in rendered

    def test_run_summary_handles_empty_routed_destinations_list(self) -> None:
        """If routed count is non-zero but destinations are empty, formatter stays readable."""
        summary_handler = create_console_formatters(prefix="Run")[RunSummary]
        event = RunSummary(
            run_id="run-2",
            status=RunCompletionStatus.COMPLETED,
            total_rows=10,
            succeeded=10,
            failed=0,
            quarantined=0,
            duration_seconds=2.0,
            exit_code=0,
            routed_success=2,
            routed_failure=0,
            routed_destinations=(),
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        rendered = mock_echo.call_args.args[0]
        assert "→2 routed" in rendered
        assert "()" not in rendered

    def test_run_summary_handles_interrupted_status(self) -> None:
        """INTERRUPTED status must not crash the console formatter.

        Regression: P1-2026-02-14 — RunCompletionStatus.INTERRUPTED was added
        to the orchestrator but not to the formatter's status symbol map,
        causing a KeyError on graceful shutdown.
        """
        summary_handler = create_console_formatters(prefix="Run")[RunSummary]
        event = RunSummary(
            run_id="run-interrupted",
            status=RunCompletionStatus.INTERRUPTED,
            total_rows=50,
            succeeded=30,
            failed=0,
            quarantined=0,
            duration_seconds=5.0,
            exit_code=3,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        rendered = mock_echo.call_args.args[0]
        assert "INTERRUPTED" in rendered
        assert "\u23f8" in rendered  # Pause symbol

    def test_structural_collector_failure_is_separate_from_failed_rows(self) -> None:
        summary_handler = create_console_formatters(prefix="Run")[RunSummary]
        event = RunSummary(
            run_id="run-group-failure",
            status=RunCompletionStatus.PARTIAL,
            total_rows=0,
            succeeded=0,
            failed=0,
            quarantined=0,
            duration_seconds=0.5,
            exit_code=1,
            collector_groups_failed=1,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        rendered = mock_echo.call_args.args[0]
        assert "✗0 failed" in rendered
        assert "1 collector group failed" in rendered

    def test_run_summary_all_statuses_have_symbols(self) -> None:
        """Every RunCompletionStatus value must be handled by the formatter.

        Prevents future additions to RunCompletionStatus from crashing the formatter.
        """
        summary_handler = create_console_formatters(prefix="Test")[RunSummary]
        for status in RunCompletionStatus:
            event = RunSummary(
                run_id=f"run-{status.value}",
                status=status,
                total_rows=1,
                succeeded=1 if status == RunCompletionStatus.COMPLETED else 0,
                failed=1 if status == RunCompletionStatus.FAILED else 0,
                quarantined=0,
                duration_seconds=1.0,
                exit_code=0,
            )
            with patch("elspeth.cli_formatters.typer.echo"):
                summary_handler(event)  # Should not raise

    @pytest.mark.parametrize(("succeeded", "note"), [(3, " | rows were split or combined: the counts are results"), (12, "")])
    def test_the_line_says_when_the_counts_are_results_and_not_rows(self, succeeded: int, note: str) -> None:
        """A batch of rows can give one result; the outcome counts then differ from the rows processed."""
        event = RunSummary(
            run_id="run-batch",
            status=RunCompletionStatus.COMPLETED,
            total_rows=12,
            succeeded=succeeded,
            failed=0,
            quarantined=0,
            duration_seconds=1.0,
            exit_code=0,
            rows_split_or_combined=True,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            create_console_formatters(prefix="Run")[RunSummary](event)

        assert mock_echo.call_args.args[0] == (
            f"\n✓ Run COMPLETED: 12 rows processed | ✓{succeeded} succeeded | ✗0 failed | ⚠0 quarantined{note} | 1.00s total"
        )

    @pytest.mark.parametrize(
        ("discarded", "line"),
        [
            (2, "⚠ Run EMPTY: 0 rows processed, no row was taken | 2 discarded by the source | 1.00s total"),
            (0, "✓ Run EMPTY: 0 rows processed, the source gave none | 1.00s total"),
        ],
    )
    def test_the_line_of_a_run_that_took_no_row_says_so_and_why(self, discarded: int, line: str) -> None:
        """The audit record calls such a run empty; "completed, 0 succeeded, 0 failed" hides that nothing was read."""
        event = RunSummary(
            run_id="run-empty",
            status=RunCompletionStatus.COMPLETED,
            total_rows=0,
            succeeded=0,
            failed=0,
            quarantined=0,
            duration_seconds=1.0,
            exit_code=0,
            discarded_by_source=discarded,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            create_console_formatters(prefix="Run")[RunSummary](event)

        assert mock_echo.call_args.args[0] == "\n" + line

    def test_a_source_that_was_not_read_to_its_end_has_its_own_line_after_the_counts(self) -> None:
        cut = SourceCutShort(source_name="orders", reason="a quote is open")
        event = RunSummary(
            run_id="run-cut",
            status=RunCompletionStatus.PARTIAL,
            total_rows=3,
            succeeded=3,
            failed=0,
            quarantined=0,
            duration_seconds=1.0,
            exit_code=1,
            sources_cut_short=(cut,),
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            create_console_formatters(prefix="Run")[RunSummary](event)

        counts, line = (call.args[0] for call in mock_echo.call_args_list)
        assert "Run PARTIAL: 3 rows processed" in counts
        assert line == f"  {cut.sentence}"

    def test_unknown_outcome_counts_render_as_unknown_not_zero(self) -> None:
        summary_handler = create_console_formatters(prefix="Run")[RunSummary]
        event = RunSummary(
            run_id="run-unknown",
            status=RunCompletionStatus.FAILED,
            total_rows=3,
            succeeded=0,
            failed=0,
            quarantined=0,
            duration_seconds=0.1,
            exit_code=2,
            outcome_counts_known=False,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        assert mock_echo.call_args.args[0] == (
            "\n✗ Run FAILED: 3 rows processed | outcome counts unknown (audit summary unavailable) | 0.10s total"
        )

    def test_unknown_total_rows_render_as_unknown_not_zero(self) -> None:
        summary_handler = create_console_formatters(prefix="Run")[RunSummary]
        event = RunSummary(
            run_id="run-unknown-rows",
            status=RunCompletionStatus.FAILED,
            total_rows=0,
            succeeded=0,
            failed=0,
            quarantined=0,
            duration_seconds=0.1,
            exit_code=2,
            outcome_counts_known=False,
            total_rows_known=False,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        assert mock_echo.call_args.args[0] == (
            "\n✗ Run FAILED: rows processed unknown | outcome counts unknown (audit summary unavailable) | 0.10s total"
        )

    def test_progress_elapsed_zero_formats_rate_as_zero(self) -> None:
        """Progress formatter must avoid divide-by-zero when elapsed_seconds == 0."""
        progress_handler = create_console_formatters()[ProgressEvent]
        event = ProgressEvent(
            rows_processed=25,
            rows_succeeded=20,
            rows_failed=3,
            rows_quarantined=2,
            rows_sent_to_fallback=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            elapsed_seconds=0.0,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            progress_handler(event)

        rendered = mock_echo.call_args.args[0]
        assert "0 rows/sec" in rendered


class TestJsonFormatters:
    """Structured formatter edge behavior."""

    def test_progress_json_elapsed_zero_emits_zero_rows_per_second(self) -> None:
        """JSON progress formatter must emit stable numeric rate on elapsed=0.

        elspeth-5069612f3c — also asserts the streaming progress JSON
        carries the routed split (MOVE / DIVERT) so a tail-following JSON
        consumer sees the same taxonomy in-flight as it does on terminal
        ``run_completed`` summaries. Pre-fix the streaming progress shape
        omitted both fields entirely.
        """
        progress_handler = create_json_formatters()[ProgressEvent]
        event = ProgressEvent(
            rows_processed=50,
            rows_succeeded=40,
            rows_failed=3,
            rows_quarantined=2,
            rows_sent_to_fallback=0,
            rows_routed_success=4,
            rows_routed_failure=1,
            elapsed_seconds=0.0,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            progress_handler(event)

        payload = json.loads(mock_echo.call_args.args[0])
        assert payload["event"] == "progress"
        assert payload["rows_per_second"] == 0
        assert payload["elapsed_seconds"] == 0.0
        assert payload["rows_routed_success"] == 4
        assert payload["rows_routed_failure"] == 1

    def test_run_summary_json_shape_is_stable_with_routed_edge_values(self) -> None:
        """JSON summary output should remain deterministic with routed edge inputs."""
        summary_handler = create_json_formatters()[RunSummary]
        event = RunSummary(
            run_id="run-3",
            status=RunCompletionStatus.FAILED,
            total_rows=1,
            succeeded=0,
            failed=1,
            quarantined=0,
            duration_seconds=0.0,
            exit_code=2,
            routed_success=1,
            routed_failure=0,
            routed_destinations=(("error_sink", 1),),
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        payload = json.loads(mock_echo.call_args.args[0])
        assert payload == {
            "event": "run_completed",
            "run_id": "run-3",
            "status": "failed",
            "total_rows": 1,
            "outcome_counts_known": True,
            "succeeded": 0,
            "failed": 1,
            "quarantined": 0,
            "sent_to_fallback": 0,
            "discarded_by_source": 0,
            "sources_cut_short": [],
            "rows_split_or_combined": False,
            "collector_groups_failed": 0,
            "routed_success": 1,
            "routed_failure": 0,
            "routed_destinations": {"error_sink": 1},
            "duration_seconds": 0.0,
            "exit_code": 2,
        }

    def test_structural_collector_failure_json_is_separate_from_failed_rows(self) -> None:
        summary_handler = create_json_formatters()[RunSummary]
        event = RunSummary(
            run_id="run-group-failure",
            status=RunCompletionStatus.PARTIAL,
            total_rows=0,
            succeeded=0,
            failed=0,
            quarantined=0,
            duration_seconds=0.5,
            exit_code=1,
            collector_groups_failed=1,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        payload = json.loads(mock_echo.call_args.args[0])
        assert payload["failed"] == 0
        assert payload["collector_groups_failed"] == 1

    def test_unknown_outcome_counts_json_are_null_not_zero(self) -> None:
        summary_handler = create_json_formatters()[RunSummary]
        event = RunSummary(
            run_id="run-unknown",
            status=RunCompletionStatus.FAILED,
            total_rows=3,
            succeeded=0,
            failed=0,
            quarantined=0,
            duration_seconds=0.1,
            exit_code=2,
            outcome_counts_known=False,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        payload = json.loads(mock_echo.call_args.args[0])
        assert payload == {
            "event": "run_completed",
            "run_id": "run-unknown",
            "status": "failed",
            "total_rows": 3,
            "outcome_counts_known": False,
            "succeeded": None,
            "failed": None,
            "quarantined": None,
            "sent_to_fallback": None,
            "discarded_by_source": None,
            "sources_cut_short": None,
            "rows_split_or_combined": None,
            "collector_groups_failed": None,
            "routed_success": None,
            "routed_failure": None,
            "routed_destinations": None,
            "duration_seconds": 0.1,
            "exit_code": 2,
        }

    def test_unknown_total_rows_json_is_null_not_zero(self) -> None:
        summary_handler = create_json_formatters()[RunSummary]
        event = RunSummary(
            run_id="run-unknown-rows",
            status=RunCompletionStatus.FAILED,
            total_rows=0,
            succeeded=0,
            failed=0,
            quarantined=0,
            duration_seconds=0.1,
            exit_code=2,
            outcome_counts_known=False,
            total_rows_known=False,
        )

        with patch("elspeth.cli_formatters.typer.echo") as mock_echo:
            summary_handler(event)

        payload = json.loads(mock_echo.call_args.args[0])
        assert payload["total_rows"] is None
        assert payload["outcome_counts_known"] is False
        assert payload["succeeded"] is None
