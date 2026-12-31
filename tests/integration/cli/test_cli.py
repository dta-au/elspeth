# tests/integration/cli/test_cli.py
"""Integration tests for CLI end-to-end workflow."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import insert
from typer.testing import CliRunner

from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.core.config import RateLimitSettings
from elspeth.core.rate_limit import RateLimitRegistry
from tests.fixtures.audit_hashing import fake_sha256

# Note: In Click 8.0+, mix_stderr is no longer a CliRunner parameter.
# Stderr output is combined with stdout by default when using CliRunner.invoke()
runner = CliRunner()

# ---------------------------------------------------------------------------
# Module-level constants (used by TestJoinCommand helpers)
# ---------------------------------------------------------------------------
_JOIN_NOW = datetime(2026, 6, 13, 12, 0, 0, tzinfo=UTC)
_JOIN_WINDOW = 80.0


class _CallRecorder:
    def __init__(self, return_value: Any = None, side_effect: BaseException | None = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **kwargs: object) -> Any:
        self.calls.append((args, kwargs))
        if self.side_effect is not None:
            raise self.side_effect
        return self.return_value

    def assert_called_once(self) -> None:
        assert len(self.calls) == 1


class TestCLIIntegration:
    """End-to-end CLI integration tests."""

    @pytest.fixture
    def sample_csv(self, tmp_path: Path) -> Path:
        """Create sample CSV data."""
        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,95\n2,bob,87\n3,carol,92\n")
        return csv_file

    @pytest.fixture
    def pipeline_config(self, tmp_path: Path, sample_csv: Path) -> Path:
        """Create pipeline configuration.

        Note: Uses "default" as primary sink - the Orchestrator routes
        all completed rows to the "default" sink via output_sink.
        """
        config = {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "default",
                    "options": {
                        "path": str(sample_csv),
                        "on_validation_failure": "discard",
                        "schema": {"mode": "observed"},
                    },
                }
            },
            "sinks": {
                # "default" is required - Orchestrator routes completed rows here
                "default": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "output.json"),
                        "schema": {"mode": "observed"},
                    },
                },
            },
            # Use temp-path DB and payload store to avoid polluting CWD during tests
            "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}"},
            "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
        }
        config_file = tmp_path / "settings.yaml"
        config_file.write_text(yaml.dump(config))
        return config_file

    def test_full_workflow_csv_to_json(self, pipeline_config: Path, tmp_path: Path) -> None:
        """Complete workflow: validate, run with --execute, check output."""
        from elspeth.cli import app

        # Step 1: Validate configuration
        result = runner.invoke(app, ["validate", "-s", str(pipeline_config)])
        assert result.exit_code == 0
        assert "valid" in result.stdout.lower()

        # Step 2: Run pipeline with --execute flag (required for safety)
        result = runner.invoke(app, ["run", "-s", str(pipeline_config), "--execute"])
        assert result.exit_code == 0
        assert "completed" in result.stdout.lower()
        assert result.stdout.splitlines().count("Rate limits: 200/min default, no wait cap; 0 services configured") == 1

        # Step 3: Check output exists and is valid
        output_file = tmp_path / "output.json"
        assert output_file.exists()

        data = json.loads(output_file.read_text())
        assert len(data) == 3
        assert data[0]["name"] == "alice"

    @pytest.mark.parametrize(
        ("mode", "options"),
        [
            ("json", {"format": "pretty"}),
            ("json", {"format": "json", "output": "stdout"}),
            ("console", {"format": "pretty"}),
        ],
    )
    def test_verbose_run_keeps_console_telemetry_out_of_machine_events(
        self, pipeline_config: Path, mode: str, options: dict[str, str]
    ) -> None:
        from elspeth.cli import app

        config = yaml.safe_load(pipeline_config.read_text())
        config["telemetry"] = {"enabled": True, "exporters": [{"name": "console", "options": options}]}
        pipeline_config.write_text(yaml.safe_dump(config))
        result = runner.invoke(app, ["run", "-s", str(pipeline_config), "--execute", "--verbose", "--format", mode])
        assert result.exit_code == 0, result.output
        diagnostics = result.stdout if mode == "console" else result.stderr
        assert "Starting pipeline execution..." in diagnostics
        assert "RunStarted" in diagnostics
        if mode == "json":
            events = [json.loads(line) for line in result.stdout.splitlines()]
            assert all("event" in event and "event_type" not in event for event in events)
            (started,) = [event for event in events if event["event"] == "run_started"]
            (completed,) = [event for event in events if event["event"] == "run_completed"]
            assert started["run_id"] == completed["run_id"] == events[-1]["run_id"]
            assert events.index(started) < events.index(completed) < len(events) - 1
            assert completed["exit_code"] == 0
            assert events[-1]["event"] == "execution_result"
            assert events[-1]["status"] == "completed"

    def test_json_run_start_matches_recorded_rate_limits(self, pipeline_config: Path, tmp_path: Path) -> None:
        from elspeth.cli import app
        from elspeth.core.landscape import LandscapeDB
        from elspeth.core.landscape.factory import RecorderFactory

        config = yaml.safe_load(pipeline_config.read_text())
        config["rate_limit"] = {"default_requests_per_minute": 129, "services": {"api": {"limiter_wait_seconds": 5}}}
        pipeline_config.write_text(yaml.safe_dump(config))
        result = runner.invoke(app, ["run", "-s", str(pipeline_config), "--execute", "--format", "json"])
        assert result.exit_code == 0, result.output
        assert "Rate limits:" not in result.stdout
        events = [json.loads(line) for line in result.stdout.splitlines()]
        (started,) = [event for event in events if event["event"] == "run_started"]
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db:
            run = RecorderFactory.read_only(db).run_lifecycle.get_run(started["run_id"])
        assert run is not None
        stored = json.loads(run.rate_limit_policy_json)
        assert started["rate_limit_policy"]["default_requests_per_minute"] == stored["default_requests_per_minute"] == 129
        assert started["rate_limit_policy"]["services"] == [{"name": "api", "requests_per_minute": 129, "limiter_wait_seconds": 5}]
        assert stored["services"][0]["requests_per_minute_source"] == "default"
        assert stored["services"][0]["limiter_wait_seconds"] == 5

    def test_explain_uses_configured_payload_store(self, pipeline_config: Path, tmp_path: Path) -> None:
        """explain --settings resolves source payloads from the configured store."""
        from elspeth.cli import app
        from elspeth.core.landscape import LandscapeDB
        from elspeth.core.landscape.factory import RecorderFactory

        run_result = runner.invoke(app, ["run", "-s", str(pipeline_config), "--execute"])
        assert run_result.exit_code == 0, run_result.output

        db_path = tmp_path / "landscape.db"
        db = LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=False)
        try:
            repositories = RecorderFactory.read_only(db)
            run_id = repositories.run_lifecycle.list_runs()[0].run_id
            rows = repositories.query.get_rows(run_id)
        finally:
            db.close()
        assert rows

        explain_result = runner.invoke(
            app,
            [
                "explain",
                "--run",
                "latest",
                "--row",
                rows[0].row_id,
                "--no-tui",
                "--database",
                str(db_path),
                "--settings",
                str(pipeline_config),
            ],
        )

        assert explain_result.exit_code == 0, explain_result.output
        assert "Payload Available: True" in explain_result.output
        assert "alice" in explain_result.output

    @pytest.mark.parametrize("mode", ["--json", "--no-tui"])
    @pytest.mark.parametrize("missing", [False, True])
    def test_explain_unchecked_payload(self, pipeline_config: Path, tmp_path: Path, mode: str, missing: bool) -> None:
        from elspeth.cli import app
        from elspeth.core.landscape import LandscapeDB
        from elspeth.core.landscape.factory import RecorderFactory

        run = runner.invoke(app, ["run", "-s", str(pipeline_config), "--execute"])
        assert run.exit_code == 0, run.output
        path = tmp_path / "landscape.db"
        with LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False) as db:
            repo = RecorderFactory.read_only(db)
            row = repo.query.get_rows(repo.run_lifecycle.list_runs()[0].run_id)[0]
        args = ["explain", "--database", str(path), "--run", "latest", "--row", row.row_id, mode]
        if missing:
            args.extend(["--settings", str(tmp_path / "missing.yaml")])
        result = runner.invoke(app, args)
        if missing:
            assert result.exit_code == 1, result.output
            assert "missing.yaml" in (json.loads(result.stdout)["error"] if mode == "--json" else result.stderr)
        else:
            assert result.exit_code == 0, result.output
            assert "not checked" in result.stdout and "--settings" in result.stdout, result.stdout
            if mode == "--json":
                assert json.loads(result.stdout)["source_row"]["payload_available"] is None
            else:
                assert "Payload Available: False" not in result.stdout

    @pytest.mark.parametrize("surface", ["explain", "diagnostics"])
    def test_input_position_after_discard(self, pipeline_config: Path, tmp_path: Path, surface: str) -> None:
        from elspeth.cli import app
        from elspeth.core.landscape import LandscapeDB
        from elspeth.core.landscape.factory import RecorderFactory
        from elspeth.web.execution.diagnostics import load_run_diagnostics_from_db

        config = yaml.safe_load(pipeline_config.read_text())
        other = tmp_path / "other.jsonl"
        other.write_text('invalid\n{"name":"dana"}\n')
        config["sources"]["second"] = {
            "plugin": "json",
            "on_success": "other_output",
            "options": {"path": str(other), "on_validation_failure": "discard", "schema": {"mode": "observed"}},
        }
        config["sinks"]["other_output"] = {
            "plugin": "json",
            "on_write_failure": "discard",
            "options": {"path": str(tmp_path / "other.json"), "schema": {"mode": "observed"}},
        }
        pipeline_config.write_text(yaml.safe_dump(config))
        run = runner.invoke(app, ["run", "-s", str(pipeline_config), "--execute"])
        assert run.exit_code == 0, run.output
        path = tmp_path / "landscape.db"
        with LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False) as db:
            repo = RecorderFactory.read_only(db)
            run_id = repo.run_lifecycle.list_runs()[0].run_id
            rows = sorted(repo.query.get_rows(run_id), key=lambda row: row.ingest_sequence)
            assert [row.source_row_index for row in rows] == [0, 1, 2, 1]
            target = rows[-1]
            assert target.row_index == 0 and target.source_node_id != rows[0].source_node_id
            if surface == "diagnostics":
                preview = load_run_diagnostics_from_db(db, run_id=run_id, landscape_run_id=run_id, run_status="completed")
                assert [(t.row_id, t.row_index) for t in preview.tokens] == [(r.row_id, r.source_row_index) for r in rows]
                assert preview.tokens[-1].source_node_id == target.source_node_id
                return
        result = runner.invoke(app, ["explain", "--database", str(path), "--run", run_id, "--row", target.row_id, "--no-tui"])
        assert result.exit_code == 0, result.output
        assert "Source row index: 1" in result.stdout and target.source_node_id in result.stdout, result.stdout

    def test_plugins_list_shows_all_types(self) -> None:
        """plugins list shows sources and sinks."""
        from elspeth.cli import app

        result = runner.invoke(app, ["plugins", "list"])
        assert result.exit_code == 0

        # Sources
        assert "csv" in result.stdout
        assert "json" in result.stdout

        # Sinks
        assert "database" in result.stdout

    def test_dry_run_does_not_create_output(self, pipeline_config: Path, tmp_path: Path) -> None:
        """dry-run does not create output files."""
        from elspeth.cli import app

        output_file = tmp_path / "output.json"
        assert not output_file.exists()

        result = runner.invoke(app, ["run", "-s", str(pipeline_config), "--dry-run"])
        assert result.exit_code == 0

        # Output should NOT be created
        assert not output_file.exists()

    def test_run_without_flags_exits_with_warning(self, pipeline_config: Path) -> None:
        """run without --execute shows warning and exits non-zero."""
        from elspeth.cli import app

        result = runner.invoke(app, ["run", "-s", str(pipeline_config)])

        # Should exit with code 1 (safety feature)
        assert result.exit_code == 1
        # Should tell user to add --execute flag (in stderr, captured in output)
        assert "--execute" in result.output

    @pytest.mark.parametrize("flags", [[], ["--dry-run"], ["--dry-run", "--execute"]])
    def test_json_run_that_executes_nothing_says_why_on_stderr(self, pipeline_config: Path, tmp_path: Path, flags: list[str]) -> None:
        from elspeth.cli import app

        result = runner.invoke(app, ["run", "-s", str(pipeline_config), "--format", "json", *flags])

        assert result.exit_code == 1
        assert result.stdout == ""
        assert result.stderr == "Pipeline configuration valid. Nothing was run: --format json needs --execute and no --dry-run.\n"
        assert not (tmp_path / "output.json").exists()


class TestSourceQuarantineRouting:
    """Integration tests for source quarantine routing to sinks.

    Verifies that invalid source rows with on_validation_failure configured
    to a sink name are actually routed to that sink (not silently dropped).
    """

    @pytest.fixture
    def csv_with_invalid_rows(self, tmp_path: Path) -> Path:
        """Create CSV with mixed valid and invalid rows.

        Uses strict schema requiring id:int, name:str, score:int.
        Row 2 has score='bad' which fails int validation.
        """
        csv_file = tmp_path / "data.csv"
        csv_file.write_text(
            "id,name,score\n"
            "1,alice,95\n"
            "2,bob,bad\n"  # Invalid: score is not an int
            "3,carol,92\n"
        )
        return csv_file

    @pytest.fixture
    def quarantine_pipeline_config(self, tmp_path: Path, csv_with_invalid_rows: Path) -> Path:
        """Create pipeline with quarantine sink for invalid rows."""
        config = {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "default",
                    "options": {
                        "path": str(csv_with_invalid_rows),
                        "on_validation_failure": "quarantine",  # Route to quarantine sink
                        "schema": {
                            "mode": "fixed",
                            "fields": ["id: int", "name: str", "score: int"],
                        },
                    },
                }
            },
            "sinks": {
                "default": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "output.json"),
                        "schema": {"mode": "observed"},
                    },
                },
                "quarantine": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "quarantine.json"),
                        "schema": {"mode": "observed"},
                    },
                },
            },
            "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}"},
            "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
        }
        config_file = tmp_path / "settings.yaml"
        config_file.write_text(yaml.dump(config))
        return config_file

    def test_invalid_rows_routed_failure_to_quarantine_sink(self, quarantine_pipeline_config: Path, tmp_path: Path) -> None:
        """Invalid source rows are written to the quarantine sink.

        Post elspeth-5069612f3c (rows_routed counter split): invalid source rows
        traverse the on_validation_failure DIVERT path, which increments
        rows_routed_failure (NOT rows_routed_success).  The test name reflects
        the new failure-side semantics.

        This is the key acceptance test for the source quarantine routing feature.
        Before this fix, route_to_sink() was a stub and invalid rows were dropped.

        F17 (elspeth-83ad093154): a run with quarantined rows terminates
        COMPLETED_WITH_FAILURES, which maps to exit 1 (PARTIAL) — automation
        boundaries must see that not every row succeeded, even when quarantine
        is the designed-for outcome. Wrappers that accept quarantine can accept
        exit 1 explicitly; exit 2 remains reserved for total failure.
        """
        from elspeth.cli import app

        # Run the pipeline
        result = runner.invoke(app, ["run", "-s", str(quarantine_pipeline_config), "--execute"])
        assert result.exit_code == 1, f"PARTIAL run must exit 1, got {result.exit_code}: {result.output}"
        assert "PARTIAL" in result.output

        # Check valid rows went to default output
        output_file = tmp_path / "output.json"
        assert output_file.exists()
        data = json.loads(output_file.read_text())
        assert len(data) == 2  # alice and carol (valid rows)
        assert {d["name"] for d in data} == {"alice", "carol"}

        # Check invalid row went to quarantine sink
        quarantine_file = tmp_path / "quarantine.json"
        assert quarantine_file.exists(), "Quarantine sink should receive invalid rows"
        quarantine_data = json.loads(quarantine_file.read_text())
        assert len(quarantine_data) == 1  # bob (invalid row)
        assert quarantine_data[0]["name"] == "bob"
        assert quarantine_data[0]["score"] == "bad"  # Original value preserved

    def test_discard_does_not_write_to_sink(self, tmp_path: Path, csv_with_invalid_rows: Path) -> None:
        """When on_validation_failure='discard', invalid rows are not written."""
        config = {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "default",
                    "options": {
                        "path": str(csv_with_invalid_rows),
                        "on_validation_failure": "discard",  # Intentionally drop
                        "schema": {
                            "mode": "fixed",
                            "fields": ["id: int", "name: str", "score: int"],
                        },
                    },
                }
            },
            "sinks": {
                "default": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "output.json"),
                        "schema": {"mode": "observed"},
                    },
                },
            },
            "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}"},
            "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
        }
        config_file = tmp_path / "settings.yaml"
        config_file.write_text(yaml.dump(config))

        from elspeth.cli import app

        result = runner.invoke(app, ["run", "-s", str(config_file), "--execute"])
        assert result.exit_code == 0

        # Only valid rows in output
        output_file = tmp_path / "output.json"
        data = json.loads(output_file.read_text())
        assert len(data) == 2  # alice and carol only


class TestRunExitCodes:
    """F17 (elspeth-83ad093154): `run --execute` exit code reflects the terminal status.

    The contract is the engine-owned ``cli_completion_for`` taxonomy:

    * COMPLETED and EMPTY -> exit 0 (empty input is a clean exit; the Web
      layer carries the structural distinction),
    * COMPLETED_WITH_FAILURES (PARTIAL — any uncaught row failure OR any
      quarantined row, including all-rows-quarantined) -> exit 1,
    * FAILED (no row reached success or quarantine) -> exit 2,
    * INTERRUPTED -> exit 3 (via the GracefulShutdownError path),
    * exit 4 stays reserved for framework bugs / audit integrity.

    Before this fix the run command returned normally regardless of terminal
    status, so "Run PARTIAL/FAILED" banners still exited 0 and CI/cron/ECS
    wrappers banked total failure as success.
    """

    def _write_config(self, tmp_path: Path, config: dict[str, Any]) -> Path:
        config_file = tmp_path / "settings.yaml"
        config_file.write_text(yaml.dump(config))
        return config_file

    def _base_config(self, tmp_path: Path, csv_path: Path) -> dict[str, Any]:
        return {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "default",
                    "options": {
                        "path": str(csv_path),
                        "on_validation_failure": "discard",
                        "schema": {"mode": "observed"},
                    },
                }
            },
            "sinks": {
                "default": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "output.json"),
                        "schema": {"mode": "observed"},
                    },
                },
            },
            "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}"},
            "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
        }

    def _failing_coerce_transform(self, *, on_error: str = "discard") -> dict[str, object]:
        """Transform that fails any row whose ``score`` is not int-coercible.

        ``on_error: discard`` records the failure as a quarantine (clean
        determination -> PARTIAL); ``on_error: <sink>`` records ON_ERROR_ROUTED
        (uncaught failure -> FAILED when no row succeeds).
        """
        return {
            "name": "coerce_score",
            "plugin": "type_coerce",
            "input": "coerce_input",
            "on_success": "default",
            "on_error": on_error,
            "options": {
                "schema": {"mode": "observed"},
                "conversions": [{"field": "score", "to": "int"}],
            },
        }

    def _errors_sink(self, tmp_path: Path) -> dict[str, object]:
        return {
            "plugin": "json",
            "on_write_failure": "discard",
            "options": {
                "path": str(tmp_path / "errors.json"),
                "schema": {"mode": "observed"},
            },
        }

    def test_all_rows_failed_exits_2(self, tmp_path: Path) -> None:
        """Total failure: every row fails uncaught -> FAILED -> exit 2.

        ``on_error`` routes to an error sink (not ``discard``): ON_ERROR_ROUTED
        counts as an uncaught failure, and with zero successes and zero
        quarantines the terminal status is FAILED.
        """
        from elspeth.cli import app

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,bad\n2,bob,worse\n")
        config = self._base_config(tmp_path, csv_file)
        config["sources"]["primary"]["on_success"] = "coerce_input"
        config["transforms"] = [self._failing_coerce_transform(on_error="errors")]
        config["sinks"]["errors"] = self._errors_sink(tmp_path)
        config_file = self._write_config(tmp_path, config)

        result = runner.invoke(app, ["run", "-s", str(config_file), "--execute"])
        assert result.exit_code == 2, f"All-rows-failed run must exit 2, got {result.exit_code}: {result.output}"
        assert "FAILED" in result.output

    def test_partial_success_exits_1(self, tmp_path: Path) -> None:
        """Mixed outcome: some rows succeed, some fail uncaught -> PARTIAL -> exit 1."""
        from elspeth.cli import app

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,95\n2,bob,bad\n3,carol,92\n")
        config = self._base_config(tmp_path, csv_file)
        config["sources"]["primary"]["on_success"] = "coerce_input"
        config["transforms"] = [self._failing_coerce_transform(on_error="errors")]
        config["sinks"]["errors"] = self._errors_sink(tmp_path)
        config_file = self._write_config(tmp_path, config)

        result = runner.invoke(app, ["run", "-s", str(config_file), "--execute"])
        assert result.exit_code == 1, f"PARTIAL run must exit 1, got {result.exit_code}: {result.output}"
        assert "PARTIAL" in result.output

    @pytest.mark.parametrize("mode", ["console", "json"])
    def test_partial_run_names_transform_failures(self, tmp_path: Path, mode: str) -> None:
        from elspeth.cli import app

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,95\n2,bob,bad\n")
        config = self._base_config(tmp_path, csv_file)
        config["sources"]["primary"]["on_success"] = "coerce_input"
        config["transforms"] = [self._failing_coerce_transform()]
        config_file = self._write_config(tmp_path, config)

        result = runner.invoke(app, ["run", "-s", str(config_file), "--execute", "--format", mode])
        assert result.exit_code == 1, result.output
        if mode == "console":
            assert "Rows not completed" in result.stdout
            assert "Source row index 1" in result.stdout
            assert "A value had the wrong type" in result.stdout
        else:
            completion = json.loads(result.stdout.splitlines()[-1])
            assert completion["event"] == "execution_result"
            assert completion["rows_not_completed_total"] == 1
            [row] = completion["rows_not_completed"]
            assert row["source_row_index"] == 1
            assert row["reason"] == "type_mismatch"

    @pytest.mark.parametrize("mode", ["console", "json"])
    def test_run_reports_unreadable_failure_details(
        self, tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from elspeth import cli
        from elspeth.contracts.enums import RunStatus
        from elspeth.contracts.transform_failures import CompletionSummary
        from elspeth.core.landscape import LandscapeDB
        from elspeth.core.landscape.schema import runs_table, transform_errors_table

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,95\n2,bob,bad\n3,carol,worse\n")
        config = self._base_config(tmp_path, csv_file)
        config["sources"]["primary"]["on_success"] = "coerce_input"
        config["transforms"] = [self._failing_coerce_transform()]
        config_file = self._write_config(tmp_path, config)
        read_completion = cli._completion_failures

        def corrupt_last_record(db: LandscapeDB, run_id: str, status: RunStatus) -> CompletionSummary:
            with db.write_connection() as conn:
                last = conn.execute(transform_errors_table.select().order_by(transform_errors_table.c.created_at)).all()[-1]
                conn.execute(
                    transform_errors_table.update()
                    .where(transform_errors_table.c.error_id == last.error_id)
                    .values(error_details_json='{"reason":"private-reason","error":"private-value"}')
                )
            return read_completion(db, run_id, status)

        monkeypatch.setattr(cli, "_completion_failures", corrupt_last_record)
        result = runner.invoke(cli.app, ["run", "-s", str(config_file), "--execute", "--format", mode])
        assert result.exit_code == 4, result.output
        with LandscapeDB.from_url(config["landscape"]["url"], create_tables=False) as db, db.read_only_connection() as conn:
            run = conn.execute(runs_table.select()).one()
            assert run.status == "completed_with_failures"
        message = "Invalid transform failure details in the audit record."
        assert any(r.levelno == logging.ERROR and run.run_id in r.getMessage() and message in r.getMessage() for r in caplog.records)
        for forbidden in ("private-reason", "private-value", "Traceback", "Source row index"):
            assert forbidden not in result.output and forbidden not in caplog.text
        if mode == "console":
            assert result.stdout.index("PARTIAL") < result.stdout.index(f"Rows not completed: cannot be listed — {message}")
        else:
            completion = json.loads(result.stdout.splitlines()[-1])
            assert completion["event"] == "execution_result" and completion["run_id"] == run.run_id
            assert completion["status"] == run.status and completion["rows_processed"] == 3
            assert completion["exit_code"] == 4
            assert completion["rows_not_completed_total"] == 2 and completion["rows_not_completed"] == []
            assert completion["rows_not_completed_error"] == {"error_type": "AuditIntegrityError", "message": message}

    def test_all_rows_quarantined_exits_1(self, tmp_path: Path) -> None:
        """The literal F17 case: 0 succeeded, all rows quarantined -> exit 1.

        Evidence: docs-archive/2026-07-30-aws-greenfield-cold-install-friction.md
        F17 — "Run PARTIAL: 1 rows processed | 0 succeeded | 1 failed |
        1 quarantined" exited 0 and the ECS one-shot banked it as success.
        """
        from elspeth.cli import app

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,bad\n")
        config = self._base_config(tmp_path, csv_file)
        config["sources"]["primary"]["options"]["on_validation_failure"] = "quarantine"
        config["sources"]["primary"]["options"]["schema"] = {
            "mode": "fixed",
            "fields": ["id: int", "name: str", "score: int"],
        }
        config["sinks"]["quarantine"] = {
            "plugin": "json",
            "on_write_failure": "discard",
            "options": {
                "path": str(tmp_path / "quarantine.json"),
                "schema": {"mode": "observed"},
            },
        }
        config_file = self._write_config(tmp_path, config)

        result = runner.invoke(app, ["run", "-s", str(config_file), "--execute"])
        assert result.exit_code == 1, f"All-quarantined run must exit 1, got {result.exit_code}: {result.output}"
        assert "PARTIAL" in result.output
        assert "0 succeeded" in result.output

    def test_empty_source_exits_0(self, tmp_path: Path) -> None:
        """Zero rows from the source is a clean exit (EMPTY -> 0), distinct
        from all-rows-failed (FAILED -> 2)."""
        from elspeth.cli import app

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n")  # headers only
        config_file = self._write_config(tmp_path, self._base_config(tmp_path, csv_file))

        result = runner.invoke(app, ["run", "-s", str(config_file), "--execute"])
        assert result.exit_code == 0, f"Empty-source run must exit 0, got {result.exit_code}: {result.output}"

    def test_all_rows_succeeded_exits_0(self, tmp_path: Path) -> None:
        """Pure success keeps exit 0."""
        from elspeth.cli import app

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,95\n2,bob,87\n")
        config_file = self._write_config(tmp_path, self._base_config(tmp_path, csv_file))

        result = runner.invoke(app, ["run", "-s", str(config_file), "--execute"])
        assert result.exit_code == 0, f"Fully-successful run must exit 0, got {result.exit_code}: {result.output}"
        assert "COMPLETED" in result.output

    def test_json_format_reports_exit_code_and_exits_nonzero(self, tmp_path: Path) -> None:
        """--format json: the execution_result event carries the exit code the
        process then exits with (machine consumers get both signals)."""
        from elspeth.cli import app

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,bad\n2,bob,worse\n")
        config = self._base_config(tmp_path, csv_file)
        config["sources"]["primary"]["on_success"] = "coerce_input"
        config["transforms"] = [self._failing_coerce_transform(on_error="errors")]
        config["sinks"]["errors"] = self._errors_sink(tmp_path)
        config_file = self._write_config(tmp_path, config)

        result = runner.invoke(app, ["run", "-s", str(config_file), "--execute", "--format", "json"])
        assert result.exit_code == 2, f"All-rows-failed run must exit 2, got {result.exit_code}: {result.output}"

        events = [json.loads(line) for line in result.output.splitlines() if line.strip().startswith("{")]
        execution_results = [e for e in events if e.get("event") == "execution_result"]
        assert len(execution_results) == 1, f"Expected one execution_result event, got {events!r}"
        assert execution_results[0]["exit_code"] == 2
        assert execution_results[0]["status"] == "failed"
        run_completed = [e for e in events if e.get("event") == "run_completed"]
        assert run_completed and run_completed[0]["exit_code"] == 2


class TestTransformErrorSinkRouting:
    """Tests for sinks only reachable via transform on_error divert edges.

    Verifies that a sink referenced only by on_error doesn't break DAG
    validation. The __error_N__ divert edge makes it reachable in the graph.
    """

    def test_dedicated_error_sink_does_not_break_graph(self, tmp_path: Path) -> None:
        """A sink only referenced by on_error must not break DAG validation."""
        input_csv = tmp_path / "input.csv"
        input_csv.write_text("id,value\n1,good\n2,bad\n3,ok\n")

        config = {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "passthrough_input",
                    "options": {
                        "path": str(input_csv),
                        "on_validation_failure": "discard",
                        "schema": {"mode": "observed"},
                    },
                }
            },
            "transforms": [
                {
                    "name": "passthrough_0",
                    "plugin": "passthrough",
                    "input": "passthrough_input",
                    "on_success": "default",
                    "on_error": "errors",
                    "options": {"schema": {"mode": "observed"}},
                },
            ],
            "sinks": {
                "default": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "output.json"),
                        "schema": {"mode": "observed"},
                    },
                },
                "errors": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "errors.json"),
                        "schema": {"mode": "observed"},
                    },
                },
            },
            "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}"},
            "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
        }

        config_path = tmp_path / "settings.yaml"
        config_path.write_text(yaml.dump(config))

        from elspeth.cli import app

        result = runner.invoke(app, ["run", "-s", str(config_path), "--execute"])
        assert result.exit_code == 0, f"Pipeline failed: {result.output}"


# ===========================================================================
# CLI join command tests (ADR-030 §B.1, slice 5 task c)
# ===========================================================================


def _make_minimal_settings(tmp_path: Path, *, config_hash_override: str | None = None, dump_to_jsonl: bool = False) -> Path:
    """Write a minimal settings.yaml and return the path.

    The config_hash stored in the run row is whatever ``stable_hash(resolve_config(settings))``
    produces for this config.  For refusal tests we either use the real hash or patch the
    run row with a known mismatch value.
    """
    sample_csv = tmp_path / "data.csv"
    sample_csv.write_text("id,name\n1,alice\n")
    config = {
        "sources": {
            "primary": {
                "plugin": "csv",
                "on_success": "default",
                "options": {
                    "path": str(sample_csv),
                    "on_validation_failure": "discard",
                    "schema": {"mode": "observed"},
                },
            }
        },
        "sinks": {
            "default": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {
                    "path": str(tmp_path / "output.json"),
                    "schema": {"mode": "observed"},
                },
            },
        },
        "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}", "dump_to_jsonl": dump_to_jsonl},
        "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
    }
    (tmp_path / "payloads").mkdir(mode=0o700, exist_ok=True)
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text(yaml.dump(config))
    return settings_path


def _seed_joinable_completed_pipeline_run(tmp_path: Path, *, dump_to_jsonl: bool = False) -> tuple[Path, str]:
    """Run a real pipeline, then reopen it as RUNNING under a live leader seat so join admits a follower.

    The real run registers the graph, sources and edges that join checks.
    """
    from sqlalchemy import select, update

    from elspeth.cli import app
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.core.landscape.schema import runs_table

    settings_path = _make_minimal_settings(tmp_path, dump_to_jsonl=dump_to_jsonl)
    initial = runner.invoke(app, ["run", "--settings", str(settings_path), "--execute"])
    assert initial.exit_code == 0, initial.output
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False)
    try:
        with db.engine.begin() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            conn.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(status="running", completed_at=None))
        RunCoordinationRepository(db.engine).acquire_run_leadership(
            run_id=run_id,
            worker_id=f"worker:{run_id}:leaderabc123",
            window_seconds=3600,
            entry_point="resume",
        )
    finally:
        db.close()
    return settings_path, run_id


def _seed_running_run(
    tmp_path: Path,
    *,
    run_id: str,
    config_hash: str,
    status: str = "running",
    live_leader: bool = True,
) -> None:
    """Seed the landscape DB with a run row and (optionally) a live coordination seat."""
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.landscape.schema import run_coordination_table, run_workers_table, runs_table
    from elspeth.core.payload_ledger.provisioning import provision_payload_root

    db_path = tmp_path / "landscape.db"
    db = LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=True)
    try:
        provision_payload_root(db, tmp_path / "payloads")
        with db.engine.begin() as conn:
            conn.execute(
                insert(runs_table).values(
                    run_id=run_id,
                    started_at=_JOIN_NOW,
                    config_hash=config_hash,
                    settings_json="{}",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    rate_limit_policy_json=RateLimitRegistry(RuntimeRateLimitConfig.from_settings(RateLimitSettings())).policy().to_json(),
                    canonical_version=CANONICAL_VERSION,
                    status=status,
                    # A terminal run row carries its completion time; the run loader refuses one without it.
                    completed_at=None if status == "running" else _JOIN_NOW,
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
            if live_leader:
                leader_wid = f"worker:{run_id}:leaderabc123"
                expires = (_JOIN_NOW + timedelta(seconds=_JOIN_WINDOW)).replace(tzinfo=None)
                conn.execute(
                    insert(run_coordination_table).values(
                        run_id=run_id,
                        leader_worker_id=leader_wid,
                        leader_epoch=1,
                        leader_heartbeat_expires_at=expires,
                        updated_at=_JOIN_NOW.replace(tzinfo=None),
                    )
                )
                conn.execute(
                    insert(run_workers_table).values(
                        worker_id=leader_wid,
                        run_id=run_id,
                        role="leader",
                        status="active",
                        registered_at=_JOIN_NOW.replace(tzinfo=None),
                        heartbeat_expires_at=expires,
                    )
                )
    finally:
        db.close()


def _assert_joined_worker_departed_once(tmp_path: Path, worker_id: str) -> None:
    from sqlalchemy import select

    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.landscape.schema import run_coordination_events_table, run_workers_table

    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False)
    try:
        with db.engine.connect() as conn:
            status = conn.execute(select(run_workers_table.c.status).where(run_workers_table.c.worker_id == worker_id)).scalar_one()
            events = (
                conn.execute(
                    select(run_coordination_events_table.c.event_type)
                    .where(run_coordination_events_table.c.worker_id == worker_id)
                    .order_by(run_coordination_events_table.c.seq)
                )
                .scalars()
                .all()
            )
    finally:
        db.close()
    assert status == "departed"
    assert events == ["worker_register", "worker_depart"]


class TestJoinCommand:
    """Tests for ``elspeth join`` CLI (ADR-030 §B.1, slice 5 task c).

    Each test seeds a temporary SQLite DB to the relevant state without going
    through a full pipeline run, keeping the fixture footprint minimal.
    """

    def test_join_requires_settings_or_default(self, tmp_path: Path) -> None:
        """join exits 1 when settings.yaml is absent and no --settings provided."""
        from elspeth.cli import app

        db_path = tmp_path / "landscape.db"

        # Invoke from a temp directory that has NO settings.yaml.
        with runner.isolated_filesystem():
            result = runner.invoke(
                app,
                ["join", "run-missing-settings", "--database", str(db_path)],
            )

        assert result.exit_code == 1
        assert "Settings" in result.output or "settings" in result.output

    def test_join_refused_terminal_run(self, tmp_path: Path) -> None:
        """join exits 1 with a clear refusal when the run is COMPLETED (terminal)."""
        from elspeth.cli import app

        run_id = "run-terminal-001"
        settings_path = _make_minimal_settings(tmp_path)
        _seed_running_run(tmp_path, run_id=run_id, config_hash=fake_sha256("any"), status="completed", live_leader=False)

        result = runner.invoke(
            app,
            ["join", run_id, "--settings", str(settings_path)],
        )

        assert result.exit_code == 1
        combined = result.output
        assert "terminal" in combined.lower() or "completed" in combined.lower() or "cannot" in combined.lower()

    def test_join_refused_config_mismatch(self, tmp_path: Path) -> None:
        """join exits 1 when the joiner's config hash differs from the run's."""
        from elspeth.cli import app

        run_id = "run-hash-mismatch-002"
        settings_path = _make_minimal_settings(tmp_path)

        # Seed with a deliberately wrong config_hash so the admission check refuses.
        _seed_running_run(tmp_path, run_id=run_id, config_hash=fake_sha256("totally-wrong-hash"), live_leader=True)

        result = runner.invoke(
            app,
            ["join", run_id, "--settings", str(settings_path)],
        )

        assert result.exit_code == 1
        # examples/join_refused/run.sh asserts this exact reason text, so it is pinned exactly here.
        assert "does not match the run's config_hash" in result.output

    def test_join_refused_no_live_leader(self, tmp_path: Path) -> None:
        """join exits 1 and names elspeth resume when the leader seat is dead."""
        from elspeth.cli import app
        from elspeth.config_loading import load_settings
        from elspeth.core.canonical import stable_hash
        from elspeth.core.config import resolve_config

        run_id = "run-dead-leader-003"
        settings_path = _make_minimal_settings(tmp_path)

        # Compute the real config_hash so the hash check passes, then insert an expired seat.
        settings_config = load_settings(settings_path)
        real_hash = stable_hash(resolve_config(settings_config))

        # Seed with live_leader=False: no seat row, so no live leader.
        _seed_running_run(tmp_path, run_id=run_id, config_hash=real_hash, live_leader=False)

        result = runner.invoke(
            app,
            ["join", run_id, "--settings", str(settings_path)],
        )

        assert result.exit_code == 1
        combined = result.output
        assert "leader" in combined.lower() or "resume" in combined.lower()

    def test_join_clean_depart(self, tmp_path: Path) -> None:
        """join exits 0 and emits a departed confirmation after admission + immediate drain completion.

        The drain loop is stubbed to return immediately (simulating zero available
        work + run already terminal) so the test stays deterministic and fast without
        real wall-clock sleeps.
        """
        from unittest.mock import patch

        from elspeth.cli import app

        settings_path, run_id = _seed_joinable_completed_pipeline_run(tmp_path)

        with patch("elspeth.engine.orchestrator.follower.FollowerProcessor._drain_loop", autospec=True, return_value=None):
            result = runner.invoke(app, ["join", run_id, "--settings", str(settings_path), "--format", "json"])

        assert result.exit_code == 0, result.output
        joined, departed = [json.loads(line) for line in result.stdout.splitlines()]
        assert (joined["event"], departed["event"]) == ("joined", "departed")
        assert joined["worker_id"] == departed["worker_id"]
        _assert_joined_worker_departed_once(tmp_path, joined["worker_id"])

    def test_join_binds_service_limiters_to_follower_shutdown(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from elspeth.cli import app
        from elspeth.contracts.plugin_context import PluginContext

        settings_path, run_id = _seed_joinable_completed_pipeline_run(tmp_path)

        def drain(_processor: object, ctx: PluginContext, _heartbeat: object) -> None:
            assert ctx.rate_limit_registry is not None and ctx.shutdown_event is not None
            limiter = ctx.rate_limit_registry.get_limiter("api.example")
            ctx.shutdown_event.set()
            with pytest.raises(InterruptedError):
                limiter.acquire()

        with patch("elspeth.engine.orchestrator.follower.FollowerProcessor._drain_loop", autospec=True, side_effect=drain):
            result = runner.invoke(app, ["join", run_id, "--settings", str(settings_path)])

        assert result.exit_code == 0, result.exception

    def test_join_interruption_signals_pooled_workers_before_cleanup(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from elspeth.cli import app
        from elspeth.contracts.contexts import LifecycleContext
        from elspeth.plugins.sinks.json_sink import JSONSink

        settings_path, run_id = _seed_joinable_completed_pipeline_run(tmp_path)
        shutdown_at_cleanup: list[bool] = []
        on_complete = JSONSink.on_complete

        def cleanup(sink: JSONSink, ctx: LifecycleContext) -> None:
            assert ctx.shutdown_event is not None
            shutdown_at_cleanup.append(ctx.shutdown_event.is_set())
            on_complete(sink, ctx)

        with (
            patch("elspeth.engine.orchestrator.follower.FollowerProcessor._drain_loop", autospec=True, side_effect=KeyboardInterrupt),
            patch.object(JSONSink, "on_complete", autospec=True, side_effect=cleanup),
        ):
            result = runner.invoke(app, ["join", run_id, "--settings", str(settings_path)])

        assert result.exit_code == 3, result.exception
        assert shutdown_at_cleanup == [True]

    @pytest.mark.parametrize(
        "status_value",
        ["completed", "completed_with_failures", "failed", "empty", "interrupted", None],
        ids=lambda value: value or "run_absent",
    )
    def test_join_departure_names_the_terminal_status_the_follower_read(self, tmp_path: Path, status_value: str | None) -> None:
        """join's clean departure reports the run status the follower read, never "completed" for a failed run.

        Exit code 0 is unchanged for every terminal status: it reports the
        follower's clean departure, not the run's outcome.
        """
        from unittest.mock import create_autospec, patch

        from elspeth.cli import app
        from elspeth.contracts.enums import RunStatus
        from elspeth.engine.orchestrator.follower import FollowerProcessor

        settings_path, run_id = _seed_joinable_completed_pipeline_run(tmp_path)
        expected = (
            f"run ended with status {status_value}, departed cleanly"
            if status_value is not None
            else "run is no longer recorded, departed cleanly"
        )

        for output_format in ("console", "json"):
            mock_follower = create_autospec(FollowerProcessor, instance=True)
            mock_follower.run.return_value = RunStatus(status_value) if status_value is not None else None
            # Each join mints a new worker under the same live leader seat.
            with patch("elspeth.engine.orchestrator.follower.build_follower_processor", return_value=mock_follower):
                result = runner.invoke(app, ["join", run_id, "--settings", str(settings_path), "--format", output_format])

            assert result.exit_code == 0, f"{output_format}: exit {result.exit_code}\n{result.output}"
            if output_format == "console":
                # The sentence a person reads is the deliverable: it names the status the follower read.
                assert expected in result.output
            else:
                events = [json.loads(line) for line in result.output.splitlines() if line.startswith("{")]
                departed = [event for event in events if event["event"] == "departed"]
                assert len(departed) == 1, result.output
                # Scripts read the typed status; the message is for people and only has to be present.
                assert departed[0]["run_status"] == status_value
                assert type(departed[0]["message"]) is str and departed[0]["message"]
                assert departed[0]["run_id"] == run_id

    @pytest.mark.parametrize(
        ("failure_site", "expected_exit", "diagnostic"),
        [
            ("payloads", 1, "cannot open payload root"),
            ("journal", 4, "worker journal unavailable"),
            ("processor", 4, "AuditIntegrityError"),
        ],
    )
    def test_join_setup_failure_departs_admitted_worker(
        self, tmp_path: Path, failure_site: str, expected_exit: int, diagnostic: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.cli import app
        from elspeth.contracts.errors import AuditIntegrityError

        settings_path, run_id = _seed_joinable_completed_pipeline_run(tmp_path, dump_to_jsonl=failure_site == "journal")
        if failure_site == "payloads":
            # The CLI checks the root before admission. Lose it *after* the
            # actual join to exercise the departure path under partial setup.
            from elspeth.engine import Orchestrator

            join = Orchestrator.join_run

            def join_then_move(orchestrator: Orchestrator, *args: Any, **kwargs: Any):
                member = join(orchestrator, *args, **kwargs)
                (tmp_path / "payloads").rename(tmp_path / "offline-payloads")
                return member

            monkeypatch.setattr(Orchestrator, "join_run", join_then_move)
        elif failure_site == "journal":
            monkeypatch.setattr("elspeth.core.landscape.database.LandscapeJournal", _CallRecorder(side_effect=OSError(diagnostic)))
        else:
            monkeypatch.setattr(
                "elspeth.engine.orchestrator.follower.build_follower_processor",
                _CallRecorder(side_effect=AuditIntegrityError("invalid follower graph")),
            )
        result = runner.invoke(app, ["join", run_id, "--settings", str(settings_path), "--format", "json"])

        assert result.exit_code == expected_exit, result.output
        joined = json.loads(result.stdout)
        assert joined["event"] == "joined"
        assert diagnostic in result.stderr

        _assert_joined_worker_departed_once(tmp_path, joined["worker_id"])

    def test_join_startup_failure_departs_admitted_worker_and_cleans_plugins(self, tmp_path: Path) -> None:
        """Partial follower startup cleans only plugins whose on_start completed."""
        from types import SimpleNamespace
        from unittest.mock import patch

        from sqlalchemy import select

        from elspeth.cli import _build_resume_graph, _instantiate_plugins_for_runtime_preflight, app
        from elspeth.config_loading import load_settings
        from elspeth.core.landscape import LandscapeDB
        from elspeth.core.landscape.schema import run_workers_table

        settings_path, run_id = _seed_joinable_completed_pipeline_run(tmp_path)
        settings_config = load_settings(settings_path)
        db_path = tmp_path / "landscape.db"

        from elspeth.contracts.hashing import stable_hash as effect_stable_hash
        from elspeth.engine.orchestrator.preflight import (
            SinkEffectExecutionPurpose,
            SinkEffectRuntimeBinding,
        )
        from elspeth.plugins.sinks.json_sink import JSONSink
        from elspeth.plugins.transforms.passthrough import PassThrough

        started_transform = PassThrough({"schema": {"mode": "observed"}})
        started_transform.node_id = "transform-started"
        started_transform.on_start = _CallRecorder()  # type: ignore[method-assign]
        started_transform.on_complete = _CallRecorder()  # type: ignore[method-assign]
        started_transform.close = _CallRecorder()  # type: ignore[method-assign]

        failing_sink = JSONSink(dict(settings_config.sinks["default"].options))
        failing_sink.node_id = "sink-failing"
        failing_sink._on_write_failure = settings_config.sinks["default"].on_write_failure
        failing_sink.on_start = _CallRecorder(side_effect=RuntimeError("sink startup failed"))  # type: ignore[method-assign]
        failing_sink.on_complete = _CallRecorder()  # type: ignore[method-assign]
        failing_sink.close = _CallRecorder()  # type: ignore[method-assign]
        effect_mode = type(failing_sink)._resolve_sink_effect_mode(
            dict(settings_config.sinks["default"].options),
            purpose=SinkEffectExecutionPurpose.FOLLOWER,
        )
        plugins = SimpleNamespace(
            sources={"primary": object()},
            source_settings_map={"primary": object()},
            transforms=[SimpleNamespace(plugin=started_transform)],
            aggregations={},
            sinks={"default": failing_sink},
            sink_effect_bindings={
                "default": SinkEffectRuntimeBinding(
                    sink_name="default",
                    sink=failing_sink,
                    sink_type=type(failing_sink),
                    config_fingerprint=effect_stable_hash(dict(settings_config.sinks["default"].options)),
                    purpose=SinkEffectExecutionPurpose.FOLLOWER,
                    effect_mode=effect_mode,
                )
            },
        )
        execution_graph = _build_resume_graph(
            settings_config, _instantiate_plugins_for_runtime_preflight(settings_config, purpose=SinkEffectExecutionPurpose.FOLLOWER)
        )

        with (
            patch("elspeth.plugins.infrastructure.runtime_factory.instantiate_plugins_from_config", return_value=plugins),
            patch("elspeth.cli._build_resume_graph", return_value=execution_graph),
            patch("elspeth.engine.orchestrator.follower.build_follower_processor") as mock_build_follower,
            # Only the lifecycle probes differ from the registered graph.
            # Compatibility has dedicated coverage in test_follower_join_and_drain.py.
            patch("elspeth.engine.orchestrator.join_admission.JoinAdmissionService._check_join_compatibility", return_value=None),
        ):
            result = runner.invoke(
                app,
                ["join", run_id, "--settings", str(settings_path)],
            )

        assert result.exit_code == 4, (result.output, result.exception)
        assert "sink startup failed" in result.output
        mock_build_follower.assert_called_once()
        started_transform.on_start.assert_called_once()
        started_transform.on_complete.assert_called_once()
        started_transform.close.assert_called_once()
        failing_sink.on_start.assert_called_once()
        assert failing_sink.on_complete.calls == []
        assert failing_sink.close.calls == []

        verify_db = LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=False)
        try:
            with verify_db.engine.connect() as conn:
                follower_rows = (
                    conn.execute(
                        select(run_workers_table.c.worker_id, run_workers_table.c.status)
                        .where(run_workers_table.c.run_id == run_id)
                        .where(run_workers_table.c.role == "follower")
                    )
                    .mappings()
                    .all()
                )
        finally:
            verify_db.close()

        assert len(follower_rows) == 1
        assert follower_rows[0]["status"] == "departed"

    def test_join_json_format_suppresses_db_banner(self, tmp_path: Path) -> None:
        """join --format json must NOT print the settings-derived DB banner to stdout.

        Regression: the settings-derived database path emitted an unconditional
        ``typer.echo("Using database from settings.yaml: ...")`` to stdout BEFORE the
        JSON events.  A caller parsing stdout as JSON/JSONL would choke on that
        non-JSON line.  The banner is informational and must be suppressed in JSON
        mode, matching the ``resume`` command's ``if output_format != "json"``
        convention.  It still appears in (default) console mode.

        The banner fires during DB resolution — ahead of admission — so a RUNNING
        run with no live leader is sufficient to reach the banner site; admission
        refusing afterwards (exit 1) does not affect the assertion.
        """
        from elspeth.cli import app

        run_id = "run-json-banner-005"
        settings_path = _make_minimal_settings(tmp_path)
        _seed_running_run(tmp_path, run_id=run_id, config_hash=fake_sha256("any"), live_leader=False)

        banner = "Using database from settings.yaml"

        # Console mode (default): banner expected on stdout.
        console_result = runner.invoke(app, ["join", run_id, "--settings", str(settings_path)])
        assert banner in console_result.output, f"Console mode should print the banner.\nOutput:\n{console_result.output}"

        # JSON mode: banner must NOT pollute stdout.
        json_result = runner.invoke(app, ["join", run_id, "--settings", str(settings_path), "--format", "json"])
        assert banner not in json_result.output, f"JSON mode must suppress the banner.\nOutput:\n{json_result.output}"


# ===========================================================================
# Eviction handling tests — elspeth-c6da3d69f1
# Verify that ``run`` and ``resume`` emit event=evicted / exit 3 (not
# event=error / exit 4) when RunWorkerEvictedError escapes the execution seam.
# ===========================================================================


def _make_jsonl_settings(tmp_path: Path) -> Path:
    """Write a minimal settings.yaml using a JSONL sink (supports resume) and return the path."""
    sample_csv = tmp_path / "data.csv"
    sample_csv.write_text("id,name\n1,alice\n")
    config = {
        "sources": {
            "primary": {
                "plugin": "csv",
                "on_success": "default",
                "options": {
                    "path": str(sample_csv),
                    "on_validation_failure": "discard",
                    "schema": {"mode": "observed"},
                },
            }
        },
        "sinks": {
            "default": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {
                    "path": str(tmp_path / "output.jsonl"),
                    "schema": {"mode": "observed"},
                },
            },
        },
        "landscape": {"url": f"sqlite:///{tmp_path / 'landscape.db'}"},
        "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
    }
    (tmp_path / "payloads").mkdir(mode=0o700, exist_ok=True)
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text(yaml.dump(config))
    return settings_path


class TestRunResumeEviction:
    """Verify that RunWorkerEvictedError is caught by dedicated 'except' arms in
    'run' and 'resume', emitting event=evicted / exit 3 (not event=error / exit 4).

    Regression for elspeth-c6da3d69f1: before the fix these commands fell
    through to 'except Exception' and emitted event=error with a traceback.
    """

    def test_run_evicted_emits_evicted_event(self, tmp_path: Path) -> None:
        """``elspeth run --format json`` exits 3 and emits event=evicted when
        RunWorkerEvictedError escapes _execute_pipeline_with_instances.

        PRE-FIX behaviour: exit 4, event=error (falls through to except Exception).
        POST-FIX behaviour: exit 3, event=evicted (dedicated arm before TIER_1_ERRORS).
        """
        from unittest.mock import patch

        from elspeth.cli import app
        from elspeth.contracts.errors import RunWorkerEvictedError

        settings_path = _make_minimal_settings(tmp_path)

        eviction_exc = RunWorkerEvictedError(worker_id="worker:run-x:abc", run_id="run-x")

        with patch(
            "elspeth.cli._execute_pipeline_with_instances",
            side_effect=eviction_exc,
        ):
            result = runner.invoke(
                app,
                ["run", "--settings", str(settings_path), "--execute", "--format", "json"],
            )

        # Must exit 3 (evicted / interrupted-style), not 4 (unhandled exception).
        assert result.exit_code == 3, f"Expected exit 3 for eviction but got {result.exit_code}.\nOutput:\n{result.output}"

        # Combined stdout+stderr from CliRunner — find the evicted JSON line.
        combined = result.output
        evicted_lines = [line for line in combined.splitlines() if '"event"' in line and '"evicted"' in line]
        assert evicted_lines, f"Expected a JSON line with event=evicted, got none.\nOutput:\n{combined}"

        event = json.loads(evicted_lines[0])
        assert event["event"] == "evicted"
        assert event.get("run_id") == "run-x"
        assert event.get("worker_id") == "worker:run-x:abc"
        assert "message" in event

        # Must NOT emit event=error or a Python traceback.
        assert '"event": "error"' not in combined and '"event":"error"' not in combined, f"Must not emit event=error.\nOutput:\n{combined}"
        assert "Traceback" not in combined, f"Must not emit a traceback.\nOutput:\n{combined}"

    def test_resume_evicted_emits_evicted_event(self, tmp_path: Path) -> None:
        """``elspeth resume --execute --format json`` exits 3 and emits event=evicted
        when RunWorkerEvictedError escapes _execute_resume_with_instances.

        PRE-FIX behaviour: exit 4, event=error (falls through to except Exception).
        POST-FIX behaviour: exit 3, event=evicted (dedicated arm before TIER_1_ERRORS).
        """
        from types import SimpleNamespace
        from unittest.mock import patch

        from elspeth.cli import app
        from elspeth.contracts.checkpoint import ResumeCheck
        from elspeth.contracts.errors import RunWorkerEvictedError

        run_id = "run-evict-resume-001"
        settings_path = _make_jsonl_settings(tmp_path)

        # Seed the landscape DB so LandscapeDB.from_url succeeds and the
        # schema-inspection guard passes.
        from elspeth.core.landscape import LandscapeDB
        from elspeth.core.payload_ledger.provisioning import provision_payload_root

        db_path = tmp_path / "landscape.db"
        with LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=True) as seed_db:
            provision_payload_root(seed_db, tmp_path / "payloads")

        eviction_exc = RunWorkerEvictedError(worker_id="worker:resume-x:xyz", run_id=run_id)

        mock_resume_point = SimpleNamespace(sequence_number=0, barrier_scalars=None)

        with (
            patch(
                "elspeth.core.checkpoint.recovery.RecoveryManager.can_resume",
                return_value=ResumeCheck(can_resume=True),
            ),
            patch(
                "elspeth.core.checkpoint.recovery.RecoveryManager.get_resume_point",
                return_value=mock_resume_point,
            ),
            patch(
                "elspeth.core.checkpoint.recovery.RecoveryManager.count_work_awaiting_resume",
                return_value=(0, 0),
            ),
            patch(
                "elspeth.core.checkpoint.recovery.RecoveryManager.count_blocked_barrier_items",
                return_value=0,
            ),
            patch(
                "elspeth.cli._execute_resume_with_instances",
                side_effect=eviction_exc,
            ),
        ):
            result = runner.invoke(
                app,
                ["resume", run_id, "--settings", str(settings_path), "--execute", "--format", "json"],
            )

        # Must exit 3 (evicted / interrupted-style), not 4 (unhandled exception).
        assert result.exit_code == 3, f"Expected exit 3 for eviction but got {result.exit_code}.\nOutput:\n{result.output}"

        combined = result.output
        evicted_lines = [line for line in combined.splitlines() if '"event"' in line and '"evicted"' in line]
        assert evicted_lines, f"Expected a JSON line with event=evicted, got none.\nOutput:\n{combined}"

        event = json.loads(evicted_lines[0])
        assert event["event"] == "evicted"
        assert event.get("run_id") == run_id
        assert event.get("worker_id") == "worker:resume-x:xyz"
        assert "message" in event

        # Must NOT emit event=error or a Python traceback.
        assert '"event": "error"' not in combined and '"event":"error"' not in combined, f"Must not emit event=error.\nOutput:\n{combined}"
        assert "Traceback" not in combined, f"Must not emit a traceback.\nOutput:\n{combined}"


class TestRunSchemaCompatibility:
    """Schema epoch mismatches are actionable operator errors, not framework tracebacks."""

    def test_run_schema_compatibility_error_is_human_friendly(self, tmp_path: Path) -> None:
        """``elspeth run`` reports stale audit DB guidance without a traceback."""
        from unittest.mock import patch

        from elspeth.cli import app
        from elspeth.core.landscape.database import SchemaCompatibilityError

        settings_path = _make_minimal_settings(tmp_path)
        stale_schema = SchemaCompatibilityError(
            "Landscape database schema is outdated.\n\n"
            "schema epoch is incompatible:\n"
            "Database epoch: 21\n"
            "Current epoch: 22\n\n"
            "Pre-1.0 schemas are not migrated in place. Uninstall the deployment,\n"
            "delete/recreate the database, and reinstall this ELSPETH version.\n\n"
            f"Database: sqlite:///{tmp_path / 'landscape.db'}"
        )

        with patch("elspeth.cli._execute_pipeline_with_instances", side_effect=stale_schema):
            result = runner.invoke(app, ["run", "--settings", str(settings_path), "--execute"])

        assert result.exit_code == 1
        combined = result.output
        assert "Landscape database schema is outdated" in combined
        assert "schema epoch is incompatible" in combined
        assert "delete/recreate the database" in combined
        assert "SchemaCompatibilityError" not in combined
        assert "Traceback" not in combined, f"Must not emit a traceback.\nOutput:\n{combined}"

    def test_run_schema_compatibility_error_json_is_agent_friendly(self, tmp_path: Path) -> None:
        """JSON mode emits a structured stale-schema event without traceback fields."""
        from unittest.mock import patch

        from elspeth.cli import app
        from elspeth.core.landscape.database import SchemaCompatibilityError

        settings_path = _make_minimal_settings(tmp_path)
        stale_schema = SchemaCompatibilityError(
            "Landscape database schema is outdated.\n\nschema epoch is incompatible:\nDatabase epoch: 21\nCurrent epoch: 22"
        )

        with patch("elspeth.cli._execute_pipeline_with_instances", side_effect=stale_schema):
            result = runner.invoke(app, ["run", "--settings", str(settings_path), "--execute", "--format", "json"])

        assert result.exit_code == 1
        # User manual, "Errors in JSON Mode": an error event has no level, a log record has one.
        events = [json.loads(line) for line in result.output.splitlines() if '"event"' in line]
        (event,) = [entry for entry in events if "level" not in entry]
        assert event == {
            "event": "schema_compatibility_error",
            "error_type": "SchemaCompatibilityError",
            "message": str(stale_schema),
        }
        assert all({"event", "level", "timestamp"} <= entry.keys() for entry in events if entry is not event)
        assert "traceback" not in event
        assert "Traceback" not in result.output, f"Must not emit a traceback.\nOutput:\n{result.output}"
