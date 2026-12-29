"""Tests for run lifecycle recording (via RecorderFactory).

Tests cover:
- begin_run (creates run, generates ID, stores config hash, settings JSON)
- complete_run (sets status and completed_at)
- get_run (retrieves run by ID, returns None for unknown)
- get_source_schema (retrieves/validates source schema JSON)
- record/get_source_field_resolution (roundtrip, Tier 1 validation)
- update_run_status (intermediate status changes)
- record/get_secret_resolutions (roundtrip)
- list_runs (with status filter)
- set_export_status (COMPLETED clears error, PENDING clears error)
- finalize_run (computes grade + completes)
"""

from __future__ import annotations

import json

import pytest

from elspeth.contracts import ExportStatus, NodeType, RunStatus
from elspeth.contracts.audit import SecretAuditActivity, SecretDeclaration
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.reproducibility import ReproducibilityGrade
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_landscape_db

_DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


def _setup(*, run_id: str = "run-1") -> tuple[LandscapeDB, RecorderFactory]:
    """Create in-memory DB with a run."""
    db = make_landscape_db()
    factory = make_factory(db)
    factory.run_lifecycle.begin_run(config={"key": "value"}, canonical_version="v1", run_id=run_id)
    return db, factory


class TestBeginRun:
    """Tests for begin_run — creates a new run record."""

    def test_returns_run_with_id(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="my-run")
        assert run.run_id == "my-run"

    def test_generates_id_if_not_provided(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        assert run.run_id is not None
        assert len(run.run_id) == 32  # UUID hex

    def test_stores_config_hash(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config={"key": "value"}, canonical_version="v1", run_id="r1")
        assert run.config_hash is not None
        assert len(run.config_hash) > 0

    def test_stores_settings_json(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config={"key": "value"}, canonical_version="v1", run_id="r1")
        settings = json.loads(run.settings_json)
        assert settings == {"key": "value"}

    def test_initial_status_is_running(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        assert run.status == RunStatus.RUNNING

    def test_stores_reproducibility_grade(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(
            config={},
            canonical_version="v1",
            reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE,
        )
        assert run.reproducibility_grade == ReproducibilityGrade.FULL_REPRODUCIBLE


class TestGetRun:
    """Tests for get_run — retrieves run by ID."""

    def test_returns_run(self) -> None:
        _db, factory = _setup()
        run = factory.run_lifecycle.get_run("run-1")
        assert run is not None
        assert run.run_id == "run-1"

    def test_returns_none_for_unknown(self) -> None:
        _db, factory = _setup()
        assert factory.run_lifecycle.get_run("nonexistent") is None


class TestCompleteRun:
    """Tests for complete_run — finalizes a run."""

    def test_sets_completed_status(self) -> None:
        _db, factory = _setup()
        run = factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "run-1"))
        assert run.status == RunStatus.COMPLETED
        assert run.completed_at is not None

    def test_sets_failed_status(self) -> None:
        _db, factory = _setup()
        run = factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-1"))
        assert run.status == RunStatus.FAILED

    def test_stores_reproducibility_grade(self) -> None:
        _db, factory = _setup()
        run = factory.run_lifecycle.complete_run(
            RunStatus.COMPLETED,
            reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert run.reproducibility_grade == ReproducibilityGrade.FULL_REPRODUCIBLE

    def test_rejects_non_terminal_status_running(self) -> None:
        _db, factory = _setup()
        with pytest.raises(AuditIntegrityError, match="terminal status"):
            factory.run_lifecycle.complete_run(RunStatus.RUNNING, coordination_token=leader_coordination_token(factory, "run-1"))

    def test_accepts_interrupted_status(self) -> None:
        _db, factory = _setup()
        run = factory.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=leader_coordination_token(factory, "run-1"))
        assert run.status == RunStatus.INTERRUPTED
        assert run.completed_at is not None

    def test_accepts_completed_status(self) -> None:
        _db, factory = _setup()
        run = factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "run-1"))
        assert run.status == RunStatus.COMPLETED
        assert run.completed_at is not None

    def test_accepts_failed_status(self) -> None:
        _db, factory = _setup()
        run = factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-1"))
        assert run.status == RunStatus.FAILED
        assert run.completed_at is not None


class TestGetSourceSchema:
    """Tests for get_source_schema — retrieves source schema for resume."""

    def test_returns_schema_json(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        schema_json = '{"type": "object", "properties": {"id": {"type": "integer"}}}'
        factory.run_lifecycle.begin_run(
            config={},
            canonical_version="v1",
            run_id="r1",
            source_schema_json=schema_json,
        )
        result = factory.run_lifecycle.get_source_schema("r1")
        assert result == schema_json

    def test_raises_for_unknown_run(self) -> None:
        _db, factory = _setup()
        with pytest.raises(AuditIntegrityError, match="Run nonexistent not found"):
            factory.run_lifecycle.get_source_schema("nonexistent")

    def test_raises_for_missing_schema(self) -> None:
        _db, factory = _setup()
        with pytest.raises(AuditIntegrityError, match="no source schema stored"):
            factory.run_lifecycle.get_source_schema("run-1")


class TestSourceFieldResolution:
    """Tests for record/get_source_field_resolution — header mapping roundtrip."""

    def test_roundtrip(self) -> None:
        _db, factory = _setup()
        mapping = {"Customer ID": "customer_id", "Amount ($)": "amount"}
        factory.run_lifecycle.record_source_field_resolution(
            mapping, normalization_version="v1", coordination_token=leader_coordination_token(factory, "run-1")
        )
        result = factory.run_lifecycle.get_source_field_resolution("run-1")
        assert result == mapping

    def test_returns_none_when_not_recorded(self) -> None:
        _db, factory = _setup()
        result = factory.run_lifecycle.get_source_field_resolution("run-1")
        assert result is None

    def test_raises_for_unknown_run(self) -> None:
        _db, factory = _setup()
        with pytest.raises(AuditIntegrityError, match="not found"):
            factory.run_lifecycle.get_source_field_resolution("nonexistent")


class TestUpdateRunStatus:
    """Tests for update_run_status — intermediate status changes."""

    def test_updates_status(self) -> None:
        _db, factory = _setup()
        factory.run_lifecycle.update_run_status(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-1"))
        run = factory.run_lifecycle.get_run("run-1")
        assert run is not None
        assert run.status == RunStatus.FAILED

    def test_does_not_set_completed_at(self) -> None:
        _db, factory = _setup()
        factory.run_lifecycle.update_run_status(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-1"))
        run = factory.run_lifecycle.get_run("run-1")
        assert run is not None
        assert run.completed_at is None


class TestSecretResolutions:
    """Tests for record/get_secret_resolutions — Key Vault audit records."""

    def test_roundtrip(self) -> None:
        db, factory = _setup()
        from elspeth.core.landscape.secret_use_repository import SecretUseRepository

        secret_uses = SecretUseRepository(db)
        resolution_id = secret_uses.begin(
            SecretAuditActivity(occurrence_id="occ-1", occurrence_kind="run", run_id="run-1"),
            SecretDeclaration(
                env_var_name="API_KEY",
                source="keyvault",
                vault_url="https://vault.example.com",
                secret_name="api-key",
            ),
        )
        secret_uses.settle_success(resolution_id, source="keyvault", fingerprint="a" * 64, resolution_latency_ms=150.0)
        results = factory.run_lifecycle.get_secret_resolutions_for_run("run-1")
        assert len(results) == 1
        assert results[0].env_var_name == "API_KEY"
        assert results[0].fingerprint == "a" * 64
        assert results[0].vault_url == "https://vault.example.com"

    def test_empty_resolutions(self) -> None:
        _db, factory = _setup()
        results = factory.run_lifecycle.get_secret_resolutions_for_run("run-1")
        assert results == []


class TestListRuns:
    """Tests for list_runs — lists runs with optional filter."""

    def test_lists_all_runs(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="r1")
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="r2")
        runs = factory.run_lifecycle.list_runs()
        assert len(runs) == 2

    def test_filter_by_status(self) -> None:
        db = make_landscape_db()
        factory = make_factory(db)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="r1")
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="r2")
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "r1"))
        running = factory.run_lifecycle.list_runs(status=RunStatus.RUNNING)
        assert len(running) == 1
        assert running[0].run_id == "r2"


class TestSetExportStatus:
    """Tests for set_export_status — export status management."""

    def test_sets_completed_status(self) -> None:
        _db, factory = _setup()
        factory.run_lifecycle.set_export_status(
            ExportStatus.COMPLETED, export_format="json", coordination_token=leader_coordination_token(factory, "run-1")
        )
        run = factory.run_lifecycle.get_run("run-1")
        assert run is not None
        assert run.export_status == ExportStatus.COMPLETED
        assert run.exported_at is not None
        assert run.export_format == "json"

    def test_sets_failed_with_error(self) -> None:
        _db, factory = _setup()
        factory.run_lifecycle.set_export_status(
            ExportStatus.FAILED, error="disk full", coordination_token=leader_coordination_token(factory, "run-1")
        )
        run = factory.run_lifecycle.get_run("run-1")
        assert run is not None
        assert run.export_status == ExportStatus.FAILED
        assert run.export_error == "disk full"

    def test_completed_clears_stale_error(self) -> None:
        _db, factory = _setup()
        factory.run_lifecycle.set_export_status(
            ExportStatus.FAILED, error="first attempt failed", coordination_token=leader_coordination_token(factory, "run-1")
        )
        factory.run_lifecycle.set_export_status(ExportStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "run-1"))
        run = factory.run_lifecycle.get_run("run-1")
        assert run is not None
        assert run.export_status == ExportStatus.COMPLETED
        assert run.export_error is None

    def test_pending_clears_stale_error(self) -> None:
        _db, factory = _setup()
        factory.run_lifecycle.set_export_status(
            ExportStatus.FAILED, error="old error", coordination_token=leader_coordination_token(factory, "run-1")
        )
        factory.run_lifecycle.set_export_status(ExportStatus.PENDING, coordination_token=leader_coordination_token(factory, "run-1"))
        run = factory.run_lifecycle.get_run("run-1")
        assert run is not None
        assert run.export_error is None


class TestFinalizeRun:
    """Tests for finalize_run — computes grade + completes."""

    def test_finalize_deterministic_run(self) -> None:
        _db, factory = _setup()
        factory.data_flow.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="n1",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        run = factory.run_lifecycle.finalize_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "run-1"))
        assert run.status == RunStatus.COMPLETED
        assert run.reproducibility_grade == ReproducibilityGrade.FULL_REPRODUCIBLE
        assert run.completed_at is not None
