# tests/unit/core/landscape/repository_integration/test_recorder_row_data.py
"""Tests for RecorderFactory query.get_row_data() with explicit states."""

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from tests.fixtures.landscape import leader_coordination_token, register_test_node
from tests.fixtures.retention import RetentionLandscape, enrolled_landscape

from elspeth.contracts.audit import Row
from elspeth.contracts.enums import NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.row_data import RowDataResult, RowDataState
from elspeth.core.landscape.data_flow import tokens
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore


@pytest.fixture
def deployment(tmp_path: Path) -> Iterator[RetentionLandscape]:
    with enrolled_landscape(tmp_path) as landscape:
        yield landscape


def _publish_row(deployment: RetentionLandscape) -> Row:
    run = deployment.start("run")
    ref = run.row(0, {"field": "value", "number": 42})
    run.finish()
    (row,) = run.factory.query.get_rows(run.leader.run_id)
    assert row.source_data_ref == ref
    return row


def _read(deployment: RetentionLandscape, row: Row) -> RowDataResult:
    reader = DiagnosticPayloadStore(deployment.db, deployment.store.base_path, run_id=row.run_id)
    return RecorderFactory.read_only(deployment.db, payload_store=reader).query.get_row_data(row.row_id)


class TestGetRowDataExplicitStates:
    """Tests for get_row_data() returning RowDataResult."""

    def test_row_not_found(self, deployment: RetentionLandscape) -> None:
        """Returns ROW_NOT_FOUND when row doesn't exist."""
        run = deployment.start("run")
        result = run.factory.query.get_row_data("nonexistent-row")

        assert isinstance(result, RowDataResult)
        assert result.state == RowDataState.ROW_NOT_FOUND
        assert result.data is None

    def test_never_stored(self) -> None:
        """Without a store at write time the row has no payload reference."""
        with LandscapeDB.in_memory() as db:
            factory = RecorderFactory(db, payload_store=None)
            run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
            register_test_node(factory.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="csv_source")
            row, _ = factory.data_flow.create_row_with_token(
                "source",
                0,
                {"name": "test"},
                source_row_index=0,
                ingest_sequence=0,
                coordination_token=leader_coordination_token(factory, run.run_id),
            )
            assert row.source_data_ref is None
            result = factory.query.get_row_data(row.row_id)

        assert result.state == RowDataState.NEVER_STORED
        assert result.data is None

    def test_store_not_configured(self, deployment: RetentionLandscape) -> None:
        """A stored row needs a configured reader on the same database."""
        row = _publish_row(deployment)
        assert _read(deployment, row).state == RowDataState.AVAILABLE
        factory_no_store = RecorderFactory(deployment.db, payload_store=None)
        result = factory_no_store.query.get_row_data(row.row_id)

        assert result.state == RowDataState.STORE_NOT_CONFIGURED
        assert result.data is None

    def test_purged(self, deployment: RetentionLandscape) -> None:
        """The managed reader reports PURGED after retention removes the payload."""
        row = _publish_row(deployment)
        assert _read(deployment, row).state == RowDataState.AVAILABLE
        deployment.age(row.run_id, timedelta(days=40))
        purge = deployment.purge(30)
        assert purge.complete and purge.physical_removals == 1
        assert row.source_data_ref is not None and not deployment.store.exists(row.source_data_ref)
        result = _read(deployment, row)

        assert result.state == RowDataState.PURGED
        assert result.data is None

    def test_available(self, deployment: RetentionLandscape) -> None:
        """Returns AVAILABLE with data when payload exists."""
        result = _read(deployment, _publish_row(deployment))

        assert result.state == RowDataState.AVAILABLE
        assert result.data == {"field": "value", "number": 42}


def _publish_malformed(deployment: RetentionLandscape, monkeypatch: pytest.MonkeyPatch, text: str) -> Row:
    """Inject a serializer fault before hashing the bytes, leaving publication and retrieval real."""
    with monkeypatch.context() as patch:
        patch.setattr(tokens, "canonical_json", lambda data: text)
        row = _publish_row(deployment)
    reader = DiagnosticPayloadStore(deployment.db, deployment.store.base_path, run_id=row.run_id)
    assert row.source_data_ref is not None and reader.retrieve(row.source_data_ref) == text.encode("utf-8")
    return row


class TestGetRowDataTier1Corruption:
    """The reader must report corruption with row context."""

    def test_integrity_error_propagates(self, deployment: RetentionLandscape) -> None:
        row = _publish_row(deployment)
        ref = row.source_data_ref
        assert ref is not None
        payload_path = deployment.store.base_path / ref[:2] / ref
        payload_path.write_bytes(b"corrupted data that won't match hash")

        with pytest.raises(AuditIntegrityError, match=f"Payload integrity check failed for row {row.row_id}"):
            _read(deployment, row)

    def test_missing_live_payload_is_not_a_purge(self, deployment: RetentionLandscape) -> None:
        row = _publish_row(deployment)
        assert row.source_data_ref is not None
        (deployment.store.base_path / row.source_data_ref[:2] / row.source_data_ref).unlink()

        with pytest.raises(AuditIntegrityError, match=f"Payload integrity check failed for row {row.row_id}"):
            _read(deployment, row)

    def test_invalid_json_propagates(self, deployment: RetentionLandscape, monkeypatch: pytest.MonkeyPatch) -> None:
        row = _publish_malformed(deployment, monkeypatch, "this is not valid JSON {")

        with pytest.raises(AuditIntegrityError, match=f"Corrupt payload for row {row.row_id}") as caught:
            _read(deployment, row)
        assert isinstance(caught.value.__cause__, json.JSONDecodeError)

    def test_non_object_json_raises_audit_integrity_error(self, deployment: RetentionLandscape, monkeypatch: pytest.MonkeyPatch) -> None:
        row = _publish_malformed(deployment, monkeypatch, json.dumps([1, 2, 3]))

        with pytest.raises(AuditIntegrityError, match="expected JSON object, got list"):
            _read(deployment, row)
