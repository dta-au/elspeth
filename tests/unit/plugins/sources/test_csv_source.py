"""Tests for CSV source plugin."""

import csv
from pathlib import Path

import pytest

from elspeth.contracts.plugin_context import PluginContext
from tests.fixtures.factories import make_context, make_source_context
from tests.fixtures.landscape import RecorderSetup, make_recorder_with_run

# Dynamic schema config for tests - SourceDataConfig requires schema
DYNAMIC_SCHEMA = {"mode": "observed"}

# Standard quarantine routing for tests
QUARANTINE_SINK = "quarantine"


def _make_csv_context_with_audit_recorder() -> tuple[PluginContext, RecorderSetup]:
    setup = make_recorder_with_run(source_node_id="source_csv", source_plugin_name="csv")
    ctx = PluginContext(
        run_id=setup.run_id,
        coordination_token=setup.coordination_token,
        node_id=setup.source_node_id,
        config={},
        landscape=setup.factory.plugin_audit_writer(),
    )
    return ctx, setup


class TestCSVSource:
    """Tests for CSVSource plugin."""

    @pytest.fixture
    def sample_csv(self, tmp_path: Path) -> Path:
        """Create a sample CSV file."""
        csv_file = tmp_path / "sample.csv"
        csv_file.write_text("id,name,value\n1,alice,100\n2,bob,200\n3,carol,300\n")
        return csv_file

    @pytest.fixture
    def ctx(self) -> PluginContext:
        """Create a plugin context with real landscape and source node records."""
        return make_source_context(plugin_name="csv")

    def test_has_required_attributes(self) -> None:
        """CSVSource has name and output_schema."""
        from elspeth.plugins.sources.csv_source import CSVSource

        assert CSVSource.name == "csv"
        # output_schema is an instance attribute (set based on config)
        source = CSVSource(
            {
                "path": "/tmp/test.csv",
                "schema": DYNAMIC_SCHEMA,
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        assert hasattr(source, "output_schema")

    def test_agent_assistance_explains_headered_and_headerless_paths(self) -> None:
        """CSVSource hint tells the composer how to reason about headers."""
        from elspeth.plugins.sources.csv_source import CSVSource

        assistance = CSVSource.get_agent_assistance(issue_code=None)

        assert assistance is not None
        joined_hints = "\n".join(hint.text for hint in assistance.composer_hints)
        assert "first non-skipped row as headers" in joined_hints
        assert "headerless" in joined_hints
        assert "columns" in joined_hints
        assert "Do not copy a header row into inline source data" in joined_hints

    def test_load_yields_rows(self, sample_csv: Path, ctx: PluginContext) -> None:
        """load() yields dict rows from CSV."""
        from elspeth.plugins.sources.csv_source import CSVSource

        source = CSVSource(
            {
                "path": str(sample_csv),
                "schema": DYNAMIC_SCHEMA,
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        rows = list(source.load(ctx))

        assert len(rows) == 3
        # All rows are SourceRow objects - access .row for data
        assert rows[0].row == {"id": "1", "name": "alice", "value": "100"}
        assert rows[0].is_quarantined is False
        assert rows[1].row["name"] == "bob"
        assert rows[2].row["value"] == "300"

    def test_load_with_delimiter(self, tmp_path: Path, ctx: PluginContext) -> None:
        """CSV with custom delimiter."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "semicolon.csv"
        csv_file.write_text("id;name;value\n1;alice;100\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "delimiter": ";",
                "schema": DYNAMIC_SCHEMA,
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].row["name"] == "alice"

    def test_load_with_encoding(self, tmp_path: Path, ctx: PluginContext) -> None:
        """CSV with non-UTF8 encoding."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "latin1.csv"
        csv_file.write_bytes(b"id,name\n1,caf\xe9\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "encoding": "latin-1",
                "schema": DYNAMIC_SCHEMA,
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        rows = list(source.load(ctx))

        assert rows[0].row["name"] == "café"

    def test_close_is_idempotent(self, sample_csv: Path, ctx: PluginContext) -> None:
        """close() can be called multiple times."""
        from elspeth.plugins.sources.csv_source import CSVSource

        source = CSVSource(
            {
                "path": str(sample_csv),
                "schema": DYNAMIC_SCHEMA,
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        list(source.load(ctx))  # Consume iterator
        source.close()
        source.close()  # Should not raise

    def test_file_not_found_raises(self, ctx: PluginContext) -> None:
        """Missing file raises FileNotFoundError."""
        from elspeth.plugins.sources.csv_source import CSVSource

        source = CSVSource(
            {
                "path": "/nonexistent/file.csv",
                "schema": DYNAMIC_SCHEMA,
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        with pytest.raises(FileNotFoundError):
            list(source.load(ctx))

    def test_has_plugin_version(self) -> None:
        """CSVSource has explicit plugin_version for audit trail.

        Per the auditability principle (ARCHITECTURE.md §Design Principles):
        every decision must be traceable
        to source data, configuration, AND code version. The plugin_version
        attribute is recorded in the Landscape audit trail's nodes table.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        # Class attribute check - doesn't require valid config
        assert hasattr(CSVSource, "plugin_version")
        assert isinstance(CSVSource.plugin_version, str)
        assert CSVSource.plugin_version != "0.0.0"  # Must not be placeholder
        assert CSVSource.plugin_version == "1.0.0"


class TestCSVSourceConfigValidation:
    """Test CSVSource config validation."""

    def test_missing_path_raises_error(self) -> None:
        """Empty config raises PluginConfigError."""
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="path"):
            CSVSource({"schema": DYNAMIC_SCHEMA, "on_validation_failure": QUARANTINE_SINK})

    def test_empty_path_raises_error(self) -> None:
        """Empty path string raises PluginConfigError."""
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="path cannot be empty"):
            CSVSource(
                {
                    "path": "",
                    "schema": DYNAMIC_SCHEMA,
                    "on_validation_failure": QUARANTINE_SINK,
                }
            )

    def test_unknown_field_raises_error(self) -> None:
        """Unknown config field raises PluginConfigError."""
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="Extra inputs"):
            CSVSource(
                {
                    "path": "/tmp/test.csv",
                    "schema": DYNAMIC_SCHEMA,
                    "on_validation_failure": QUARANTINE_SINK,
                    "unknown_field": "value",
                }
            )

    def test_missing_schema_raises_error(self) -> None:
        """Missing schema raises PluginConfigError with actionable mode guidance.

        The error must enumerate the available modes (observed/fixed/flexible)
        so the LLM-composer can self-repair on the next turn rather than echo
        a bare ``"schema: Field required"`` back at the operator
        (cf. elspeth-861b0c58f5).
        """
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError) as exc_info:
            CSVSource({"path": "/tmp/test.csv", "on_validation_failure": QUARANTINE_SINK})
        message = str(exc_info.value)
        assert "schema" in message
        assert "Field required" in message
        assert "mode: observed" in message
        assert "fixed" in message
        assert "flexible" in message

    def test_missing_on_validation_failure_raises_error(self) -> None:
        """Missing on_validation_failure raises PluginConfigError."""
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="on_validation_failure"):
            CSVSource({"path": "/tmp/test.csv", "schema": DYNAMIC_SCHEMA})


class TestCSVSourceQuarantineYielding:
    """Tests for CSV source yielding SourceRow.quarantined() for invalid rows."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        """Create a plugin context with real landscape and source node records."""
        return make_source_context(plugin_name="csv")

    def test_invalid_row_yields_quarantined_source_row(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Invalid row yields SourceRow.quarantined() with error info."""
        from elspeth.contracts import SourceRow
        from elspeth.plugins.sources.csv_source import CSVSource

        # CSV with invalid row (score is not an int)
        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,95\n2,bob,bad\n3,carol,92\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": {
                    "mode": "fixed",
                    "fields": ["id: int", "name: str", "score: int"],
                },
            }
        )

        results = list(source.load(ctx))

        # 2 valid rows + 1 quarantined - all are SourceRow
        assert len(results) == 3
        assert all(isinstance(r, SourceRow) for r in results)

        # First and third are valid SourceRows
        assert results[0].is_quarantined is False
        assert results[0].row["name"] == "alice"
        assert results[2].is_quarantined is False
        assert results[2].row["name"] == "carol"

        # Second is a quarantined SourceRow
        quarantined = results[1]
        assert quarantined.is_quarantined is True
        assert quarantined.row["name"] == "bob"
        assert quarantined.row["score"] == "bad"  # Original value preserved
        assert quarantined.quarantine_destination == "quarantine"
        assert quarantined.quarantine_error is not None
        assert "score" in quarantined.quarantine_error  # Error mentions the field

    def test_discard_mode_does_not_yield_invalid_rows(self, tmp_path: Path, ctx: PluginContext) -> None:
        """When on_validation_failure='discard', invalid rows are not yielded."""
        from elspeth.contracts import SourceRow
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name,score\n1,alice,95\n2,bob,bad\n3,carol,92\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "discard",
                "schema": {
                    "mode": "fixed",
                    "fields": ["id: int", "name: str", "score: int"],
                },
            }
        )

        results = list(source.load(ctx))

        # Only 2 valid rows - invalid row discarded
        assert len(results) == 2
        assert all(isinstance(r, SourceRow) and not r.is_quarantined for r in results)
        assert {r.row["name"] for r in results} == {"alice", "carol"}

    def test_malformed_csv_row_quarantined_not_crash(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Malformed CSV row (extra columns) should quarantine, not crash pipeline."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        # Row 2 has extra column - pandas ParserError
        csv_file.write_text("id,name\n1,alice\n2,bob,extra\n3,carol\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        # Should not crash - should yield 2 valid + 1 quarantined
        results = list(source.load(ctx))

        # Verify we got 3 total rows
        assert len(results) == 3

        # First row valid
        assert not results[0].is_quarantined
        assert results[0].row == {"id": "1", "name": "alice"}

        # Second row quarantined (parse error)
        assert results[1].is_quarantined is True
        assert results[1].quarantine_destination == "quarantine"
        assert results[1].quarantine_error is not None
        assert "parse error" in results[1].quarantine_error.lower()
        assert "__raw_line__" in results[1].row
        assert "__line_number__" in results[1].row

        # Third row valid
        assert not results[2].is_quarantined
        assert results[2].row == {"id": "3", "name": "carol"}

    def test_malformed_csv_row_with_discard_mode(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Malformed CSV row with discard mode should not yield quarantined row."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name\n1,alice\n2,bob,extra\n3,carol\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "discard",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        # Should not crash, should yield only valid rows
        results = list(source.load(ctx))

        # Only 2 valid rows, malformed row discarded
        assert len(results) == 2
        assert results[0].row == {"id": "1", "name": "alice"}
        assert results[1].row == {"id": "3", "name": "carol"}

    def test_header_normalization_collision_quarantined_not_crash(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Two EXTERNAL headers normalizing to the same name is Tier-3 garbage, not a crash.

        ``"Case Study"`` and ``"case-study"`` both normalize to ``case_study``. A
        collision means no rows are parseable, so the correct outcome mirrors the
        sibling csv.Error header path: record a parse-level validation error and yield
        a single header-level quarantined row — never an uncaught ValueError that
        aborts the whole run on bad external header data.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("Case Study,case-study\n1,2\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))

        assert len(results) == 1
        quarantined = results[0]
        assert quarantined.is_quarantined is True
        assert quarantined.quarantine_destination == "quarantine"
        assert quarantined.quarantine_error is not None
        assert "collision" in quarantined.quarantine_error.lower()

    def test_header_normalization_collision_discard_mode_yields_nothing(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Header collision under discard mode records the error and yields nothing (no crash)."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("Case Study,case-study\n1,2\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "discard",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))

        assert results == []

    def test_field_mapping_config_collision_still_crashes(self, tmp_path: Path, ctx: PluginContext) -> None:
        """A field_mapping CONFIG bug (Tier-1, our code) must STILL crash — not be quarantined.

        ``field_mapping`` is operator/system configuration, not external data. A key that
        does not exist in the source headers is a configuration error that ELSPETH owns,
        so it must surface as an uncaught error (crash loud), NOT be silently swallowed as
        if it were bad external header data. This guards against over-broadening the
        Tier-3 header-quarantine catch to also absorb Tier-1 config faults.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name\n1,alice\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
                "field_mapping": {"nonexistent_column": "renamed"},
            }
        )

        with pytest.raises(ValueError, match="field_mapping keys not found"):
            list(source.load(ctx))

    def test_csv_error_handling_defensive(self, tmp_path: Path, ctx: PluginContext) -> None:
        """CSV parsing with manual iteration handles csv.Error defensively.

        Regression test for P1 bug where csv.Error was not caught in for-loop iteration.
        Python's csv.reader rarely raises csv.Error (it's quite tolerant), so this test
        verifies the defensive code path exists even if triggering it is difficult.

        The actual fix ensures that IF csv.Error is ever raised during iteration,
        it will be caught and quarantined instead of crashing the run.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        # Use a CSV with multiline quoted field (valid CSV that tests iteration)
        # This verifies manual while/next() iteration works correctly
        csv_file.write_text('id,name\n1,alice\n2,"bob\nsmith"\n3,carol\n')

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        # Should not crash - manual iteration with try/except should work
        results = list(source.load(ctx))

        # Should get 3 valid rows (multiline field is valid CSV)
        assert len(results) == 3

        # All rows should be valid
        assert not results[0].is_quarantined
        assert results[0].row == {"id": "1", "name": "alice"}

        assert not results[1].is_quarantined
        assert results[1].row == {"id": "2", "name": "bob\nsmith"}  # Multiline field preserved

        assert not results[2].is_quarantined
        assert results[2].row == {"id": "3", "name": "carol"}

    def test_unterminated_quoted_field_quarantines_and_stops_processing(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Malformed quoted input should quarantine instead of merging later rows.

        Regression test for elspeth-8df72d9e80: default csv.reader leniency can
        merge later physical rows into an unterminated quoted field unless the
        parser is created in strict mode.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "unterminated_quote.csv"
        csv_file.write_text('id,name\n1,"alice\n2,bob\n3,carol\n')

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))

        assert len(results) == 1
        quarantined = results[0]
        assert quarantined.is_quarantined is True
        assert quarantined.quarantine_error is not None
        assert "CSV parse error" in quarantined.quarantine_error
        assert quarantined.row["__line_number__"] == 4

    def test_csv_error_in_data_rows_stops_processing(self, tmp_path: Path, ctx: PluginContext) -> None:
        """csv.Error in the main row loop stops processing — no silent continuation.

        Regression test for elspeth-b4f43cb5c3: csv.Error can leave the parser
        in a corrupted state where subsequent next() calls skip, merge, or
        misattribute rows. The skip_rows path already stops on csv.Error; the
        main row loop must do the same.
        """
        from unittest.mock import patch

        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id,name\n1,alice\n2,bob\n3,carol\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        # Inject csv.Error on the 3rd next() call (after header + first data row)
        original_csv_reader = csv.reader

        def patched_reader(*args, **kwargs):
            real_reader = original_csv_reader(*args, **kwargs)
            calls = {"count": 0}
            original_next = real_reader.__next__

            class ErrorInjectingReader:
                def __iter__(self):
                    return self

                def __next__(self):
                    calls["count"] += 1
                    if calls["count"] == 3:  # 1=header, 2=alice, 3=bob (error here)
                        raise csv.Error("injected: unmatched quote corrupted parser")
                    return original_next()

                @property
                def line_num(self):
                    return real_reader.line_num

            return ErrorInjectingReader()

        with patch("elspeth.plugins.sources.csv_source.csv.reader", side_effect=patched_reader):
            results = list(source.load(ctx))

        # Should get: 1 valid row (alice) + 1 quarantined row (bob's csv.Error)
        # carol should NOT appear — processing stops after csv.Error
        assert len(results) == 2
        assert not results[0].is_quarantined
        assert results[0].row["name"] == "alice"
        assert results[1].is_quarantined is True
        assert results[1].quarantine_error is not None
        assert "corrupted parser" in results[1].quarantine_error.lower()

    def test_skip_rows_line_numbers_are_accurate(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Line numbers in error messages should be accurate when skip_rows > 0.

        Regression test for P2 bug where line numbers were off by skip_rows amount.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        # Line 1: comment to skip
        # Line 2: header
        # Line 3: valid row
        # Line 4: malformed row (extra field)
        # Line 5: valid row
        csv_file.write_text("# This is a comment\nid,name\n1,alice\n2,bob,extra\n3,carol\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 1,  # Skip the comment line
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))

        # Should get 3 rows: 2 valid + 1 quarantined
        assert len(results) == 3

        # First row valid (line 3 in file)
        assert not results[0].is_quarantined

        # Second row quarantined (line 4 in file)
        assert results[1].is_quarantined is True
        quarantined_row = results[1].row

        # Check that __line_number__ reflects actual file position (line 4, not line 3)
        assert quarantined_row["__line_number__"] == 4

        # Error message should also show correct line number
        assert results[1].quarantine_error is not None
        assert "line 4" in results[1].quarantine_error

        # Third row valid (line 5 in file)
        assert not results[2].is_quarantined

    def test_skip_rows_respects_multiline_csv_record_boundaries(self, tmp_path: Path, ctx: PluginContext) -> None:
        """skip_rows should skip full CSV records, not raw lines."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "multiline_skip.csv"
        # Record 1 spans two physical lines due to quoted newline and should be skipped atomically.
        csv_file.write_text('comment,"line1\nline2"\nheader1,header2\n1,2\n')

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 1,
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))

        # Header remains aligned after record-based skip; only one valid data row is produced.
        assert len(results) == 1
        assert results[0].is_quarantined is False
        assert results[0].row == {"header1": "1", "header2": "2"}

    def test_skip_rows_csv_error_in_preamble_quarantines_and_stops(
        self, tmp_path: Path, ctx: PluginContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """csv.Error during skip_rows quarantines and stops processing.

        Regression test: csv.Error during skip means parser state may be
        corrupted (e.g., unmatched quote consumed subsequent lines). Instead
        of silently continuing with potentially corrupted state, the source
        records the error and stops to prevent silent data loss.

        Python 3.13's csv module in non-strict mode is extremely lenient and
        rarely raises csv.Error, so we inject the error via monkeypatch to
        exercise the code path.
        """
        from unittest.mock import patch

        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "preamble.csv"
        csv_file.write_text("preamble\nid,name\n1,alice\n2,bob\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 1,
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        # Wrap csv.reader to inject csv.Error on the first __next__ call (the skip)
        original_csv_reader = csv.reader

        def patched_reader(*args, **kwargs):
            real_reader = original_csv_reader(*args, **kwargs)
            calls = {"count": 0}
            original_next = real_reader.__next__

            class ErrorInjectingReader:
                """Proxy that raises csv.Error on the first next() call."""

                def __iter__(self):
                    return self

                def __next__(self):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        # Simulate parser corruption: error without consuming real row
                        raise csv.Error("injected: unmatched quote in preamble")
                    return original_next()

                @property
                def line_num(self):
                    return real_reader.line_num

            return ErrorInjectingReader()

        with patch("elspeth.plugins.sources.csv_source.csv.reader", side_effect=patched_reader):
            results = list(source.load(ctx))

        # csv.Error during skip now quarantines and stops (no data rows)
        assert len(results) == 1
        assert results[0].is_quarantined is True
        assert results[0].quarantine_error is not None
        assert "skip_rows" in results[0].quarantine_error

    def test_skip_rows_csv_error_on_first_skip_stops_immediately(self, tmp_path: Path, ctx: PluginContext) -> None:
        """csv.Error on the first skip row stops immediately (doesn't try remaining skips)."""
        from unittest.mock import patch

        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "multi_preamble.csv"
        csv_file.write_text("preamble1\npreamble2\nid,value\n10,hello\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 2,
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        original_csv_reader = csv.reader

        def patched_reader(*args, **kwargs):
            real_reader = original_csv_reader(*args, **kwargs)
            calls = {"count": 0}
            original_next = real_reader.__next__

            class ErrorInjectingReader:
                def __iter__(self):
                    return self

                def __next__(self):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise csv.Error(f"injected: preamble row {calls['count']}")
                    return original_next()

                @property
                def line_num(self):
                    return real_reader.line_num

            return ErrorInjectingReader()

        with patch("elspeth.plugins.sources.csv_source.csv.reader", side_effect=patched_reader):
            results = list(source.load(ctx))

        # Stops on first csv.Error, yields quarantine row
        assert len(results) == 1
        assert results[0].is_quarantined is True

    def test_empty_rows_are_skipped(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Empty rows (blank lines) should be skipped without generating errors.

        Regression test for P3 where csv.reader returns [] for blank lines,
        which would cause field-count mismatch errors if not handled.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        # Include blank lines between rows
        csv_file.write_text("id,name\n1,alice\n\n2,bob\n\n\n3,carol\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))

        # Should get only 3 valid rows, blank lines skipped
        assert len(results) == 3

        # All rows should be valid (no quarantined rows from empty lines)
        assert not results[0].is_quarantined
        assert results[0].row == {"id": "1", "name": "alice"}

        assert not results[1].is_quarantined
        assert results[1].row == {"id": "2", "name": "bob"}

        assert not results[2].is_quarantined
        assert results[2].row == {"id": "3", "name": "carol"}

    def test_leading_blank_lines_are_skipped_before_header_discovery(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Leading blank lines should not become a zero-column header."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "leading_blank.csv"
        csv_file.write_text("\nid,name\n1,alice\n\n2,bob\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))

        assert len(results) == 2
        assert [row.row for row in results] == [
            {"id": "1", "name": "alice"},
            {"id": "2", "name": "bob"},
        ]
        assert all(result.is_quarantined is False for result in results)

    def test_skipped_blank_lines_do_not_record_validation_errors(self, tmp_path: Path) -> None:
        """Intentionally skipped blank lines should not inflate validation_errors."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "blank_lines.csv"
        csv_file.write_text("id,name\n1,alice\n\n2,bob\n\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )
        ctx = make_context(node_id="source")

        results = list(source.load(ctx))

        assert len(results) == 2
        assert ctx.landscape.record_validation_error.call_count == 0

    def test_malformed_header_csv_error_quarantined_not_crash(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Header parse csv.Error is quarantined (Tier-3 boundary), not raised."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "bad_header.csv"
        csv_file.write_text("id,verylongheadername\n1,alice\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        old_limit = csv.field_size_limit()
        try:
            csv.field_size_limit(10)
            results = list(source.load(ctx))
        finally:
            csv.field_size_limit(old_limit)

        assert len(results) == 1
        quarantined = results[0]
        assert quarantined.is_quarantined is True
        assert quarantined.quarantine_destination == "quarantine"
        assert quarantined.quarantine_error is not None
        assert "CSV parse error" in quarantined.quarantine_error
        assert "field larger than field limit" in quarantined.quarantine_error
        assert "file_path" in quarantined.row
        assert quarantined.row["__line_number__"] == 1

    def test_malformed_header_csv_error_discard_mode(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Header parse csv.Error respects discard mode (no yielded quarantine row)."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "bad_header_discard.csv"
        csv_file.write_text("id,verylongheadername\n1,alice\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "on_validation_failure": "discard",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        old_limit = csv.field_size_limit()
        try:
            csv.field_size_limit(10)
            results = list(source.load(ctx))
        finally:
            csv.field_size_limit(old_limit)

        assert results == []

    def test_truncated_utf16_decode_error_uses_next_data_row_index(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Decode errors after emitted data rows must not reuse the first row index."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        csv_file.write_bytes("id,name\n1,alice\n2,bob\n".encode("utf-16") + b"\x00")

        source = CSVSource(
            {
                "path": str(csv_file),
                "encoding": "utf-16",
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        rows = list(source.load(ctx))

        assert [row.source_row_index for row in rows] == [0, 1, 2]
        assert rows[2].is_quarantined is True
        assert "CSV decode error" in rows[2].quarantine_error


class TestCSVSourceFieldNormalization:
    """Integration tests for CSV source with field normalization."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        """Create a plugin context with real landscape and source node records."""
        return make_source_context(plugin_name="csv")

    def test_headers_always_normalized(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Field normalization is mandatory — messy headers become identifiers."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "messy.csv"
        csv_file.write_text("User ID,Amount $,Data.Field\n1,100,foo\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
            }
        )

        rows = list(source.load(ctx))
        assert len(rows) == 1
        row = rows[0].row
        assert row == {"user_id": "1", "amount": "100", "data_field": "foo"}

    def test_normalize_with_mapping_overrides(self, tmp_path: Path, ctx: PluginContext) -> None:
        """field_mapping overrides normalized names."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "messy.csv"
        csv_file.write_text("User ID,Amount\n1,100\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
                "field_mapping": {"user_id": "uid"},
            }
        )

        rows = list(source.load(ctx))
        assert len(rows) == 1
        assert rows[0].row == {"uid": "1", "amount": "100"}

    def test_columns_mode_headerless_file(self, tmp_path: Path, ctx: PluginContext) -> None:
        """columns config works with headerless CSV."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "headerless.csv"
        csv_file.write_text("1,alice,100\n2,bob,200\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
                "columns": ["id", "name", "amount"],
            }
        )

        rows = list(source.load(ctx))
        assert len(rows) == 2
        assert rows[0].row == {"id": "1", "name": "alice", "amount": "100"}
        assert rows[1].row == {"id": "2", "name": "bob", "amount": "200"}

    def test_collision_quarantined_at_load(self, tmp_path: Path, ctx: PluginContext) -> None:
        """External header collision is Tier-3 bad data: quarantined at load(), not crashed.

        ``"User ID"`` and ``"user-id"`` both normalize to ``user_id``. The collision is in
        the source's own header bytes (Tier 3), so it is recorded and quarantined per
        on_validation_failure — it does not raise an uncaught ValueError that aborts the run.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "collision.csv"
        csv_file.write_text("User ID,user-id,data\n1,2,3\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
            }
        )

        results = list(source.load(ctx))

        assert len(results) == 1
        assert results[0].is_quarantined is True
        assert results[0].quarantine_error is not None
        assert "collision" in results[0].quarantine_error.lower()

    def test_duplicate_raw_headers_quarantined_at_load(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Duplicate raw headers that normalize to the same value are Tier-3 bad data: quarantined.

        ``"id"`` and ``"ID"`` both normalize to ``id``. Like any malformed external header,
        this is recorded and quarantined, not raised as an uncaught crash.
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "duplicate_raw_headers.csv"
        csv_file.write_text("id,ID,name\n1,2,alice\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
            }
        )

        results = list(source.load(ctx))

        assert len(results) == 1
        assert results[0].is_quarantined is True
        assert results[0].quarantine_error is not None
        assert "collision" in results[0].quarantine_error.lower()

    def test_unicode_unit_number_headers_normalize_at_load(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Common unit headers with superscript number symbols do not crash the source."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "unit_headers.csv"
        csv_file.write_text("Area (m\u00b2),persons/km\u00b2\n12,3\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
            }
        )

        results = list(source.load(ctx))

        assert len(results) == 1
        assert results[0].is_quarantined is False
        assert results[0].row == {"area_m": "12", "persons_km": "3"}
        assert source._field_resolution is not None
        assert source._field_resolution.resolution_mapping == {
            "Area (m\u00b2)": "area_m",
            "persons/km\u00b2": "persons_km",
        }

    def test_field_resolution_stored_for_audit(self, tmp_path: Path, ctx: PluginContext) -> None:
        """field_resolution is stored on source for audit trail."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "messy.csv"
        csv_file.write_text("User ID,Amount\n1,100\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
                "field_mapping": {"user_id": "uid"},
            }
        )

        list(source.load(ctx))

        assert source._field_resolution is not None
        assert source._field_resolution.resolution_mapping == {
            "User ID": "uid",
            "Amount": "amount",
        }
        assert source._field_resolution.normalization_version == "1.0.1"

    # P0 Tests - Added per review board requirements

    def test_empty_csv_file_returns_no_rows(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Empty CSV file returns no rows without error."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "empty.csv"
        csv_file.write_text("")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
            }
        )

        rows = list(source.load(ctx))
        assert len(rows) == 0

    def test_header_only_csv_returns_no_rows(self, tmp_path: Path, ctx: PluginContext) -> None:
        """CSV with only headers returns no rows."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "header_only.csv"
        csv_file.write_text("User ID,Amount\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
            }
        )

        rows = list(source.load(ctx))
        assert len(rows) == 0

    def test_columns_fewer_than_data_quarantines(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Headerless CSV with extra columns quarantines row (Tier-3 trust model)."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "wide.csv"
        csv_file.write_text("1,alice,100,extra\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
                "columns": ["id", "name", "amount"],
            }
        )

        rows = list(source.load(ctx))
        assert len(rows) == 1
        assert rows[0].is_quarantined
        assert rows[0].quarantine_error is not None
        assert "expected 3 fields, got 4" in rows[0].quarantine_error

    def test_columns_more_than_data_quarantines(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Headerless CSV with fewer columns quarantines row (Tier-3 trust model)."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "narrow.csv"
        csv_file.write_text("1,alice\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
                "columns": ["id", "name", "amount"],
            }
        )

        rows = list(source.load(ctx))
        assert len(rows) == 1
        assert rows[0].is_quarantined
        assert rows[0].quarantine_error is not None
        assert "expected 3 fields, got 2" in rows[0].quarantine_error

    def test_audit_trail_contains_resolution_and_version(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Audit trail includes complete field resolution mapping and version."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "audit.csv"
        csv_file.write_text("CaSE Study1 !!!! xx!,Amount $\nfoo,100\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
            }
        )

        list(source.load(ctx))

        assert source._field_resolution is not None
        assert "CaSE Study1 !!!! xx!" in source._field_resolution.resolution_mapping
        assert source._field_resolution.resolution_mapping["CaSE Study1 !!!! xx!"] == "case_study1_xx"
        assert source._field_resolution.resolution_mapping["Amount $"] == "amount"
        assert source._field_resolution.normalization_version == "1.0.1"


class TestCSVSourceSkipRowsAudit:
    """Regression tests for P1: skip_rows silently drops CSV data.

    Bug: P1-2026-02-14-skip-rows-can-silently-drop-all-remaining-csv-data

    Per Three-Tier Trust Model, when skip_rows misconfiguration or malformed
    preamble rows cause data loss, the audit trail must record it. Silent
    empty results are forbidden.
    """

    @pytest.fixture
    def ctx(self) -> PluginContext:
        """Create a plugin context with real landscape and source node records."""
        return make_source_context(plugin_name="csv")

    def test_skip_rows_exceeds_file_records_validation_error(self, tmp_path: Path) -> None:
        """skip_rows > available rows records validation error, not silent empty."""
        from elspeth.plugins.sources.csv_source import CSVSource
        from tests.fixtures.landscape import make_recorder_with_run

        setup = make_recorder_with_run(source_plugin_name="csv")
        ctx = PluginContext(
            run_id=setup.run_id,
            coordination_token=setup.coordination_token,
            node_id=setup.source_node_id,
            config={},
            landscape=setup.factory.plugin_audit_writer(),
        )

        csv_file = tmp_path / "small.csv"
        csv_file.write_text("id,name\n1,alice\n")  # 2 rows total

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 5,  # Way more than available
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))

        # No data rows yielded (file exhausted during skip)
        assert len(results) == 0

        # Validation error recorded in landscape DB via factory's data_flow repo
        errors = setup.factory.data_flow.get_validation_errors_for_run(ctx.run_id)
        assert len(errors) >= 1
        assert "skip_rows" in errors[0].error or "exhausted" in errors[0].error

    def test_skip_rows_equals_file_length_records_validation_error(self, tmp_path: Path) -> None:
        """skip_rows consuming all rows records via landscape."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "exact.csv"
        csv_file.write_text("header1\nrow1\n")  # 2 rows total

        ctx, setup = _make_csv_context_with_audit_recorder()

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 3,  # More than available
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))
        assert len(results) == 0

        # Validation error recorded in landscape
        errors = setup.factory.data_flow.get_validation_errors_for_run(ctx.run_id)
        assert len(errors) == 1
        assert errors[0].schema_mode == "parse"
        assert "skip_rows" in errors[0].error

    def test_skip_rows_csv_error_quarantines_and_stops(self, tmp_path: Path, ctx: PluginContext) -> None:
        """csv.Error during skip_rows yields quarantine and stops processing."""
        from unittest.mock import patch

        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "preamble_error.csv"
        csv_file.write_text("preamble\nid,name\n1,alice\n2,bob\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 1,
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        # Inject csv.Error during skip (simulates corrupted parser state)
        original_csv_reader = csv.reader

        def patched_reader(*args, **kwargs):
            real_reader = original_csv_reader(*args, **kwargs)
            calls = {"count": 0}
            original_next = real_reader.__next__

            class ErrorInjectingReader:
                def __iter__(self):
                    return self

                def __next__(self):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        # Do NOT consume the real row — simulate parser corruption
                        raise csv.Error("injected: unmatched quote corrupted state")
                    return original_next()

                @property
                def line_num(self):
                    return real_reader.line_num

            return ErrorInjectingReader()

        with patch("elspeth.plugins.sources.csv_source.csv.reader", side_effect=patched_reader):
            results = list(source.load(ctx))

        # Should yield exactly 1 quarantined row and STOP (no data rows)
        assert len(results) == 1
        quarantined = results[0]
        assert quarantined.is_quarantined is True
        assert quarantined.quarantine_destination == "quarantine"
        assert quarantined.quarantine_error is not None
        assert "skip_rows" in quarantined.quarantine_error
        assert "csv.Error" in quarantined.quarantine_error or "unmatched" in quarantined.quarantine_error

    def test_skip_rows_csv_error_with_discard_stops_without_yield(self, tmp_path: Path, ctx: PluginContext) -> None:
        """csv.Error during skip_rows with discard mode stops without yielding."""
        from unittest.mock import patch

        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "preamble_error.csv"
        csv_file.write_text("preamble\nid,name\n1,alice\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 1,
                "on_validation_failure": "discard",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        original_csv_reader = csv.reader

        def patched_reader(*args, **kwargs):
            real_reader = original_csv_reader(*args, **kwargs)
            calls = {"count": 0}
            original_next = real_reader.__next__

            class ErrorInjectingReader:
                def __iter__(self):
                    return self

                def __next__(self):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise csv.Error("injected: corrupted state")
                    return original_next()

                @property
                def line_num(self):
                    return real_reader.line_num

            return ErrorInjectingReader()

        with patch("elspeth.plugins.sources.csv_source.csv.reader", side_effect=patched_reader):
            results = list(source.load(ctx))

        # Discard mode: no quarantined rows yielded, but processing stopped
        assert len(results) == 0

    def test_skip_rows_csv_error_records_validation_error(self, tmp_path: Path) -> None:
        """csv.Error during skip_rows records validation error in landscape."""
        from unittest.mock import patch

        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "preamble_error.csv"
        csv_file.write_text("preamble\nid,name\n1,alice\n")

        ctx, setup = _make_csv_context_with_audit_recorder()

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 1,
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        original_csv_reader = csv.reader

        def patched_reader(*args, **kwargs):
            real_reader = original_csv_reader(*args, **kwargs)
            calls = {"count": 0}
            original_next = real_reader.__next__

            class ErrorInjectingReader:
                def __iter__(self):
                    return self

                def __next__(self):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise csv.Error("injected")
                    return original_next()

                @property
                def line_num(self):
                    return real_reader.line_num

            return ErrorInjectingReader()

        with patch("elspeth.plugins.sources.csv_source.csv.reader", side_effect=patched_reader):
            list(source.load(ctx))

        errors = setup.factory.data_flow.get_validation_errors_for_run(ctx.run_id)
        assert len(errors) == 1
        assert errors[0].schema_mode == "parse"
        assert "skip_rows" in errors[0].error

    def test_skip_rows_no_header_after_successful_skip_records_error(self, tmp_path: Path) -> None:
        """File with exactly skip_rows rows (no header left) records validation error."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "no_header.csv"
        # Only 1 row — skip_rows=1 consumes it, no header remains
        csv_file.write_text("preamble line\n")

        ctx, setup = _make_csv_context_with_audit_recorder()

        source = CSVSource(
            {
                "path": str(csv_file),
                "skip_rows": 1,
                "on_validation_failure": "quarantine",
                "schema": DYNAMIC_SCHEMA,
            }
        )

        results = list(source.load(ctx))
        assert len(results) == 0

        # Validation error recorded for missing header after skip
        errors = setup.factory.data_flow.get_validation_errors_for_run(ctx.run_id)
        assert len(errors) == 1
        assert "skip_rows" in errors[0].error or "header" in errors[0].error
        assert errors[0].schema_mode == "parse"


class TestCSVSourceQuarantineErrorRedaction:
    """Quarantine error text must not echo Tier-3 input values (elspeth-a300402c58)."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_source_context(plugin_name="csv")

    def test_validation_error_text_excludes_input_value(self, tmp_path: Path, ctx: PluginContext) -> None:
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "data.csv"
        csv_file.write_text("id\nSECRET-abc123\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "fixed", "fields": ["id: int"]},
                "on_validation_failure": "quarantine",
            }
        )
        rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert rows[0].quarantine_error is not None
        assert "SECRET-abc123" not in rows[0].quarantine_error, "quarantine_error must not echo the offending input value"
        assert "id" in rows[0].quarantine_error, "field loc must survive for triage"
        assert rows[0].row == {"id": "SECRET-abc123"}


class TestDeclaredFieldReachability:
    """Config-time rejection of declared names no row can carry (elspeth-3664e213c4).

    CSV headers are normalized to lowercase Python identifiers at the source
    boundary, but declared schema names are used verbatim. A declared name that
    no normalized header, ``columns`` entry, or ``field_mapping`` value can ever
    produce used to silently discard 100% of rows (required fields) or crash
    contract inference with ``Duplicate original_name`` (optional fields). Such
    a declaration is now rejected when the config is built.
    """

    MIXED_CASE_CSV = "TicketID,CustomerName,Priority,Summary\nT-1,Alice,high,Broken\nT-2,Bob,low,Slow\n"

    @pytest.fixture
    def ctx(self) -> PluginContext:
        """Create a plugin context with real landscape and source node records."""
        return make_source_context(plugin_name="csv")

    def _write_csv(self, tmp_path: Path) -> Path:
        csv_file = tmp_path / "tickets.csv"
        csv_file.write_text(self.MIXED_CASE_CSV)
        return csv_file

    @staticmethod
    def _structured_fields(*names: str) -> list[dict[str, str]]:
        return [{"name": name, "field_type": "str"} for name in names]

    def test_mixed_case_declared_names_rejected_at_config_time(self, tmp_path: Path) -> None:
        """Raw header names declared verbatim can never match normalized row keys -> rejected.

        This replaces the former silent outcome where the config was accepted
        and every row failed ``model_validate`` with ``Field required``.
        """
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="can never appear") as exc_info:
            CSVSource(
                {
                    "path": str(self._write_csv(tmp_path)),
                    "schema": {
                        "mode": "flexible",
                        "fields": self._structured_fields("TicketID", "CustomerName", "Priority", "Summary"),
                    },
                    "on_validation_failure": "discard",
                }
            )

        message = str(exc_info.value)
        assert "'TicketID'" in message
        assert "'ticketid'" in message, "rejection must name the reachable normalized form"
        assert "field_mapping" in message, "rejection must name the preserve-original remedy"

    def test_case_matched_declared_names_accepted_and_yield_rows(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Control for the rejection test: same file, same structured spec form,
        normalized names -> accepted and every row validates.

        The pair pins the discriminator as case-match against the normalized
        header — not the field-spec form (structured vs bare string).
        """
        from elspeth.plugins.sources.csv_source import CSVSource

        source = CSVSource(
            {
                "path": str(self._write_csv(tmp_path)),
                "schema": {
                    "mode": "flexible",
                    "fields": self._structured_fields("ticketid", "customername", "priority", "summary"),
                },
                "on_validation_failure": "discard",
            }
        )
        rows = list(source.load(ctx))

        assert len(rows) == 2
        assert all(not row.is_quarantined for row in rows)
        assert rows[0].row == {"ticketid": "T-1", "customername": "Alice", "priority": "high", "summary": "Broken"}

    def test_mixed_case_declared_names_with_field_mapping_accepted(self, tmp_path: Path, ctx: PluginContext) -> None:
        """field_mapping values bypass normalization, so mapped originals stay declarable."""
        from elspeth.plugins.sources.csv_source import CSVSource

        source = CSVSource(
            {
                "path": str(self._write_csv(tmp_path)),
                "schema": {
                    "mode": "flexible",
                    "fields": self._structured_fields("TicketID", "CustomerName", "Priority", "Summary"),
                },
                "on_validation_failure": "discard",
                "field_mapping": {
                    "ticketid": "TicketID",
                    "customername": "CustomerName",
                    "priority": "Priority",
                    "summary": "Summary",
                },
            }
        )
        rows = list(source.load(ctx))

        assert len(rows) == 2
        assert all(not row.is_quarantined for row in rows)
        assert rows[0].row == {"TicketID": "T-1", "CustomerName": "Alice", "Priority": "high", "Summary": "Broken"}

    def test_headerless_columns_mixed_case_accepted(self, tmp_path: Path, ctx: PluginContext) -> None:
        """Headerless ``columns`` entries are used as-is (never normalized), so a
        declared name matching a column is reachable regardless of case."""
        from elspeth.plugins.sources.csv_source import CSVSource

        csv_file = tmp_path / "headerless.csv"
        csv_file.write_text("T-1\nT-2\n")

        source = CSVSource(
            {
                "path": str(csv_file),
                "schema": {"mode": "fixed", "fields": self._structured_fields("TicketID")},
                "on_validation_failure": "discard",
                "columns": ["TicketID"],
            }
        )
        rows = list(source.load(ctx))

        assert [row.row for row in rows] == [{"TicketID": "T-1"}, {"TicketID": "T-2"}]

    def test_headerless_columns_mismatched_declared_name_rejected(self, tmp_path: Path) -> None:
        """Headerless mode has exactly computable final names — a declared name
        absent from the resolved columns is rejected."""
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="can never appear"):
            CSVSource(
                {
                    "path": str(tmp_path / "headerless.csv"),
                    "schema": {"mode": "fixed", "fields": self._structured_fields("TicketID")},
                    "on_validation_failure": "discard",
                    "columns": ["ticketid"],
                }
            )

    def test_declared_name_renamed_away_by_field_mapping_rejected(self, tmp_path: Path) -> None:
        """A declared name that IS a field_mapping key is renamed on every row
        that could carry it, so it can never survive to validation."""
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="can never appear") as exc_info:
            CSVSource(
                {
                    "path": str(tmp_path / "tickets.csv"),
                    "schema": {"mode": "flexible", "fields": self._structured_fields("ticketid")},
                    "on_validation_failure": "discard",
                    "field_mapping": {"ticketid": "TicketID"},
                }
            )

        message = str(exc_info.value)
        assert "renames" in message
        assert "'TicketID'" in message, "rejection must name the reachable mapped form"

    def test_optional_mixed_case_declared_fields_rejected(self, tmp_path: Path) -> None:
        """Optional unreachable fields used to pass pydantic (defaulted to None)
        and then crash contract inference on the production CLI path with
        ``ValueError: Duplicate original_name``. Config-time rejection closes
        that path: the run never starts."""
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="can never appear"):
            CSVSource(
                {
                    "path": str(self._write_csv(tmp_path)),
                    "schema": {"mode": "flexible", "fields": ["TicketID: str?", "CustomerName: str?"]},
                    "on_validation_failure": "discard",
                }
            )

    @pytest.mark.parametrize("contract_key", ["guaranteed_fields", "required_fields"])
    def test_observed_contract_fields_mixed_case_rejected(self, tmp_path: Path, contract_key: str) -> None:
        """Observed schemas carry contracts through guaranteed_fields/required_fields
        without declared fields; unreachable names there are the same false
        build-time guarantee and are rejected identically."""
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.sources.csv_source import CSVSource

        with pytest.raises(PluginConfigError, match="can never appear"):
            CSVSource(
                {
                    "path": str(self._write_csv(tmp_path)),
                    "schema": {"mode": "observed", contract_key: ["TicketID"]},
                    "on_validation_failure": "discard",
                }
            )


class TestCSVSourceInferenceWidthCap:
    """Observed/flexible CSV inference holds at most 1024 columns.

    Width is a file-level property, so the source refuses at header read,
    before any row is yielded, with a message that names the cap and the
    way through (``mode: fixed`` declaring every column).
    """

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_source_context(plugin_name="csv")

    @staticmethod
    def _write_wide_csv(tmp_path: Path, width: int, *, short_first_row: bool = False) -> Path:
        csv_file = tmp_path / f"wide{width}.csv"
        lines = [",".join(f"c{i}" for i in range(width))]
        if short_first_row:
            lines.append("short,row")
        lines.append(",".join(str(i) for i in range(width)))
        csv_file.write_text("\n".join(lines) + "\n")
        return csv_file

    def test_observed_1024_columns_load(self, tmp_path: Path, ctx: PluginContext) -> None:
        from elspeth.plugins.sources.csv_source import CSVSource

        source = CSVSource(
            {
                "path": str(self._write_wide_csv(tmp_path, 1024)),
                "schema": DYNAMIC_SCHEMA,
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is False
        assert len(rows[0].row) == 1024

    @pytest.mark.parametrize(
        "schema",
        [DYNAMIC_SCHEMA, {"mode": "flexible", "fields": ["c0: str"]}],
        ids=["observed", "flexible"],
    )
    def test_1025_columns_refused_at_header_read_before_any_row(
        self, tmp_path: Path, ctx: PluginContext, schema: dict[str, object]
    ) -> None:
        from elspeth.contracts.contract_builder import ContractFieldLimitExceeded
        from elspeth.plugins.sources.csv_source import CSVSource

        source = CSVSource(
            {
                "path": str(self._write_wide_csv(tmp_path, 1025, short_first_row=True)),
                "schema": schema,
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        rows = source.load(ctx)

        with pytest.raises(ContractFieldLimitExceeded) as exc_info:
            next(rows)

        message = str(exc_info.value)
        assert message == (
            "CSV header has 1025 fields; observed and flexible schemas infer at most 1024. "
            "Declare the schema with mode: fixed and list every one of the 1025 fields "
            "(a fixed schema rejects undeclared fields), or remove fields before ingest."
        )
        assert "c1024" not in message

    def test_fixed_schema_declaring_every_column_loads_1025_columns(self, tmp_path: Path, ctx: PluginContext) -> None:
        from elspeth.plugins.sources.csv_source import CSVSource

        source = CSVSource(
            {
                "path": str(self._write_wide_csv(tmp_path, 1025)),
                "schema": {"mode": "fixed", "fields": [f"c{i}: str" for i in range(1025)]},
                "on_validation_failure": QUARANTINE_SINK,
            }
        )
        rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is False
        assert len(rows[0].row) == 1025
