# tests/unit/core/landscape/repository_integration/test_error_persistence.py
"""Integration tests for error event persistence in landscape.

Verifies that validation errors recorded through PluginContext are properly
persisted to the landscape database and queryable. This confirms the
SDA-029 implementation for validation error audit trail.
"""

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import select
from tests.fixtures import landscape
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import claim_test_work_item, ingest_quarantine_row_for_test, leader_coordination_token

from elspeth.contracts.enums import NodeType, RoutingMode
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.lineage import explain
from elspeth.core.landscape.schema import (
    rows_table,
    tokens_table,
    transform_errors_table,
    validation_errors_table,
)

# Shared schema config for tests
DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


class TestValidationErrorPersistence:
    """Verify validation errors are persisted to landscape database."""

    def test_validation_error_persisted_to_database(self, landscape_db: LandscapeDB) -> None:
        """Validation error from source should be queryable in database."""
        # Arrange: Create a run
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={"test": True},
            canonical_version="1.0",
        )
        run_id = run.run_id

        # Register source node to satisfy FK constraint
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
            node_id="source_node",
            sequence=0,
        )

        # Create context with landscape
        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id="source_node",
        )

        # Act: Record a validation error
        error_token = ctx.record_validation_error(
            row={"id": "row-1", "bad_field": "not_an_int"},
            error="Field 'bad_field' expected int, got str\ud800\x00",
            schema_mode="fixed",
            destination="quarantine_sink",
        )

        # Assert: Error is in database
        with landscape_db.connection() as conn:
            result = conn.execute(
                select(validation_errors_table).where(validation_errors_table.c.error_id == error_token.error_id)
            ).fetchone()

        assert result is not None
        assert result.run_id == run_id
        assert result.node_id == "source_node"
        assert result.error == r"Field 'bad_field' expected int, got str\ud800\x00"
        assert result.schema_mode == "fixed"
        assert result.destination == "quarantine_sink"

    def test_validation_error_with_discard_still_recorded(self, landscape_db: LandscapeDB) -> None:
        """Even 'discard' destination records error for audit completeness."""
        # Arrange: Create a run
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={},
            canonical_version="1.0",
        )
        run_id = run.run_id

        # Register source node to satisfy FK constraint
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
            node_id="source_node",
            sequence=0,
        )

        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id="source_node",
        )

        # Act: Record with discard destination
        error_token = ctx.record_validation_error(
            row={"id": "discarded-row"},
            error="Missing required field",
            schema_mode="fixed",
            destination="discard",
        )

        # Assert: Still recorded (audit completeness)
        with landscape_db.connection() as conn:
            result = conn.execute(
                select(validation_errors_table).where(validation_errors_table.c.error_id == error_token.error_id)
            ).fetchone()

        assert result is not None
        assert result.destination == "discard"


class TestTransformErrorPersistence:
    """Verify transform errors are persisted to landscape database."""

    def test_transform_error_persisted_to_database(self, landscape_db: LandscapeDB) -> None:
        """Transform error should be queryable in database."""
        # Arrange: Create a run
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={"test": True},
            canonical_version="1.0",
        )
        run_id = run.run_id

        # Create source node and row/token to satisfy FK constraints
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
            node_id="source_test",
            sequence=0,
        )
        factory.data_flow.create_row_with_token(
            token_id="token-123",
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id="source_test",
            row_index=1,
            data={"id": "test"},
            source_row_index=1,
            ingest_sequence=1,
        )

        # Register transform node to satisfy FK constraint
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="price_calculator",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
            node_id="price_calculator",
            sequence=1,
        )

        # Create context with landscape
        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id="price_calculator",
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run_id).membership,
                token_id="token-123",
                node_id="price_calculator",
            ),
        )

        # Act: Record a transform error
        error_token = ctx.record_transform_error(
            token_id="token-123",
            transform_id="price_calculator",
            row={"quantity": 0, "total": 100},
            error_details={"reason": "validation_failed", "error": "division_by_zero", "field": "quantity"},
            destination="failed_calculations",
        )

        # Assert: Error is in database
        with landscape_db.connection() as conn:
            result = conn.execute(
                select(transform_errors_table).where(transform_errors_table.c.error_id == error_token.error_id)
            ).fetchone()

        assert result is not None
        assert result.run_id == run_id
        assert result.token_id == "token-123"
        assert result.transform_id == "price_calculator"
        assert "division_by_zero" in result.error_details_json
        assert result.destination == "failed_calculations"

    def test_transform_error_with_discard_still_recorded(self, landscape_db: LandscapeDB) -> None:
        """Even 'discard' destination records TransformErrorEvent."""
        # Arrange: Create a run
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={},
            canonical_version="1.0",
        )
        run_id = run.run_id

        # Create source node and row/token to satisfy FK constraints
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
            node_id="source_test",
            sequence=0,
        )
        factory.data_flow.create_row_with_token(
            token_id="token-456",
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id="source_test",
            row_index=1,
            data={"id": "test"},
            source_row_index=1,
            ingest_sequence=1,
        )

        # Register transform node to satisfy FK constraint
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="validator",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
            node_id="validator",
            sequence=1,
        )

        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id="validator",
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run_id).membership,
                token_id="token-456",
                node_id="validator",
            ),
        )

        # Act: Record with discard destination
        error_token = ctx.record_transform_error(
            token_id="token-456",
            transform_id="validator",
            row={"data": "invalid"},
            error_details={"reason": "validation_failed"},
            destination="discard",
        )

        # Assert: Still recorded (audit completeness)
        with landscape_db.connection() as conn:
            result = conn.execute(
                select(transform_errors_table).where(transform_errors_table.c.error_id == error_token.error_id)
            ).fetchone()

        assert result is not None
        assert result.destination == "discard"


class TestErrorEventExplainQuery:
    """Verify explain() includes error events in lineage."""

    def test_explain_includes_validation_errors(self, landscape_db: LandscapeDB) -> None:
        """explain() should return validation errors for queried row."""
        # Arrange: Create run and source node
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={"test": True},
            canonical_version="1.0",
        )
        run_id = run.run_id

        source_node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={"path": "data.csv"},
            sequence=0,
            schema_config=DYNAMIC_SCHEMA,
        )

        # Accepted and quarantined rows have identical content.
        row_data = {"id": "row-42", "value": "not_a_number"}
        _, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id=source_node.node_id,
            row_index=0,
            data=row_data,
            source_row_index=0,
            ingest_sequence=0,
        )

        rejecting = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="json_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            sequence=1,
            schema_config=SchemaConfig.from_dict({"mode": "fixed", "fields": ["id: str", "value: int"]}),
        )
        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id=rejecting.node_id,
        )

        error_token = ctx.record_validation_error(
            row=row_data,
            error="Expected int for 'value'",
            schema_mode="fixed",
            destination="quarantine",
        )

        rejected = ingest_quarantine_row_for_test(
            factory,
            run_id=run_id,
            source_node_id=rejecting.node_id,
            row=row_data,
            error="Expected int for 'value'",
            validation_error_id=error_token.error_id,
            sink_name="quarantine",
            row_index=1,
            ingest_sequence=1,
        ).token
        accepted = explain(query=factory.query, data_flow=factory.data_flow, run_id=run_id, token_id=token.token_id)
        assert accepted is not None and accepted.validation_errors == ()
        lineage = explain(
            query=factory.query,
            data_flow=factory.data_flow,
            run_id=run_id,
            token_id=rejected.token_id,
        )

        # Assert: Lineage includes validation error
        assert lineage is not None
        assert len(lineage.validation_errors) == 1
        assert lineage.validation_errors[0].error_id == error_token.error_id
        assert "Expected int" in lineage.validation_errors[0].error

    def test_explain_includes_validation_errors_for_quarantined_primitive_rows(self, landscape_db: LandscapeDB) -> None:
        """Quarantined primitive rows must retain their validation error in lineage."""
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={"test": True},
            canonical_version="1.0",
        )
        run_id = run.run_id

        source_node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="json_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={"path": "data.jsonl"},
            sequence=0,
            schema_config=DYNAMIC_SCHEMA,
        )

        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id=source_node.node_id,
        )
        error_token = ctx.record_validation_error(
            row=42,
            error="Expected object row, got int",
            schema_mode="parse",
            destination="quarantine_sink",
        )

        quarantine_token = ingest_quarantine_row_for_test(
            factory,
            run_id=run_id,
            source_node_id=source_node.node_id,
            row=42,
            error="Expected object row, got int",
            validation_error_id=error_token.error_id,
        ).token

        lineage = explain(
            query=factory.query,
            data_flow=factory.data_flow,
            run_id=run_id,
            token_id=quarantine_token.token_id,
        )

        assert lineage is not None
        assert [record.error_id for record in lineage.validation_errors] == [error_token.error_id]

    def test_explain_includes_validation_errors_for_sanitized_quarantine_rows(self, landscape_db: LandscapeDB) -> None:
        """Sanitized quarantine payloads must still resolve their original validation error."""
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={"test": True},
            canonical_version="1.0",
        )
        run_id = run.run_id

        source_node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="json_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={"path": "data.jsonl"},
            sequence=0,
            schema_config=DYNAMIC_SCHEMA,
        )

        raw_row = {"value": float("nan")}
        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id=source_node.node_id,
        )
        error_token = ctx.record_validation_error(
            row=raw_row,
            error="Row contains NaN",
            schema_mode="observed",
            destination="quarantine_sink",
        )

        quarantine_token = ingest_quarantine_row_for_test(
            factory,
            run_id=run_id,
            source_node_id=source_node.node_id,
            row=raw_row,
            error="Row contains NaN",
            validation_error_id=error_token.error_id,
        ).token

        lineage = explain(
            query=factory.query,
            data_flow=factory.data_flow,
            run_id=run_id,
            token_id=quarantine_token.token_id,
        )

        assert lineage is not None
        assert [record.error_id for record in lineage.validation_errors] == [error_token.error_id]

    def test_quarantine_link_failure_rolls_back_row_and_token(self, landscape_db: LandscapeDB) -> None:
        """A failed validation-error link must roll back the quarantine row and token."""
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(config={"test": True}, canonical_version="1.0")
        source_node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="json_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            sequence=0,
            schema_config=DYNAMIC_SCHEMA,
        )
        error_id = landscape.SourceErrors(factory.data_flow).record(
            coordination_token=leader_coordination_token(factory, run.run_id),
            node_id=source_node.node_id,
            row_data={"raw": "invalid"},
            error="invalid source row",
            schema_mode="observed",
            destination="quarantine_sink",
        )

        # The graph exists before the injected fault (the DAG builder records
        # it at run start), so the rollback proof covers only the ingest.
        quarantine_sink = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="quarantine_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0.0",
            config={},
            sequence=1,
            schema_config=DYNAMIC_SCHEMA,
        )
        quarantine_edge_id = factory.data_flow.register_edge(
            source_node.node_id,
            quarantine_sink.node_id,
            "__quarantine__",
            RoutingMode.DIVERT,
            coordination_token=leader_coordination_token(factory, run.run_id),
        ).edge_id

        def fail_validation_error_link(
            _conn: object,
            _cursor: object,
            statement: str,
            _parameters: object,
            _context: object,
            _executemany: bool,
        ) -> None:
            if statement.lstrip().upper().startswith("UPDATE VALIDATION_ERRORS"):
                raise RuntimeError("injected validation-error linkage failure")

        sqlalchemy_event.listen(landscape_db.engine, "before_cursor_execute", fail_validation_error_link)
        try:
            with pytest.raises(RuntimeError, match="injected validation-error linkage failure"):
                ingest_quarantine_row_for_test(
                    factory,
                    run_id=run.run_id,
                    source_node_id=source_node.node_id,
                    row={"raw": "invalid"},
                    error="invalid source row",
                    validation_error_id=error_id,
                    quarantine_edge_id=quarantine_edge_id,
                )
        finally:
            sqlalchemy_event.remove(landscape_db.engine, "before_cursor_execute", fail_validation_error_link)

        with landscape_db.connection() as conn:
            rows = conn.execute(select(rows_table.c.row_id).where(rows_table.c.run_id == run.run_id)).all()
            tokens = conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.run_id == run.run_id)).all()
            linked_row_id = conn.execute(
                select(validation_errors_table.c.row_id).where(validation_errors_table.c.error_id == error_id)
            ).scalar_one()

        assert rows == []
        assert tokens == []
        assert linked_row_id is None

    def test_explain_includes_transform_errors(self, landscape_db: LandscapeDB) -> None:
        """explain() should return transform errors for queried token."""
        # Arrange: Create run, source node, and transform node
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={"test": True},
            canonical_version="1.0",
        )
        run_id = run.run_id

        source_node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            sequence=0,
            schema_config=DYNAMIC_SCHEMA,
        )

        transform_node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="divide_transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            config={},
            sequence=1,
            schema_config=DYNAMIC_SCHEMA,
        )

        # Create row and token
        row_data = {"id": "row-99", "divisor": 0}
        _, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id=source_node.node_id,
            row_index=0,
            data=row_data,
            source_row_index=0,
            ingest_sequence=0,
        )

        # Record transform error
        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id=transform_node.node_id,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run_id).membership,
                token_id=token.token_id,
                node_id=transform_node.node_id,
            ),
        )

        error_token = ctx.record_transform_error(
            token_id=token.token_id,
            transform_id=transform_node.node_id,
            row=row_data,
            error_details={"reason": "validation_failed", "error": "division_by_zero"},
            destination="error_sink",
        )

        # Act: Query lineage
        lineage = explain(
            query=factory.query,
            data_flow=factory.data_flow,
            run_id=run_id,
            token_id=token.token_id,
        )

        # Assert: Lineage includes transform error
        assert lineage is not None
        assert len(lineage.transform_errors) == 1
        assert lineage.transform_errors[0].error_id == error_token.error_id
        assert lineage.transform_errors[0].token_id == token.token_id

    def test_explain_returns_empty_tuples_when_no_errors(self, landscape_db: LandscapeDB) -> None:
        """explain() should return empty error tuples for clean rows."""
        # Arrange: Create run, node, row, token (no errors)
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={},
            canonical_version="1.0",
        )
        run_id = run.run_id

        source_node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            sequence=0,
            schema_config=DYNAMIC_SCHEMA,
        )

        _, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id=source_node.node_id,
            row_index=0,
            data={"id": "clean-row", "value": 42},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Act: Query lineage
        lineage = explain(
            query=factory.query,
            data_flow=factory.data_flow,
            run_id=run_id,
            token_id=token.token_id,
        )

        # Assert: No errors
        assert lineage is not None
        assert lineage.validation_errors == ()
        assert lineage.transform_errors == ()

    def test_explain_multiple_errors_for_same_token(self, landscape_db: LandscapeDB) -> None:
        """explain() should return multiple transform errors for same token."""
        # Arrange: Create run with multiple transforms
        factory = RecorderFactory(landscape_db)
        run = factory.run_lifecycle.begin_run(
            config={},
            canonical_version="1.0",
        )
        run_id = run.run_id

        source_node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            sequence=0,
            schema_config=DYNAMIC_SCHEMA,
        )

        transform1 = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="transform1",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            config={},
            sequence=1,
            schema_config=DYNAMIC_SCHEMA,
        )

        transform2 = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="transform2",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            config={},
            sequence=2,
            schema_config=DYNAMIC_SCHEMA,
        )

        row_data = {"id": "multi-error", "value": "bad"}
        _, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id=source_node.node_id,
            row_index=0,
            data=row_data,
            source_row_index=0,
            ingest_sequence=0,
        )

        ctx = make_context(
            run_id=run_id,
            landscape=factory.plugin_audit_writer(),
            coordination_token=leader_coordination_token(factory, run_id),
            node_id=transform1.node_id,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run_id).membership,
                token_id=token.token_id,
                node_id=transform1.node_id,
            ),
        )

        # Record two transform errors for same token
        ctx.record_transform_error(
            token_id=token.token_id,
            transform_id=transform1.node_id,
            row=row_data,
            error_details={"reason": "test_error", "error": "error_1"},
            destination="error_sink",
        )

        ctx.record_transform_error(
            token_id=token.token_id,
            transform_id=transform2.node_id,
            row=row_data,
            error_details={"reason": "test_error", "error": "error_2"},
            destination="error_sink",
        )

        # Act: Query lineage
        lineage = explain(
            query=factory.query,
            data_flow=factory.data_flow,
            run_id=run_id,
            token_id=token.token_id,
        )

        # Assert: Both errors returned
        assert lineage is not None
        assert len(lineage.transform_errors) == 2
