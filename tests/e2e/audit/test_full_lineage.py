# tests/e2e/audit/test_full_lineage.py
"""E2E tests for audit lineage completeness.

Migrated from tests/system/audit_verification/test_lineage_completeness.py.
Uses file-based SQLite, real payload stores, and production assembly path
(ExecutionGraph.from_plugin_instances() via build_linear_pipeline).

Per ELSPETH's guiding principle: "I don't know what happened" is never
an acceptable answer for any output.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import Determinism, NodeStateStatus, PipelineRow, RunStatus
from elspeth.contracts.row_data import RowDataState
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.lineage import explain
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.base_classes import _TestSchema, as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.plugins import CollectSink, PassTransform
from tests.fixtures.retention import RetentionLandscape, enrolled_landscape


class _EnrichTransform(BaseTransform):
    """Transform that adds enrichment fields to the data."""

    name = "enricher"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        enriched = {**row.to_dict(), "enriched": True, "processed_by": self.name}
        return TransformResult.success(
            PipelineRow(enriched, row.contract),
            success_reason={"action": "enrich"},
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def deployment(tmp_path: Path) -> Iterator[RetentionLandscape]:
    with enrolled_landscape(tmp_path) as landscape:
        yield landscape


def _run_pipeline(
    deployment: RetentionLandscape,
    source_data: list[dict[str, Any]],
    transforms: list[Any] | None = None,
) -> tuple[str, RecorderFactory, CollectSink]:
    """Run a linear pipeline and open its audit records for inspection."""
    source, tx_list, sinks, graph = build_linear_pipeline(source_data, transforms=transforms)
    sink = sinks["default"]

    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(t) for t in tx_list],
        sinks={"default": as_sink(sink)},
    )

    orchestrator = Orchestrator(deployment.db)
    result = orchestrator.run(config, graph=graph, payload_store=deployment.store)
    assert result.status == RunStatus.COMPLETED
    return result.run_id, RecorderFactory(deployment.db, payload_store=deployment.store), sink


# ---------------------------------------------------------------------------
# TestLineageCompleteness
# ---------------------------------------------------------------------------


class TestLineageCompleteness:
    """Tests for verifying lineage is complete for all processed rows."""

    def test_simple_pipeline_has_complete_lineage(self, deployment: RetentionLandscape) -> None:
        """Run 3 rows through source->transform->sink.

        Verify all rows completed and sink received all rows.
        """
        source_data = [
            {"id": "row_1", "value": 100},
            {"id": "row_2", "value": 200},
            {"id": "row_3", "value": 300},
        ]
        run_id, factory, sink = _run_pipeline(deployment, source_data, transforms=[PassTransform()])

        # Verify sink received all 3 rows
        assert len(sink.results) == 3

        # Verify all rows are recorded in audit trail
        rows = factory.query.get_rows(run_id)
        assert len(rows) == 3

        # Verify each row has a lineage
        for row in rows:
            lineage = explain(factory.query, factory.data_flow, run_id=run_id, row_id=row.row_id)
            assert lineage is not None, f"Row {row.row_id} has no lineage"
            assert lineage.source_row is not None
            assert len(lineage.node_states) > 0

    def test_multi_transform_pipeline_has_complete_lineage(self, deployment: RetentionLandscape) -> None:
        """Run 2 rows through source->transform1->transform2->sink.

        Verify enrichment happened and all rows completed.
        """
        source_data = [
            {"id": "doc_1", "value": 10},
            {"id": "doc_2", "value": 20},
        ]
        run_id, factory, sink = _run_pipeline(
            deployment,
            source_data,
            transforms=[PassTransform(), _EnrichTransform()],
        )

        # Verify sink received enriched data
        assert len(sink.results) == 2
        for row_data in sink.results:
            assert row_data.get("enriched") is True
            assert row_data.get("processed_by") == "enricher"

        # Verify each row has lineage with at least 2 transform states
        rows = factory.query.get_rows(run_id)
        assert len(rows) == 2

        for row in rows:
            lineage = explain(factory.query, factory.data_flow, run_id=run_id, row_id=row.row_id)
            assert lineage is not None
            assert len(lineage.node_states) >= 2, f"Row {row.row_id} expected >= 2 node_states, got {len(lineage.node_states)}"


# ---------------------------------------------------------------------------
# TestLineageAfterRetention
# ---------------------------------------------------------------------------


class TestLineageAfterRetention:
    """Tests for lineage availability after payload retention purge."""

    def test_lineage_hashes_survive_payload_purge(self, deployment: RetentionLandscape) -> None:
        """Run 1 row, purge payloads, verify hash remains but payload is gone.

        ELSPETH design: Hashes survive payload deletion -- integrity is
        always verifiable even after payloads are purged.
        """
        source_data = [{"id": "row_1", "value": 100}]
        run_id, factory, _sink = _run_pipeline(deployment, source_data, transforms=[PassTransform()])
        rows = factory.query.get_rows(run_id)
        assert len(rows) == 1
        row = rows[0]
        assert row.source_data_ref is not None
        assert row.source_data_hash is not None

        # Verify payload exists before purge
        assert deployment.store.exists(row.source_data_ref)
        before = factory.query.get_row_data(row.row_id)
        assert before.state == RowDataState.AVAILABLE

        deployment.age(run_id, timedelta(seconds=1))
        preview = deployment.preview(0)
        assert (run_id, row.source_data_ref) in {(item.holder.holder_id, item.sha256) for item in preview.retirements}
        assert deployment.store.exists(row.source_data_ref)
        result = deployment.purge(0)
        assert result.complete
        assert result.physical_removals > 0
        assert not deployment.store.exists(row.source_data_ref)

        # Payload should now be purged, but hash remains
        after = factory.query.get_row_data(row.row_id)
        assert after.state == RowDataState.PURGED

        lineage = factory.query.explain_row(run_id, row.row_id)
        assert lineage is not None
        assert lineage.source_data_hash == row.source_data_hash
        assert lineage.payload_available is False
        assert lineage.source_data is None


# ---------------------------------------------------------------------------
# TestExplainQueryFunctionality
# ---------------------------------------------------------------------------


class TestExplainQueryFunctionality:
    """Tests for explain query functionality."""

    def test_explain_returns_source_data(self, deployment: RetentionLandscape) -> None:
        """Run 1 row, use explain() to get lineage, verify source_row data matches."""
        source_data = {"id": "trace_me", "value": 42}
        run_id, factory, _sink = _run_pipeline(deployment, [source_data], transforms=[PassTransform()])
        rows = factory.query.get_rows(run_id)
        assert len(rows) == 1

        row = rows[0]
        lineage = explain(factory.query, factory.data_flow, run_id=run_id, row_id=row.row_id)

        assert lineage is not None, "Explain must return lineage for processed row"
        assert lineage.source_row is not None
        assert lineage.source_row.payload_available is True
        assert lineage.source_row.source_data == source_data

    def test_explain_returns_transform_history(self, deployment: RetentionLandscape) -> None:
        """Run 1 row through 2 transforms, verify explain() returns
        node_states with correct ordering by step_index.
        """
        source_data = [{"id": "history_row", "value": 100}]
        run_id, factory, _sink = _run_pipeline(
            deployment,
            source_data,
            transforms=[PassTransform(), _EnrichTransform()],
        )

        rows = factory.query.get_rows(run_id)
        assert len(rows) == 1

        row = rows[0]
        lineage = explain(factory.query, factory.data_flow, run_id=run_id, row_id=row.row_id)

        assert lineage is not None
        assert len(lineage.node_states) >= 2, f"Expected >= 2 node_states (2 transforms), got {len(lineage.node_states)}"

        # Verify node_states are ordered by step_index
        step_indices = [state.step_index for state in lineage.node_states]
        assert step_indices == sorted(step_indices), f"Node states should be ordered by step_index: {step_indices}"

        # Verify all states completed successfully
        for state in lineage.node_states:
            assert state.status == NodeStateStatus.COMPLETED, f"Node state at step {state.step_index} has status {state.status}"
