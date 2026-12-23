# tests/unit/engine/test_processor_pipeline_row.py
"""Tests for RowProcessor with PipelineRow support (Task 6)."""

from unittest.mock import MagicMock

import pytest

from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.types import NodeID
from elspeth.core.dag.group_bindings import GroupBindingRegistry
from elspeth.engine.processor import DAGTraversalContext
from elspeth.engine.spans import SpanFactory
from elspeth.testing import make_field, make_source_row
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run


def _make_contract() -> SchemaContract:
    """Create a minimal schema contract for testing."""
    return SchemaContract(
        fields=(
            make_field(
                "amount",
                python_type=int,
                original_name="'Amount'",
                required=True,
                source="declared",
            ),
        ),
        mode="OBSERVED",
        locked=True,
    )


def _make_mock_factory() -> MagicMock:
    """Create a real RecorderFactory with spies on row/token writes."""
    setup = make_recorder_with_run(
        run_id="run_001",
        source_node_id="source_001",
        source_plugin_name="test-source",
    )
    factory = setup.factory
    factory.data_flow.create_token = MagicMock(wraps=factory.data_flow.create_token)  # type: ignore[method-assign]
    factory.data_flow.create_row_with_token = MagicMock(wraps=factory.data_flow.create_row_with_token)  # type: ignore[method-assign]
    factory.data_flow.insert_row_with_token_on = MagicMock(wraps=factory.data_flow.insert_row_with_token_on)
    return factory  # type: ignore[return-value]


def _make_mock_span_factory() -> SpanFactory:
    """Create a real SpanFactory with no tracer — all spans are no-ops."""
    return SpanFactory()


def _empty_traversal(source_node_id: str = "source_001") -> DAGTraversalContext:
    source_node = NodeID(source_node_id)
    return DAGTraversalContext(
        node_step_map={source_node: 0},
        node_to_plugin={},
        node_to_next={source_node: None},
        coalesce_node_map={},
    )


class TestRowProcessorPipelineRow:
    """Tests for RowProcessor.process_row() with SourceRow."""

    def test_constructor_allows_missing_source_plugin_when_traversal_omits_source(self) -> None:
        """Traversal metadata excludes source nodes, so source_plugin may remain None."""
        from elspeth.engine.processor import RowProcessor

        factory = _make_mock_factory()
        span_factory = _make_mock_span_factory()

        processor = RowProcessor(
            execution=factory.execution,
            data_flow=factory.data_flow,
            span_factory=span_factory,
            run_id="run_001",
            source_node_id=NodeID("source_001"),
            source_on_success="default",
            source_plugin=None,
            group_bindings=GroupBindingRegistry(bindings=()),
            traversal=_empty_traversal(),
            scheduler=factory.scheduler,
            coordination_token=leader_coordination_token(factory, "run_001"),
            check_coordination_latch=None,
            stop_cause=None,
        )

        assert processor._source_plugin is None

    def test_process_row_accepts_source_row(self) -> None:
        """process_row should accept SourceRow and pass it to create_initial_token."""
        from elspeth.engine.processor import RowProcessor

        contract = _make_contract()
        factory = _make_mock_factory()
        span_factory = _make_mock_span_factory()

        processor = RowProcessor(
            execution=factory.execution,
            data_flow=factory.data_flow,
            span_factory=span_factory,
            run_id="run_001",
            source_node_id=NodeID("source_001"),
            source_on_success="default",
            source_plugin=None,
            group_bindings=GroupBindingRegistry(bindings=()),
            traversal=_empty_traversal(),
            scheduler=factory.scheduler,
            coordination_token=leader_coordination_token(factory, "run_001"),
            check_coordination_latch=None,
            stop_cause=None,
        )

        source_row = make_source_row({"amount": 100}, contract=contract)
        ctx = make_context(
            coordination_token=leader_coordination_token(factory, "run_001"), run_id="run_001", landscape=factory.plugin_audit_writer()
        )

        # No transforms - token should be created and completed immediately
        processor.process_row(
            row_index=0,
            source_row=source_row,
            transforms=[],
            ctx=ctx,
            source_row_index=0,
            ingest_sequence=0,
        )

        # Should have created a row and token atomically via data_flow repository
        factory.data_flow.insert_row_with_token_on.assert_called_once()

    def test_process_row_creates_pipeline_row(self) -> None:
        """process_row should create token with PipelineRow containing contract."""
        from elspeth.engine.processor import RowProcessor

        contract = _make_contract()
        factory = _make_mock_factory()
        span_factory = _make_mock_span_factory()

        processor = RowProcessor(
            execution=factory.execution,
            data_flow=factory.data_flow,
            span_factory=span_factory,
            run_id="run_001",
            source_node_id=NodeID("source_001"),
            source_on_success="default",
            group_bindings=GroupBindingRegistry(bindings=()),
            traversal=_empty_traversal(),
            scheduler=factory.scheduler,
            coordination_token=leader_coordination_token(factory, "run_001"),
            check_coordination_latch=None,
            stop_cause=None,
        )

        source_row = make_source_row({"amount": 100}, contract=contract)
        ctx = make_context(
            coordination_token=leader_coordination_token(factory, "run_001"), run_id="run_001", landscape=factory.plugin_audit_writer()
        )

        results = processor.process_row(
            row_index=0,
            source_row=source_row,
            transforms=[],
            ctx=ctx,
            source_row_index=0,
            ingest_sequence=0,
        )

        # Single-token no-transform path should produce exactly one terminal result.
        assert len(results) == 1
        [result] = results
        assert isinstance(result.token.row_data, PipelineRow)
        assert result.token.row_data["amount"] == 100
        assert result.token.row_data.contract is contract

    def test_source_row_requires_contract_before_processing(self) -> None:
        """A non-quarantined source row rejects a missing contract at construction."""
        from elspeth.contracts import SourceRow

        with pytest.raises(ValueError, match="Valid SourceRow must have a contract"):
            SourceRow(row={"amount": 100}, is_quarantined=False, contract=None, source_row_index=0)
