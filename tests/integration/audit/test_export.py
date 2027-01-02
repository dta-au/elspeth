# tests/integration/audit/test_export.py
"""Integration tests for landscape audit export functionality.

Note: Uses JSON format for audit export because audit records are heterogeneous
(different record types have different fields). The CSV sink requires homogeneous
records with consistent field names. For CSV export, use separate files per
record type (now implemented as multi-file export).

Migrated from tests/integration/test_landscape_export.py
"""

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.contracts import NodeStateStatus, NodeType, RoutingMode, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.schema import SchemaConfig
from tests.fixtures.landscape import leader_coordination_token

# Dynamic schema for tests that don't care about specific fields
DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})

runner = CliRunner()


def _audit_export_config(*, signed: bool) -> dict[str, object]:
    """Return the complete explicit audit-export policy required by production."""
    return {
        "enabled": True,
        "sink": "audit_export",
        "format": "json",
        "signing_mode": "hmac_sha256" if signed else "unsigned",
        "signer_key_id": "integration-test-key-v1" if signed else "UNSIGNED",
        "signing_secret_ref": "ELSPETH_SIGNING_KEY" if signed else None,
        "signer_rotation_policy": "multi_version",
        "compartment_id": "test-compartment",
        "total_record_limit": 10_000,
        "total_byte_limit": 10_000_000,
        "chunk_limit": 100,
        "per_chunk_record_limit": 1_000,
        "per_chunk_byte_limit": 1_000_000,
        "spool_root": ".elspeth/audit-export-spool",
        "content_store": {
            "content_store_id": "integration-test-store-v1",
            "namespace": "audit-export",
            "root": ".elspeth/audit-export-content-store/integration-tests",
            "policy_version": "audit-store-policy-v1",
            "retention_days": 365,
            "durability": "fsync",
        },
    }


def _read_audit_records(path: Path) -> list[dict[str, object]]:
    """Read the canonical newline-framed records and final manifest."""
    return [json.loads(line) for line in path.read_text().splitlines() if line]


class TestLandscapeExport:
    """End-to-end tests for landscape export to sink."""

    @pytest.fixture
    def export_settings_yaml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Create settings file with export enabled using JSON sink.

        Uses JSON sink because audit records have heterogeneous schemas
        (run, node, row, token records have different fields).
        """
        monkeypatch.chdir(tmp_path)

        # Create input CSV
        input_csv = tmp_path / "input.csv"
        input_csv.write_text("id,name,value\n1,Alice,100\n2,Bob,200\n")

        output_csv = tmp_path / "output.csv"
        audit_json = tmp_path / "audit_export.json"
        db_path = tmp_path / "audit.db"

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
                        "path": str(output_csv.with_suffix(".json")),
                        "schema": {"mode": "observed"},
                        "format": "jsonl",
                    },
                },
                "audit_export": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(audit_json),
                        "schema": {"mode": "observed"},
                    },
                },
            },
            "landscape": {
                "url": f"sqlite:///{db_path}",
                "export": _audit_export_config(signed=False),
            },
        }

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(yaml.dump(config))
        return settings_file

    def test_run_with_export_creates_audit_file(self, export_settings_yaml: Path, tmp_path: Path) -> None:
        """Running pipeline with export enabled should create audit JSON."""
        from elspeth.cli import app

        # Run pipeline with --execute flag
        result = runner.invoke(app, ["run", "-s", str(export_settings_yaml), "--execute"])
        assert result.exit_code == 0, f"CLI failed: {result.stdout}"
        assert "completed" in result.stdout.lower()

        # Check audit export was created
        audit_json = tmp_path / "audit_export.json"
        assert audit_json.exists(), "Audit export file was not created"

        # Read and verify the canonical newline-framed JSON records.
        records = _read_audit_records(audit_json)
        assert len(records) > 0, "Export should contain records"

        # Check for expected structure
        record_types = {r["record_type"] for r in records}
        assert "run" in record_types, "Missing run record"
        assert "row" in record_types, "Missing row records"

    def test_cli_signed_export_includes_deployment_auth_history(
        self, export_settings_yaml: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.cli import app
        from elspeth.core.landscape.database import LandscapeDB
        from tests.unit.core.landscape.test_auth_event_export import _event

        config = yaml.safe_load(export_settings_yaml.read_text())
        config["landscape"]["export"] = _audit_export_config(signed=True)
        config["landscape"]["export"]["auth_events"] = "deployment_snapshot"
        export_settings_yaml.write_text(yaml.safe_dump(config))
        monkeypatch.setenv("ELSPETH_SIGNING_KEY", "controlled-export-test-signing-key")
        with LandscapeDB.from_url(config["landscape"]["url"]) as db:
            _event(db, "prior-role-grant")
        result = runner.invoke(app, ["run", "-s", str(export_settings_yaml), "--execute"])
        assert result.exit_code == 0, result.output
        records = _read_audit_records(tmp_path / "audit_export.json")
        events = [record for record in records if record["record_type"] == "auth_event"]
        assert [record["event_id"] for record in events] == ["prior-role-grant"]
        coverage = next(record for record in records if record["record_type"] == "auth_event_coverage")
        assert coverage["policy"] == "deployment_snapshot"
        assert coverage["selected_count"] == 1
        assert all("signature" in record for record in records)

    def test_export_contains_all_record_types(self, export_settings_yaml: Path, tmp_path: Path) -> None:
        """Export should contain run, node, row, token, and node_state records."""
        from elspeth.cli import app

        result = runner.invoke(app, ["run", "-s", str(export_settings_yaml), "--execute"])
        assert result.exit_code == 0, f"CLI failed: {result.stdout}"

        # Read audit JSON
        audit_json = tmp_path / "audit_export.json"
        records = _read_audit_records(audit_json)

        # Extract record types
        record_types = {r["record_type"] for r in records}

        # Must have core record types
        assert "run" in record_types, "Missing 'run' record type"
        assert "node" in record_types, "Missing 'node' record type"
        assert "row" in record_types, "Missing 'row' record type"
        assert "token" in record_types, "Missing 'token' record type"

    def test_export_run_record_has_required_fields(self, export_settings_yaml: Path, tmp_path: Path) -> None:
        """Run record should have run_id, status, and timestamps."""
        from elspeth.cli import app

        result = runner.invoke(app, ["run", "-s", str(export_settings_yaml), "--execute"])
        assert result.exit_code == 0, f"CLI failed: {result.stdout}"

        # Find run record
        audit_json = tmp_path / "audit_export.json"
        records = _read_audit_records(audit_json)
        run_records = [r for r in records if r["record_type"] == "run"]

        assert len(run_records) == 1, "Should have exactly one run record"
        run_record = run_records[0]

        # Check required fields
        assert "run_id" in run_record, "Missing run_id"
        assert "status" in run_record, "Missing status"
        assert run_record["status"] == "completed", "Status should be completed"

    @pytest.fixture
    def export_disabled_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Create settings file with export disabled.

        NOTE: When export is disabled, we don't define an audit_export sink.
        If export is disabled but the sink is still defined, graph validation
        will fail because the sink is unreachable (nothing routes to it).
        """
        # Mirror ``export_settings_yaml``: run from tmp_path so CWD-relative
        # config defaults (payload_store.base_path -> .elspeth/payloads) land
        # in the temp tree instead of the checkout.
        monkeypatch.chdir(tmp_path)

        input_csv = tmp_path / "input.csv"
        input_csv.write_text("id,name\n1,Test\n")

        output_csv = tmp_path / "output.csv"
        audit_json = tmp_path / "audit_export.json"
        db_path = tmp_path / "audit.db"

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
                        "path": str(output_csv.with_suffix(".json")),
                        "schema": {"mode": "observed"},
                        "format": "jsonl",
                    },
                },
                # NOTE: No audit_export sink - export is disabled
            },
            "landscape": {
                "url": f"sqlite:///{db_path}",
                "export": {
                    "enabled": False,  # Export disabled
                    # No sink specified when disabled
                },
            },
        }

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(yaml.dump(config))

        # Create path marker for test assertion (file should NOT exist after run)
        # Store path in fixture for test to verify
        (tmp_path / "_audit_json_path.txt").write_text(str(audit_json))

        return settings_file

    def test_export_disabled_does_not_create_file(self, export_disabled_settings: Path, tmp_path: Path) -> None:
        """When export is disabled, audit file should not be created."""
        from elspeth.cli import app

        result = runner.invoke(app, ["run", "-s", str(export_disabled_settings), "--execute"])
        assert result.exit_code == 0, f"CLI failed: {result.stdout}"

        # Audit export should NOT be created
        audit_json = tmp_path / "audit_export.json"
        assert not audit_json.exists(), "Audit file should not exist when export disabled"


class TestSignedExportDeterminism:
    """Integration tests for signed export determinism.

    These tests verify that signed exports produce identical signatures
    when run with the same data and signing key. This is critical for
    audit integrity - if signatures aren't deterministic, verification
    becomes impossible.
    """

    def test_signed_export_produces_identical_final_hash(self, tmp_path: Path) -> None:
        """Two exports of the same run should produce identical final_hash.

        This is the critical determinism test: same data + same key = same hash.
        If this fails, the ORDER BY fixes in recorder.py are broken.

        We run ONE pipeline, then export the audit trail TWICE via the exporter
        directly (not via CLI, which creates new runs each time).
        """
        from elspeth.core.landscape.exporter import LandscapeExporter
        from tests.fixtures.landscape import make_factory, make_landscape_db

        db = make_landscape_db()
        factory = make_factory(db)

        # Create a run with multiple records of each type
        run = factory.run_lifecycle.begin_run(config={"test": True}, canonical_version="v1")
        authority = leader_coordination_token(factory, run.run_id)

        # Multiple nodes
        for i in range(3):
            factory.data_flow.register_node(
                coordination_token=authority,
                node_id=f"node_{i}",
                plugin_name="test",
                node_type=NodeType.TRANSFORM,
                plugin_version="1.0.0",
                config={"index": i},
                schema_config=DYNAMIC_SCHEMA,
            )

        # Multiple edges
        for i in range(2):
            factory.data_flow.register_edge(
                coordination_token=authority,
                from_node_id=f"node_{i}",
                to_node_id=f"node_{i + 1}",
                label="continue",
                mode=RoutingMode.MOVE,
            )

        # Multiple rows with tokens
        for i in range(3):
            _row, token = factory.data_flow.create_row_with_token(
                coordination_token=authority,
                source_node_id="node_0",
                row_index=i,
                data={"value": i * 10},
                source_row_index=i,
                ingest_sequence=i,
            )
            state = factory.execution.begin_node_state(
                token_id=token.token_id,
                node_id="node_0",
                member_token=authority.membership,
                step_index=0,
                input_data={"x": i},
            )
            factory.execution.complete_node_state(
                state.state_id,
                member_token=authority.membership,
                status=NodeStateStatus.COMPLETED,
                output_data={"result": i * 20},
                duration_ms=5.0,
            )
            # Every token of a successful run carries its outcome (QR-4).
            factory.data_flow.record_token_outcome_leader(
                TokenRef(token_id=token.token_id, run_id=run.run_id),
                TerminalOutcome.SUCCESS,
                TerminalPath.DEFAULT_FLOW,
                coordination_token=authority,
                sink_name="default",
            )

        factory.run_lifecycle.complete_run(status=RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, run.run_id))

        # Export the SAME run twice with signing
        signing_key = b"test-determinism-key-12345"
        exporter = LandscapeExporter(
            db, signing_key=signing_key, signer_key_id="integration-test-key-v1", compartment_id="test-compartment"
        )

        final_hashes = []
        for _ in range(2):
            records = list(exporter.export_run(run.run_id, sign=True))
            manifest = next(r for r in records if r["record_type"] == "manifest")
            final_hashes.append(manifest["final_hash"])

        # Both exports must produce the same final hash
        assert final_hashes[0] == final_hashes[1], f"Non-deterministic export! Hash 1: {final_hashes[0]}, Hash 2: {final_hashes[1]}"

    def test_signed_export_all_records_have_signatures(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """All exported records should have HMAC signatures when signing enabled."""
        from elspeth.cli import app

        monkeypatch.chdir(tmp_path)

        input_csv = tmp_path / "input.csv"
        input_csv.write_text("id,value\n1,100\n")

        output_csv = tmp_path / "output.csv"
        audit_json = tmp_path / "audit.json"
        db_path = tmp_path / "audit.db"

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
                        "path": str(output_csv.with_suffix(".json")),
                        "schema": {"mode": "observed"},
                        "format": "jsonl",
                    },
                },
                "audit_export": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {
                        "path": str(audit_json),
                        "schema": {"mode": "observed"},
                    },
                },
            },
            "landscape": {
                "url": f"sqlite:///{db_path}",
                "export": _audit_export_config(signed=True),
            },
        }

        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(yaml.dump(config))

        result = runner.invoke(
            app,
            ["run", "-s", str(settings_file), "--execute"],
            env={"ELSPETH_SIGNING_KEY": "test-key"},
        )
        assert result.exit_code == 0, f"CLI failed: {result.stdout}"

        records = _read_audit_records(audit_json)

        from elspeth.core.audit_export_verifier import MappingAuditExportVerificationKeyResolver, verify_audit_export

        assert [json.loads(line) for line in output_csv.with_suffix(".json").read_text().splitlines()] == [{"id": "1", "value": "100"}]
        operations = [r for r in records if r["record_type"] == "operation"]
        writes = [op for op in operations if op["operation_type"] == "sink_write" and op["sink_effect_id"]]
        assert writes and all(op["occurrence_index"] is None for op in writes)
        assert any(op["operation_type"] == "source_load" and op["occurrence_index"] == 0 for op in operations)
        resolver = MappingAuditExportVerificationKeyResolver({"integration-test-key-v1": b"test-key"})
        assert verify_audit_export(audit_json, key_resolver=resolver).authenticated

        # Every record must have a signature
        for record in records:
            assert "signature" in record, f"Missing signature: {record.get('record_type')}"
            assert len(record["signature"]) == 64, "Signature should be 64-char hex (SHA256)"

    def test_different_signing_keys_produce_different_hashes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Different signing keys should produce different final hashes.

        This verifies the signature actually depends on the key, not just the data.
        """
        from elspeth.cli import app

        monkeypatch.chdir(tmp_path)

        input_csv = tmp_path / "input.csv"
        input_csv.write_text("id,value\n1,42\n")

        keys = ["key-alpha-12345", "key-beta-67890"]
        final_hashes = []

        for i, key in enumerate(keys):
            output_csv = tmp_path / f"output_{i}.csv"
            audit_json = tmp_path / f"audit_{i}.json"
            db_path = tmp_path / f"audit_{i}.db"

            config = {
                # Each Landscape database owns its own managed payload directory.
                "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / f"payloads_{i}")},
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
                            "path": str(output_csv.with_suffix(".json")),
                            "schema": {"mode": "observed"},
                            "format": "jsonl",
                        },
                    },
                    "audit_export": {
                        "plugin": "json",
                        "on_write_failure": "discard",
                        "options": {
                            "path": str(audit_json),
                            "schema": {"mode": "observed"},
                        },
                    },
                },
                "landscape": {
                    "url": f"sqlite:///{db_path}",
                    "export": _audit_export_config(signed=True),
                },
            }

            settings_file = tmp_path / f"settings_{i}.yaml"
            settings_file.write_text(yaml.dump(config))

            result = runner.invoke(
                app,
                ["run", "-s", str(settings_file), "--execute"],
                env={"ELSPETH_SIGNING_KEY": key},
            )
            assert result.exit_code == 0, f"Run with key {i} failed: {result.stdout}"

            records = _read_audit_records(audit_json)
            manifest = next(r for r in records if r["record_type"] == "manifest")
            final_hashes.append(manifest["final_hash"])

        # Different keys must produce different hashes
        assert final_hashes[0] != final_hashes[1], "Different keys produced same hash - signature not key-dependent!"
