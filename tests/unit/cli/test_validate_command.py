"""Tests for elspeth validate command."""

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app

runner = CliRunner()


@pytest.mark.parametrize("args", [["validate"], ["run", "--dry-run"], ["run", "--execute"]])
def test_copy_input_requires_one_source(tmp_path: Path, args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "two.yaml"
    options = {"schema": {"mode": "observed"}, "path": str(tmp_path / "in.csv"), "on_validation_failure": "discard"}
    source = {"plugin": "csv", "on_success": "out", "options": options}
    output = {
        "plugin": "json",
        "on_write_failure": "discard",
        "options": {"path": str(tmp_path / "out.json"), "schema": {"mode": "observed"}},
    }
    sources = {"first": source, "second": {**source, "options": {**options, "snapshot_for_resume": True}}}
    path.write_text(yaml.safe_dump({"sources": sources, "sinks": {"out": output}}))
    result = runner.invoke(app, [*args, "--settings", str(path)], env={"COLUMNS": "160"})
    assert result.exit_code == 1, result.output
    assert "Keep a copy of the input works with one input only. Take the switch off, or use one input." in result.output, result.output


class TestValidateCommand:
    """Tests for validate command with new config format."""

    @pytest.fixture
    def valid_config(self, tmp_path: Path) -> Path:
        """Create a valid pipeline config using new schema."""
        config = {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "output",
                    "options": {
                        "path": "/data/input.csv",
                        "on_validation_failure": "quarantine",
                        "schema": {"mode": "observed"},
                    },
                }
            },
            "sinks": {
                "output": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": "/data/output.json",
                        "schema": {"mode": "observed"},
                    },
                },
            },
        }
        config_file = tmp_path / "valid.yaml"
        config_file.write_text(yaml.dump(config))
        return config_file

    @pytest.fixture
    def invalid_yaml(self, tmp_path: Path) -> Path:
        """Create invalid YAML file."""
        config_file = tmp_path / "invalid.yaml"
        config_file.write_text("datasource:\n  plugin: csv\n  options: [invalid")
        return config_file

    @pytest.fixture
    def missing_datasource_config(self, tmp_path: Path) -> Path:
        """Create config missing required datasource."""
        config = {
            "sinks": {
                "output": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": "/data/output.json",
                        "schema": {"mode": "observed"},
                    },
                },
            },
        }
        config_file = tmp_path / "missing_datasource.yaml"
        config_file.write_text(yaml.dump(config))
        return config_file

    @pytest.fixture
    def invalid_output_sink_config(self, tmp_path: Path) -> Path:
        """Create config with invalid source on_success sink reference."""
        config = {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "nonexistent",  # References non-existent sink
                    "options": {
                        "path": "/data/input.csv",
                        "on_validation_failure": "quarantine",
                        "schema": {"mode": "observed"},
                    },
                }
            },
            "sinks": {
                "output": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": "/data/output.json",
                        "schema": {"mode": "observed"},
                    },
                },
            },
        }
        config_file = tmp_path / "invalid_output_sink.yaml"
        config_file.write_text(yaml.dump(config))
        return config_file

    def test_validate_valid_config(self, valid_config: Path) -> None:
        """Valid config passes validation."""
        result = runner.invoke(app, ["validate", "-s", str(valid_config)])
        assert result.exit_code == 0
        # Use exact phrase to avoid matching "invalid"
        assert "pipeline configuration valid" in result.stdout.lower(), (
            f"Expected 'Pipeline configuration valid' in output, got: {result.stdout}"
        )

    @pytest.mark.parametrize(
        ("serialization_version", "expected_exit"),
        [(None, 0), ("audit-export-v4", 0), ("audit-export-v2", 1), ("audit-export-v3", 1), ("audit-export-v5", 1)],
    )
    def test_validate_export_enabled_post_run_sink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, serialization_version: str | None, expected_exit: int
    ) -> None:
        """Export config must be executable, without adding its sink to the graph."""
        # The export spool/content-store roots are code-owned and CWD-relative
        # by contract (absolute paths are rejected), so run from tmp_path to
        # keep .elspeth/audit-export-* out of the checkout.
        monkeypatch.chdir(tmp_path)

        input_csv = tmp_path / "input.csv"
        input_csv.write_text("id,name\n1,Alice\n")

        config = {
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "output",
                    "options": {
                        "path": str(input_csv),
                        "on_validation_failure": "discard",
                        "schema": {"mode": "observed"},
                    },
                }
            },
            "sinks": {
                "output": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "output.json"),
                        "schema": {"mode": "observed"},
                        "format": "jsonl",
                    },
                },
                "audit_export": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "audit_export.json"),
                        "schema": {"mode": "observed"},
                    },
                },
            },
            "landscape": {
                "url": f"sqlite:///{tmp_path / 'audit.db'}",
                "export": {
                    "enabled": True,
                    "compartment_id": "test-compartment",
                    "sink": "audit_export",
                    "format": "json",
                    "signing_mode": "unsigned",
                    "total_record_limit": 10_000,
                    "total_byte_limit": 10 * 1024 * 1024,
                    "chunk_limit": 100,
                    "per_chunk_record_limit": 100,
                    "per_chunk_byte_limit": 1024 * 1024,
                    "spool_root": ".elspeth/audit-export-spool/validate-command",
                    "content_store": {
                        "content_store_id": "validate-command-store-v1",
                        "namespace": "audit/export",
                        "root": ".elspeth/audit-export-content-store/validate-command",
                        "policy_version": "v1",
                        "retention_days": 30,
                        "durability": "fsync",
                    },
                },
            },
        }
        if serialization_version is not None:
            config["landscape"]["export"]["serialization_version"] = serialization_version
        config_file = tmp_path / "export_enabled.yaml"
        config_file.write_text(yaml.dump(config))

        result = runner.invoke(app, ["validate", "-s", str(config_file)])

        assert result.exit_code == expected_exit, result.output
        if expected_exit == 0:
            assert "pipeline configuration valid" in result.stdout.lower()
        else:
            assert "serialization_version" in result.output
            assert "audit-export-v4" in result.output
            assert "pipeline configuration valid" not in result.stdout.lower()
            assert not (tmp_path / "audit.db").exists()
            assert not (tmp_path / "output.json").exists()
            assert not (tmp_path / "audit_export.json").exists()

    def test_validate_allows_null_secrets_section(self, tmp_path: Path) -> None:
        """A null secrets section should behave like an omitted section."""
        config = {
            "secrets": None,
            "sources": {
                "primary": {
                    "plugin": "csv",
                    "on_success": "output",
                    "options": {
                        "path": str(tmp_path / "input.csv"),
                        "on_validation_failure": "discard",
                        "schema": {"mode": "observed"},
                    },
                }
            },
            "sinks": {
                "output": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(tmp_path / "output.json"),
                        "schema": {"mode": "observed"},
                        "format": "jsonl",
                    },
                },
            },
        }
        config_file = tmp_path / "null_secrets.yaml"
        config_file.write_text(yaml.dump(config))

        result = runner.invoke(app, ["validate", "-s", str(config_file)])

        assert result.exit_code == 0, result.output
        assert "pipeline configuration valid" in result.stdout.lower()

    def test_validate_file_not_found(self) -> None:
        """Nonexistent file shows error."""
        result = runner.invoke(app, ["validate", "-s", "/nonexistent/file.yaml"])
        assert result.exit_code != 0
        # Use result.output to include stderr
        assert "not found" in result.output.lower()

    def test_validate_invalid_yaml(self, invalid_yaml: Path) -> None:
        """Invalid YAML raises exception (Dynaconf handles parsing)."""
        # Dynaconf raises its own YAML parser error which isn't caught
        # by our ValidationError handler, so this test expects an exception
        result = runner.invoke(app, ["validate", "-s", str(invalid_yaml)])
        # The exception may not produce output - just verify non-zero exit
        assert result.exit_code != 0 or result.exception is not None

    def test_validate_says_once_how_to_supply_a_missing_variable(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ELSPETH_TEST_ABSENT", raising=False)
        config_file = tmp_path / "missing_variable.yaml"
        config_file.write_text('sources: {primary: {plugin: csv, options: {path: "${ELSPETH_TEST_ABSENT}"}}}\n')
        result = runner.invoke(app, ["validate", "--settings", str(config_file)])
        assert result.exit_code == 1
        assert "Missing Environment Variable" in result.output
        # Named in the message, and in the one example with a default.
        assert result.output.count("ELSPETH_TEST_ABSENT") == 2
        assert "Hint:" not in result.output

    def test_validate_missing_datasource(self, missing_datasource_config: Path) -> None:
        """Missing source shows error."""
        result = runner.invoke(app, ["validate", "-s", str(missing_datasource_config)])
        assert result.exit_code != 0
        assert "source" in result.output.lower()

    def test_validate_invalid_output_sink(self, invalid_output_sink_config: Path) -> None:
        """Invalid on_success sink reference shows error."""
        result = runner.invoke(app, ["validate", "-s", str(invalid_output_sink_config)])
        assert result.exit_code != 0
        assert "nonexistent" in result.output.lower() or "on_success" in result.output.lower()


class TestValidateCommandGraphValidation:
    """Validate command validates graph structure."""

    def test_validate_detects_invalid_route(self, tmp_path: Path) -> None:
        """Validate command catches gate routing to nonexistent sink."""
        config_file = tmp_path / "settings.yaml"
        config_file.write_text("""
sources:
  primary:
    plugin: csv
    on_success: my_gate
    options:
      path: /data/input.csv
      on_validation_failure: quarantine
      schema:
        mode: observed

sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: /data/output.csv
      schema:
        mode: fixed
        fields:
          - "data: str"

gates:
  - name: my_gate
    input: my_gate
    condition: "True"
    on_error: discard
    routes:
      "true": nonexistent_sink
      "false": output
""")

        result = runner.invoke(app, ["validate", "-s", str(config_file)])

        assert result.exit_code != 0
        output = result.stdout + (result.stderr or "")
        assert "nonexistent_sink" in output.lower()

    def test_validate_shows_graph_info(self, tmp_path: Path) -> None:
        """Validate command shows graph structure on success."""
        config_file = tmp_path / "settings.yaml"
        config_file.write_text("""
sources:
  primary:
    plugin: csv
    on_success: classifier
    options:
      path: /data/input.csv
      on_validation_failure: quarantine
      schema:
        mode: observed

sinks:
  results:
    plugin: csv
    on_write_failure: discard
    options:
      path: /data/results.csv
      schema:
        mode: fixed
        fields:
          - "data: str"
  flagged:
    plugin: csv
    on_write_failure: discard
    options:
      path: /data/flagged.csv
      schema:
        mode: fixed
        fields:
          - "data: str"

gates:
  - name: classifier
    input: classifier
    condition: "row['suspicious'] == True"
    on_error: discard
    routes:
      "true": flagged
      "false": results
""")

        result = runner.invoke(app, ["validate", "-s", str(config_file)])

        assert result.exit_code == 0

        # Should show graph info with actual node and edge counts
        import re

        output_lower = result.stdout.lower()
        assert "graph:" in output_lower, f"Expected 'Graph:' in output, got: {result.stdout}"

        # Parse node and edge counts from output
        # Format: "Graph: N nodes, M edges"
        match = re.search(r"graph:\s*(\d+)\s+nodes?,\s*(\d+)\s+edges?", output_lower)
        assert match is not None, f"Expected 'Graph: N nodes, M edges' format, got: {result.stdout}"

        node_count = int(match.group(1))
        edge_count = int(match.group(2))

        # For this config: 1 source + 1 gate + 2 sinks = 4 nodes
        # Edges: source→gate, gate→results, gate→flagged = 3 edges
        assert node_count == 4, f"Expected 4 nodes (source+gate+2sinks), got {node_count}"
        assert edge_count == 3, f"Expected 3 edges (source→gate→2sinks), got {edge_count}"


class TestValidateCommandRowUnion:
    """`validate` must build row_union barriers through the production path.

    Regression guard: the production graph-construction sites did not forward
    ``settings.row_unions`` to ``ExecutionGraph.from_plugin_instances``, so a
    valid ``row_unions:`` pipeline was rejected with a fork-branch wiring error
    that blamed the operator's config ("Available row_union branches: []").
    """

    def test_validate_accepts_row_union_pipeline(self, tmp_path: Path) -> None:
        input_path = tmp_path / "input.jsonl"
        input_path.write_text('{"id": 1, "amount": 3}\n{"id": 2, "amount": 5}\n')
        config_file = tmp_path / "settings.yaml"
        config_file.write_text(f"""
sources:
  rows:
    plugin: json
    on_success: routed
    options:
      path: {input_path}
      format: jsonl
      on_validation_failure: discard
      schema:
        mode: observed

gates:
  - name: variant_fork
    input: routed
    condition: "True"
    on_error: discard
    routes:
      'true': fork
      'false': output
    fork_to: [control_branch, treatment_branch]

row_unions:
  - name: variant_union
    branches: [control_branch, treatment_branch]
    on_success: union_out

transforms:
  - name: after_union
    plugin: passthrough
    input: union_out
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed

sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {tmp_path / "out.jsonl"}
      format: jsonl
      schema:
        mode: observed
""")

        result = runner.invoke(app, ["validate", "-s", str(config_file)])

        assert result.exit_code == 0, result.output
        assert "row_union branches: []" not in result.output
