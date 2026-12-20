# tests/e2e/audit/test_purge_integrity.py
"""E2E tests verifying payload purge does not break audit integrity.

ELSPETH design: Hashes survive payload deletion -- integrity is
always verifiable even after payloads are purged for storage.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import RunStatus
from elspeth.contracts.row_data import RowDataState
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.lineage import explain
from elspeth.core.landscape.schema import PayloadPermitState
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.plugins import PassTransform
from tests.fixtures.retention import RetentionLandscape, enrolled_landscape


@pytest.fixture
def deployment(tmp_path: Path) -> Iterator[RetentionLandscape]:
    with enrolled_landscape(tmp_path) as landscape:
        yield landscape


def _run_pipeline(deployment: RetentionLandscape, source_data: list[dict[str, Any]]) -> str:
    """Run a linear pipeline with a passthrough transform."""
    source, tx_list, sinks, graph = build_linear_pipeline(source_data, transforms=[PassTransform()])
    sink = sinks["default"]

    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(t) for t in tx_list],
        sinks={"default": as_sink(sink)},
    )

    orchestrator = Orchestrator(deployment.db)
    result = orchestrator.run(config, graph=graph, payload_store=deployment.store)
    assert result.status == RunStatus.COMPLETED
    return result.run_id


def _purge_all(deployment: RetentionLandscape, run_id: str) -> None:
    deployment.age(run_id, timedelta(seconds=1))
    result = deployment.purge(0)
    assert result.complete
    assert result.physical_removals > 0
    assert {receipt.candidate.holder.holder_id for batch in result.batches for receipt in batch.retirements} == {run_id}


# ---------------------------------------------------------------------------
# TestPurgeIntegrity
# ---------------------------------------------------------------------------


class TestPurgeIntegrity:
    """Verify payload purge preserves audit integrity."""

    def test_purge_preserves_all_hashes(self, deployment: RetentionLandscape) -> None:
        """Run 5 rows, purge all payloads, verify every row's hash is still
        present in the database.
        """
        source_data = [{"id": f"row_{i}", "value": i * 10} for i in range(5)]
        run_id = _run_pipeline(deployment, source_data)

        factory = RecorderFactory(deployment.db, payload_store=deployment.store)
        rows = factory.query.get_rows(run_id)
        assert len(rows) == 5

        # Capture hashes before purge
        hashes_before = {row.row_id: row.source_data_hash for row in rows}
        for h in hashes_before.values():
            assert h is not None

        # Purge all payloads
        _purge_all(deployment, run_id)

        # Re-query rows and verify hashes are preserved
        rows_after = factory.query.get_rows(run_id)
        assert {row.row_id: row.source_data_hash for row in rows_after} == hashes_before
        for row in rows_after:
            assert row.source_data_ref is not None
            assert not deployment.store.exists(row.source_data_ref)

    def test_purge_marks_rows_as_purged(self, deployment: RetentionLandscape) -> None:
        """Run 3 rows, purge, verify get_row_data() returns PURGED for each."""
        source_data = [{"id": f"row_{i}", "value": i} for i in range(3)]
        run_id = _run_pipeline(deployment, source_data)

        factory = RecorderFactory(deployment.db, payload_store=deployment.store)
        rows = factory.query.get_rows(run_id)
        assert len(rows) == 3

        # Verify data is available before purge
        for row in rows:
            result = factory.query.get_row_data(row.row_id)
            assert result.state == RowDataState.AVAILABLE

        # Purge all payloads
        _purge_all(deployment, run_id)

        # Verify data is now marked as purged
        for row in rows:
            result = factory.query.get_row_data(row.row_id)
            assert result.state == RowDataState.PURGED, f"Row {row.row_id}: expected PURGED, got {result.state}"

    def test_explain_works_after_purge(self, deployment: RetentionLandscape) -> None:
        """Run rows, purge, verify explain() still returns lineage
        with payload_available=False.
        """
        source_data = [{"id": "trace_me", "value": 42}]
        run_id = _run_pipeline(deployment, source_data)

        factory = RecorderFactory(deployment.db, payload_store=deployment.store)
        rows = factory.query.get_rows(run_id)
        assert len(rows) == 1
        row = rows[0]

        # Verify explain works before purge with payload
        lineage_before = explain(factory.query, factory.data_flow, run_id=run_id, row_id=row.row_id)
        assert lineage_before is not None
        assert lineage_before.source_row.payload_available is True

        # Purge all payloads
        _purge_all(deployment, run_id)

        # Verify explain still works after purge
        lineage_after = explain(factory.query, factory.data_flow, run_id=run_id, row_id=row.row_id)
        assert lineage_after is not None, "explain() must work after purge"
        assert lineage_after.source_row is not None
        assert lineage_after.source_row.payload_available is False
        assert lineage_after.source_row.source_data is None

        # Node states should still be intact
        assert len(lineage_after.node_states) > 0
        # Hash should be preserved
        assert lineage_after.source_row.source_data_hash == row.source_data_hash

    def test_partial_purge_preserves_rows_shared_with_a_recent_run(self, deployment: RetentionLandscape) -> None:
        """A second owner keeps the last three rows readable after the first run expires."""
        source_data = [{"id": f"row_{i}", "value": i * 100} for i in range(5)]
        run_id = _run_pipeline(deployment, source_data)
        recent = _run_pipeline(deployment, source_data[2:])
        deployment.age(run_id, timedelta(days=40))

        factory = RecorderFactory(deployment.db, payload_store=deployment.store)
        rows = factory.query.get_rows(run_id)
        assert len(rows) == 5
        recent_rows = factory.query.get_rows(recent)
        assert len(recent_rows) == 3
        assert [row.source_data_ref for row in recent_rows] == [row.source_data_ref for row in rows[2:]]
        refs = {row.source_data_ref for row in rows}
        assert None not in refs and len(refs) == 5
        result = deployment.purge(30)
        assert result.complete
        assert {receipt.candidate.holder.holder_id for batch in result.batches for receipt in batch.retirements} == {run_id}
        removed = [
            outcome.issuance.reservation.member.sha256
            for batch in result.batches
            for outcome in batch.dispositions
            if outcome.state is PayloadPermitState.REMOVED and outcome.issuance.reservation.member.sha256 in refs
        ]
        assert len(removed) == 2
        assert set(removed) == {row.source_data_ref for row in rows[:2]}

        # Verify first 2 rows are purged
        for row in rows[:2]:
            assert factory.query.get_row_data(row.row_id).state == RowDataState.PURGED

        # Verify last 3 rows still have payload available
        for row in [*rows[2:], *recent_rows]:
            assert factory.query.get_row_data(row.row_id).state == RowDataState.AVAILABLE
