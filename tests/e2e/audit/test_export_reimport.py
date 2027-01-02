# tests/e2e/audit/test_export_reimport.py
"""E2E tests verifying export/reimport roundtrip for audit data.

The LandscapeExporter produces a flat sequence of records suitable for
compliance review. These tests verify the exported data is complete
and consistent with direct database queries.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.types import NodeID
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.exporter import LandscapeExporter
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from tests.fixtures.base_classes import as_sink, as_source, as_transform, create_observed_contract
from tests.fixtures.landscape import SourceErrors, claim_test_work_item, make_factory
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.plugins import CollectSink, PassTransform

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_pipeline(
    tmp_path: Path,
    source_data: list[dict[str, Any]],
    transforms: list[Any] | None = None,
    *,
    seed_errors: bool = False,
) -> tuple[str, LandscapeDB, FilesystemPayloadStore, CollectSink]:
    """Run a linear pipeline and return (run_id, db, payload_store, sink)."""
    db = LandscapeDB(f"sqlite:///{tmp_path}/audit.db")
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")

    tx = transforms if transforms is not None else [PassTransform()]
    source, tx_list, sinks, graph = build_linear_pipeline(source_data, transforms=tx)
    sink = sinks["default"]

    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(t) for t in tx_list],
        sinks={"default": as_sink(sink)},
    )

    orchestrator = Orchestrator(db)
    with pytest.MonkeyPatch.context() as patch:
        if seed_errors:
            initialize = orchestrator._initialize_database_phase

            def initialize_with_export_evidence(*args, **kwargs):
                factory, run, authority = initialize(*args, **kwargs)
                complete = factory.run_lifecycle.complete_run

                def complete_with_export_evidence(*complete_args, **complete_kwargs):
                    nodes = factory.data_flow.get_nodes(run.run_id)
                    source_node = next(node for node in nodes if node.node_type.value == "source")
                    transform_node = next(node for node in nodes if node.node_type.value == "transform")
                    SourceErrors(factory.data_flow).record(
                        coordination_token=authority,
                        node_id=source_node.node_id,
                        row_data={"id": "bad_source_row"},
                        error="missing required field",
                        schema_mode="fixed",
                        destination="quarantine",
                    )
                    data = {"id": "bad_transform_row"}
                    row, token = factory.data_flow.create_row_with_token(
                        coordination_token=authority,
                        source_node_id=source_node.node_id,
                        row_index=len(source_data),
                        source_row_index=len(source_data),
                        ingest_sequence=len(source_data),
                        data=data,
                    )
                    # Publish the seeded row through the managed scheduler before verifying its live claim.
                    assert row.ingest_sequence is not None
                    step_index = graph.get_node_step_map()[NodeID(transform_node.node_id)]
                    claimed = factory.scheduler.enqueue_ready_claimed(
                        member_token=authority.membership,
                        token_id=token.token_id,
                        row_id=row.row_id,
                        node_id=transform_node.node_id,
                        step_index=step_index,
                        ingest_sequence=row.ingest_sequence,
                        row_payload_json=factory.scheduler.serialize_row_payload(PipelineRow(data, create_observed_contract(data))),
                        lease_owner=authority.worker_id,
                        lease_seconds=300,
                        lineage_path=token.lineage_path,
                    )
                    item = claim_test_work_item(
                        factory,
                        member_token=authority.membership,
                        token_id=token.token_id,
                        node_id=transform_node.node_id,
                        step_index=step_index,
                    )
                    assert item.work_item_id == claimed.work_item_id
                    error_details = {"reason": "test_error", "message": "boom"}
                    factory.data_flow.record_transform_error(
                        ref=TokenRef(token_id=token.token_id, run_id=run.run_id),
                        member_token=authority.membership,
                        work_item=item,
                        transform_id=transform_node.node_id,
                        row_data=data,
                        error_details=error_details,
                        destination="discard",
                    )
                    # A discarded transform error terminalizes its token, as the
                    # engine does, before the item closes: a run is never
                    # stamped successful over a token with no outcome (QR-4).
                    factory.data_flow.record_token_outcome(
                        TokenRef(token_id=token.token_id, run_id=run.run_id),
                        TerminalOutcome.FAILURE,
                        TerminalPath.QUARANTINED_AT_SOURCE,
                        member_token=authority.membership,
                        work_item=item,
                        error_hash=compute_error_hash(str(error_details)),
                    )
                    factory.scheduler.mark_terminal(
                        member_token=authority.membership, work_item_id=item.work_item_id, expected_lease_owner=authority.worker_id
                    )
                    return complete(*complete_args, **complete_kwargs)

                patch.setattr(factory.run_lifecycle, "complete_run", complete_with_export_evidence)
                return factory, run, authority

            patch.setattr(orchestrator, "_initialize_database_phase", initialize_with_export_evidence)
        result = orchestrator.run(config, graph=graph, payload_store=payload_store)
    assert result.status == RunStatus.COMPLETED
    return result.run_id, db, payload_store, sink


# ---------------------------------------------------------------------------
# TestExportReimport
# ---------------------------------------------------------------------------


class TestExportReimport:
    """Verify export produces complete, consistent audit records."""

    def test_export_produces_all_record_types(self, tmp_path: Path) -> None:
        """Run a pipeline, export via LandscapeExporter.export_run(),
        verify records include run, node, edge, row, token types.
        """
        source_data = [
            {"id": "row_1", "value": 10},
            {"id": "row_2", "value": 20},
        ]
        run_id, db, _payload_store, _sink = _run_pipeline(tmp_path, source_data)

        exporter = LandscapeExporter(db, compartment_id="test-compartment")
        records = list(exporter.export_run(run_id))

        record_types = {r["record_type"] for r in records}

        # Core record types that must always be present
        assert "run" in record_types, "Missing 'run' record type"
        assert "node" in record_types, "Missing 'node' record type"
        assert "edge" in record_types, "Missing 'edge' record type"
        assert "row" in record_types, "Missing 'row' record type"
        assert "token" in record_types, "Missing 'token' record type"

        db.close()

    def test_export_grouped_separates_record_types(self, tmp_path: Path) -> None:
        """Use export_run_grouped() and verify each group has correct fields."""
        source_data = [{"id": "row_1", "value": 100}]
        run_id, db, _payload_store, _sink = _run_pipeline(tmp_path, source_data)

        exporter = LandscapeExporter(db, compartment_id="test-compartment")
        grouped = exporter.export_run_grouped(run_id)

        # Verify grouping structure
        assert isinstance(grouped, dict)
        assert "run" in grouped
        assert "node" in grouped
        assert "row" in grouped
        assert "token" in grouped

        # Verify run group has exactly 1 record with required fields
        run_records = grouped["run"]
        assert len(run_records) == 1
        run_record = run_records[0]
        assert run_record["run_id"] == run_id
        assert run_record["status"] == "completed"
        assert "started_at" in run_record
        assert "completed_at" in run_record

        # Verify node records have required fields
        for node_record in grouped["node"]:
            assert "node_id" in node_record
            assert "plugin_name" in node_record
            assert "node_type" in node_record
            assert "source_file_hash" in node_record
            assert node_record["run_id"] == run_id

        # Verify row records have required fields
        for row_record in grouped["row"]:
            assert "row_id" in row_record
            assert "row_index" in row_record
            assert "source_data_hash" in row_record
            assert row_record["run_id"] == run_id

        # Verify token records have required fields
        for token_record in grouped["token"]:
            assert "token_id" in token_record
            assert "row_id" in token_record
            assert token_record["run_id"] == run_id

        db.close()

    def test_export_data_matches_direct_queries(self, tmp_path: Path) -> None:
        """Export a run, compare record counts with direct SQL queries."""
        source_data = [{"id": f"row_{i}", "value": i * 10} for i in range(5)]
        run_id, db, _payload_store, _sink = _run_pipeline(tmp_path, source_data, seed_errors=True)

        # Get counts from direct repository queries
        factory = make_factory(db)
        direct_rows = factory.query.get_rows(run_id)
        direct_nodes = factory.data_flow.get_nodes(run_id)
        direct_edges = factory.data_flow.get_edges(run_id)
        direct_tokens = factory.query.get_all_tokens_for_run(run_id)
        direct_validation_errors = factory.data_flow.get_validation_errors_for_run(run_id)
        direct_transform_errors = factory.data_flow.get_transform_errors_for_run(run_id)
        assert len(direct_validation_errors) == 1
        assert len(direct_transform_errors) == 1

        # Get counts from export
        exporter = LandscapeExporter(db, compartment_id="test-compartment")
        grouped = exporter.export_run_grouped(run_id)

        # Compare counts
        assert len(grouped.get("run", [])) == 1, "Should have exactly 1 run record"

        assert len(grouped.get("row", [])) == len(direct_rows), (
            f"Export row count ({len(grouped.get('row', []))}) != direct query count ({len(direct_rows)})"
        )

        assert len(grouped.get("node", [])) == len(direct_nodes), (
            f"Export node count ({len(grouped.get('node', []))}) != direct query count ({len(direct_nodes)})"
        )

        assert len(grouped.get("edge", [])) == len(direct_edges), (
            f"Export edge count ({len(grouped.get('edge', []))}) != direct query count ({len(direct_edges)})"
        )

        assert len(grouped.get("token", [])) == len(direct_tokens), (
            f"Export token count ({len(grouped.get('token', []))}) != direct query count ({len(direct_tokens)})"
        )

        assert len(grouped.get("validation_error", [])) == len(direct_validation_errors), (
            f"Export validation_error count ({len(grouped.get('validation_error', []))}) "
            f"!= direct query count ({len(direct_validation_errors)})"
        )

        assert len(grouped.get("transform_error", [])) == len(direct_transform_errors), (
            f"Export transform_error count ({len(grouped.get('transform_error', []))}) "
            f"!= direct query count ({len(direct_transform_errors)})"
        )

        # Verify run_id consistency across all exported records
        for record_type, records in grouped.items():
            for record in records:
                if "run_id" in record:
                    assert record["run_id"] == run_id, f"Record type '{record_type}' has wrong run_id: {record['run_id']}"

        db.close()
