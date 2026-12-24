# tests/integration/pipeline/test_retry.py
"""Integration tests for retry behavior with audit trail.

End-to-end test proving retry attempts are auditable - each attempt creates
a separate node_state record in the database.

This verifies the full retry audit chain:
1. RetrySettings -> RuntimeRuntimeRetryConfig.from_settings() -> RetryManager
2. Orchestrator creates RetryManager and passes to RowProcessor
3. RowProcessor uses _execute_transform_with_retry which tracks attempt numbers
4. Each execute_transform call passes attempt=N to begin_node_state
5. node_states table has `attempt` column with correct values
"""

import json
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import (
    Determinism,
    NodeType,
    PluginSchema,
    RunStatus,
    TerminalOutcome,
    TerminalPath,
    TokenInfo,
    TransformResult,
)
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, NodeAttempt
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.errors import MaxRetriesExceeded
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.core.config import ElspethSettings, RetrySettings, SinkSettings, SourceSettings, TransformSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.dag.wiring import WiredTransform
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    node_states_table,
    routing_events_table,
    token_outcomes_table,
    transform_errors_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.executors import TransformExecutor
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.retry import RetryManager
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.testing import make_pipeline_row
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_landscape_db
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.plugins import CollectSink, FailingSink, ListSource


def _make_contract(data: dict[str, Any]) -> SchemaContract:
    """Create a contract from observed data fields."""
    fields = tuple(
        FieldContract(
            normalized_name=k,
            original_name=k,
            python_type=object,
            required=False,
            source="inferred",
        )
        for k in data
    )
    return SchemaContract(mode="OBSERVED", fields=fields, locked=True)


class FlakyTransform(BaseTransform):
    """Transform that fails N times then succeeds.

    Used to test retry behavior - raises ConnectionError (retryable)
    until max_fails is reached, then succeeds.
    """

    name = "flaky_transform"
    determinism = Determinism.DETERMINISTIC
    input_schema = PluginSchema
    output_schema = PluginSchema
    plugin_version = "1.0.0"

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__({"schema": {"mode": "observed"}, **config})
        self.fail_count = 0
        self.max_fails = config.get("max_fails", 2)

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        """Fail max_fails times, then succeed."""
        self.fail_count += 1
        if self.fail_count <= self.max_fails:
            raise ConnectionError(f"Transient failure attempt {self.fail_count}")
        return TransformResult.success(make_pipeline_row({"processed": True, **row}), success_reason={"action": "processed"})


class AlwaysFailTransform(BaseTransform):
    """Transform that always fails with a retryable error.

    Used to test max retry exhaustion - always raises ConnectionError.
    """

    name = "always_fail_transform"
    determinism = Determinism.DETERMINISTIC
    input_schema = PluginSchema
    output_schema = PluginSchema
    plugin_version = "1.0.0"

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__({"schema": {"mode": "observed"}, **config})
        self.fail_count = 0

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        """Always fail with retryable error."""
        self.fail_count += 1
        raise ConnectionError(f"Permanent failure attempt {self.fail_count}")


def _build_retry_exhaustion_pipeline(
    *,
    on_error: str,
    error_sink: CollectSink | None = None,
    transform: BaseTransform | None = None,
) -> tuple[ListSource, Any, dict[str, CollectSink], ExecutionGraph, ElspethSettings, PipelineConfig]:
    """Build the production graph/config pair for retry-exhaustion routing.

    ``transform`` swaps in a different failing transform on the same wiring;
    it defaults to the retryable ``AlwaysFailTransform``.
    """
    source_name = "retry_source"
    source_connection = "retry_source_out"
    source = ListSource([{"id": 7, "amount": "250.00"}], name="retry_source_plugin", on_success=source_connection)
    transform = transform if transform is not None else AlwaysFailTransform({})
    transform.on_success = "output"
    transform.on_error = on_error
    transform_settings = TransformSettings(
        name="always_fail",
        plugin=transform.name,
        input=source_connection,
        on_success="output",
        on_error=on_error,
        options={},
    )
    source_settings = SourceSettings(plugin=source.name, on_success=source_connection, options={})
    sinks = {
        "output": CollectSink("output"),
        "quarantine": error_sink or CollectSink("quarantine"),
    }
    graph = ExecutionGraph.from_plugin_instances(
        sources={source_name: as_source(source)},
        source_settings_map={source_name: source_settings},
        transforms=[WiredTransform(plugin=as_transform(transform), settings=transform_settings)],
        sinks={name: as_sink(sink) for name, sink in sinks.items()},
        aggregations={},
        gates=[],
    )
    settings = ElspethSettings(
        sources={source_name: source_settings},
        transforms=[transform_settings],
        sinks={name: SinkSettings(plugin=sink.name, options={}, on_write_failure="discard") for name, sink in sinks.items()},
        retry=RetrySettings(
            max_attempts=2,
            initial_delay_seconds=0.01,
            max_delay_seconds=0.1,
            exponential_base=2.0,
        ),
    )
    config = PipelineConfig(
        sources={source_name: as_source(source)},
        transforms=[as_transform(transform)],
        sinks={name: as_sink(sink) for name, sink in sinks.items()},
    )
    return source, transform, sinks, graph, settings, config


def test_retry_exhaustion_routes_original_row_once_with_linked_audit_evidence(tmp_path: Any) -> None:
    """A named on_error sink remains authoritative after retry exhaustion."""
    db = make_landscape_db()
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    _source, transform, sinks, graph, settings, config = _build_retry_exhaustion_pipeline(on_error="quarantine")

    result = Orchestrator(db).run(
        config,
        graph=graph,
        settings=settings,
        payload_store=payload_store,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )

    assert result.status is RunStatus.FAILED
    assert result.rows_processed == 1
    assert result.rows_failed == 1
    assert transform.fail_count == 2
    assert sinks["output"].results == []
    assert sinks["quarantine"].results == [{"id": 7, "amount": "250.00"}]
    assert transform.node_id is not None

    with db.engine.connect() as conn:
        [outcome] = conn.execute(select(token_outcomes_table).where(token_outcomes_table.c.run_id == result.run_id)).all()
        states = conn.execute(
            select(node_states_table)
            .where(node_states_table.c.run_id == result.run_id)
            .where(node_states_table.c.node_id == transform.node_id)
            .order_by(node_states_table.c.attempt)
        ).all()
        [transform_error] = conn.execute(select(transform_errors_table).where(transform_errors_table.c.run_id == result.run_id)).all()
        [routing_event] = conn.execute(select(routing_events_table).where(routing_events_table.c.run_id == result.run_id)).all()

    assert (outcome.outcome, outcome.path, outcome.sink_name, outcome.completed) == (
        TerminalOutcome.FAILURE.value,
        TerminalPath.ON_ERROR_ROUTED.value,
        "quarantine",
        1,
    )
    assert [state.attempt for state in states] == [0, 1]
    assert [state.status for state in states] == ["failed", "failed"]
    assert routing_event.state_id == states[-1].state_id
    assert routing_event.mode == "divert"
    assert transform_error.token_id == outcome.token_id
    assert transform_error.destination == "quarantine"
    assert json.loads(transform_error.row_data_json) == {"id": 7, "amount": "250.00"}
    assert json.loads(transform_error.error_details_json) == {
        "reason": "retry_exhausted",
        "error": "Permanent failure attempt 2",
        "attempts": 2,
    }


class CollidingOutputTransform(BaseTransform):
    """Transform whose declared output field is already present on the row.

    The executor's preflight rejects the collision before ``process()`` runs,
    raising a bare (Tier-2) ``PluginContractViolation``.

    ``passes_through_input=True`` models the enricher class truthfully: the
    collision gate is capability-keyed (elspeth-6ea3619737) and only arms for
    a transform whose write path preserves the input row.
    """

    name = "colliding_output_transform"
    determinism = Determinism.DETERMINISTIC
    input_schema = PluginSchema
    output_schema = PluginSchema
    plugin_version = "1.0.0"
    passes_through_input = True

    def __init__(self, config: dict[str, Any]) -> None:
        from elspeth.contracts.schema import SchemaConfig

        super().__init__({"schema": {"mode": "observed"}, **config})
        self.declared_output_fields = frozenset({"amount"})
        self._output_schema_config = self._build_output_schema_config(SchemaConfig(mode="observed"))
        self.process_count = 0

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        self.process_count += 1
        return TransformResult.success(row, success_reason={"action": "never reached"})


def test_tier_2_contract_violation_routes_to_named_error_sink(tmp_path: Any) -> None:
    """The operator-visible half of elspeth-181db83da7, end to end.

    A field collision detected in preflight used to raise past every catch
    site: the run aborted with a raw traceback, ``on_error`` never fired, and
    the row was reported as neither succeeded nor failed. All three symptoms
    are asserted here — the row reaches its configured sink, the run reports it
    as failed, and ``Orchestrator.run`` returns a result instead of raising.

    Retry is configured (``max_attempts=2``) deliberately: a contract violation
    is deterministic in the row, so it must be converted after ONE attempt
    rather than burning the retry budget on an outcome that cannot change.
    """
    db = make_landscape_db()
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    _source, transform, sinks, graph, settings, config = _build_retry_exhaustion_pipeline(
        on_error="quarantine",
        transform=CollidingOutputTransform({}),
    )

    result = Orchestrator(db).run(
        config,
        graph=graph,
        settings=settings,
        payload_store=payload_store,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )

    assert result.status is RunStatus.FAILED
    assert result.rows_processed == 1
    assert result.rows_failed == 1
    assert transform.process_count == 0, "preflight must reject before the plugin body runs"
    assert sinks["output"].results == []
    assert sinks["quarantine"].results == [{"id": 7, "amount": "250.00"}]

    with db.engine.connect() as conn:
        [outcome] = conn.execute(select(token_outcomes_table).where(token_outcomes_table.c.run_id == result.run_id)).all()
        states = conn.execute(
            select(node_states_table)
            .where(node_states_table.c.run_id == result.run_id)
            .where(node_states_table.c.node_id == transform.node_id)
            .order_by(node_states_table.c.attempt)
        ).all()
        [transform_error] = conn.execute(select(transform_errors_table).where(transform_errors_table.c.run_id == result.run_id)).all()
        [routing_event] = conn.execute(select(routing_events_table).where(routing_events_table.c.run_id == result.run_id)).all()

    assert (outcome.outcome, outcome.path, outcome.sink_name, outcome.completed) == (
        TerminalOutcome.FAILURE.value,
        TerminalPath.ON_ERROR_ROUTED.value,
        "quarantine",
        1,
    )
    assert [state.attempt for state in states] == [0], "a deterministic violation must not be retried"
    assert [state.status for state in states] == ["failed"]
    assert routing_event.state_id == states[-1].state_id
    assert routing_event.mode == "divert"
    assert transform_error.token_id == outcome.token_id
    assert transform_error.destination == "quarantine"
    error_details = json.loads(transform_error.error_details_json)
    assert error_details["reason"] == "contract_violation"
    assert "would overwrite existing input fields" in error_details["error"]


def test_retry_exhaustion_discard_preserves_audited_discard_semantics(tmp_path: Any) -> None:
    """Discard remains terminal and audited without fabricating a DIVERT edge."""
    db = make_landscape_db()
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    _source, transform, sinks, graph, settings, config = _build_retry_exhaustion_pipeline(on_error="discard")

    result = Orchestrator(db).run(
        config,
        graph=graph,
        settings=settings,
        payload_store=payload_store,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )

    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert result.rows_processed == 1
    assert result.rows_failed == 1
    assert transform.fail_count == 2
    assert sinks["output"].results == []
    assert sinks["quarantine"].results == []

    with db.engine.connect() as conn:
        [outcome] = conn.execute(select(token_outcomes_table).where(token_outcomes_table.c.run_id == result.run_id)).all()
        [transform_error] = conn.execute(select(transform_errors_table).where(transform_errors_table.c.run_id == result.run_id)).all()
        routing_events = conn.execute(select(routing_events_table).where(routing_events_table.c.run_id == result.run_id)).all()

    assert (outcome.outcome, outcome.path, outcome.sink_name, outcome.completed) == (
        TerminalOutcome.FAILURE.value,
        TerminalPath.QUARANTINED_AT_SOURCE.value,
        None,
        1,
    )
    assert transform_error.destination == "discard"
    assert json.loads(transform_error.error_details_json) == {
        "reason": "retry_exhausted",
        "error": "Permanent failure attempt 2",
        "attempts": 2,
    }
    assert routing_events == []


def test_retry_exhaustion_error_sink_failure_keeps_publication_failure_primacy(tmp_path: Any) -> None:
    """A failed error-sink publication still propagates the sink failure."""
    db = make_landscape_db()
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    failing_sink = FailingSink("quarantine", error_message="error sink unavailable")
    _source, transform, sinks, graph, settings, config = _build_retry_exhaustion_pipeline(
        on_error="quarantine",
        error_sink=failing_sink,
    )

    with pytest.raises(RuntimeError, match="error sink unavailable"):
        Orchestrator(db).run(
            config,
            graph=graph,
            settings=settings,
            payload_store=payload_store,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )

    assert transform.fail_count == 2
    assert sinks["output"].results == []
    assert sinks["quarantine"].results == []


class TestRetryAuditTrail:
    """Verify each retry attempt is recorded in audit trail."""

    def test_orchestrator_run_records_retry_attempts_from_settings(
        self,
        tmp_path,
    ) -> None:
        """Production orchestration path records each retry attempt.

        This supplements the direct RetryManager/TransformExecutor tests below:
        settings -> RuntimeRetryConfig.from_settings() -> Orchestrator ->
        RowProcessor._execute_transform_with_retry() -> TransformExecutor ->
        node_states.
        """
        db = make_landscape_db()
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")

        transform = FlakyTransform({"max_fails": 2})
        source, transforms, sinks, graph = build_linear_pipeline(
            [{"value": 42}],
            transforms=[transform],
            source_name="retry_source",
            sink_name="output",
        )
        sink = sinks["output"]

        settings = ElspethSettings(
            sources={"retry_source": SourceSettings(plugin=source.name, on_success=source.on_success, options={})},
            transforms=[
                TransformSettings(
                    name=f"{transform.name}_0",
                    plugin=transform.name,
                    input="retry_source_out",
                    on_success="output",
                    on_error="discard",
                    options={},
                )
            ],
            sinks={"output": SinkSettings(plugin=sink.name, options={}, on_write_failure="discard")},
            retry=RetrySettings(
                max_attempts=3,
                initial_delay_seconds=0.01,
                max_delay_seconds=0.1,
                exponential_base=3.0,
            ),
        )
        runtime_retry = RuntimeRetryConfig.from_settings(settings.retry)
        assert runtime_retry.max_attempts == 3
        assert runtime_retry.base_delay == 0.01
        assert runtime_retry.max_delay == 0.1
        assert runtime_retry.exponential_base == 3.0

        config = PipelineConfig(
            sources={"retry_source": as_source(source)},
            transforms=[as_transform(t) for t in transforms],
            sinks={"output": as_sink(sink)},
        )

        result = Orchestrator(db).run(
            config,
            graph=graph,
            settings=settings,
            payload_store=payload_store,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )

        assert result.status == RunStatus.COMPLETED
        assert result.rows_processed == 1
        assert result.rows_succeeded == 1
        assert transform.fail_count == 3
        assert sink.results == [{"processed": True, "value": 42}]
        assert transform.node_id is not None

        with db.engine.connect() as conn:
            stmt = (
                select(node_states_table)
                .where(
                    node_states_table.c.run_id == result.run_id,
                    node_states_table.c.node_id == transform.node_id,
                )
                .order_by(node_states_table.c.attempt)
            )
            rows = list(conn.execute(stmt))

        assert [row.attempt for row in rows] == [0, 1, 2]
        assert [row.status for row in rows] == ["failed", "failed", "completed"]
        assert all(row.run_id == result.run_id for row in rows)
        assert all(row.node_id == transform.node_id for row in rows)

    @pytest.fixture
    def test_env(self) -> dict[str, Any]:
        """Set up test environment with in-memory database."""
        db = make_landscape_db()
        factory = make_factory(db)

        span_factory = SpanFactory()

        return {
            "db": db,
            "factory": factory,
            "span_factory": span_factory,
        }

    def _setup_run_and_node(
        self,
        factory: RecorderFactory,
        plugin_name: str = "flaky_transform",
    ) -> tuple[str, str]:
        """Create a run and register a transform node.

        Returns:
            Tuple of (run_id, node_id)
        """
        from elspeth.contracts.schema import SchemaConfig

        # Create a run
        run = factory.run_lifecycle.begin_run(
            config={"test": "config"},
            canonical_version="sha256-rfc8785-v1",
        )

        # Create a dynamic schema config for the node
        schema_config = SchemaConfig(mode="observed", fields=None)

        # Register transform node
        node = factory.data_flow.register_node(
            plugin_name=plugin_name,
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            config={},
            schema_config=schema_config,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )

        return run.run_id, node.node_id

    def _create_token(
        self,
        factory: RecorderFactory,
        run_id: str,
        source_node_id: str,
        row_data: dict[str, Any],
    ) -> TokenInfo:
        """Create a row and token for testing.

        Returns:
            TokenInfo with row_id, token_id, and row_data as PipelineRow
        """
        # Create contract for this data
        contract = _make_contract(row_data)

        # Create the row record
        row, token = factory.data_flow.create_row_with_token(
            source_node_id=source_node_id,
            row_index=0,
            data=row_data,
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, run_id),
        )

        # Wrap in PipelineRow
        pipeline_row = PipelineRow(row_data, contract)

        return TokenInfo(
            token_id=token.token_id,
            row_id=row.row_id,
            row_data=pipeline_row,
        )

    def test_each_retry_attempt_recorded_as_separate_node_state(
        self,
        test_env: dict[str, Any],
    ) -> None:
        """Each retry attempt creates a separate node_state record.

        This test verifies the complete audit chain:
        1. FlakyTransform fails twice, succeeds on third attempt
        2. RetryManager retries with is_retryable check for ConnectionError
        3. TransformExecutor records each attempt with correct attempt number
        4. Database contains 3 node_state records with attempts 0, 1, 2
        """
        db = test_env["db"]
        factory = test_env["factory"]
        span_factory = test_env["span_factory"]

        # Setup run and node
        run_id, node_id = self._setup_run_and_node(factory, "flaky_transform")

        # Create a source node for the token (required for row creation)
        from elspeth.contracts.schema import SchemaConfig

        schema_config = SchemaConfig(mode="observed", fields=None)
        source_node = factory.data_flow.register_node(
            plugin_name="test_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            schema_config=schema_config,
            coordination_token=leader_coordination_token(factory, run_id),
        )

        # Create token
        row_data = {"value": 42}
        token = self._create_token(factory, run_id, source_node.node_id, row_data)

        # Create flaky transform that fails twice then succeeds
        transform = FlakyTransform({"max_fails": 2})
        transform.node_id = node_id

        # Create transform executor
        step_resolver = lambda node_id: 1  # noqa: E731
        transform_executor = TransformExecutor(
            factory.execution, span_factory, step_resolver, data_flow=factory.data_flow, check_coordination_latch=None, stop_cause=None
        )

        # Create retry manager with 3 attempts (enough to succeed)
        retry_manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=0.01, max_delay=60.0, jitter=0.0, exponential_base=2.0))

        ctx = make_context(
            run_id=run_id, landscape=factory.plugin_audit_writer(), member_token=leader_coordination_token(factory, run_id).membership
        )
        transform.on_start(ctx)

        # Track attempt number manually since _execute_transform_with_retry
        # is on RowProcessor. We'll simulate its behavior directly.
        attempt_tracker = {"current": 0}

        def execute_attempt() -> tuple[TransformResult, TokenInfo, str | None]:
            attempt = attempt_tracker["current"]
            attempt_tracker["current"] += 1
            return transform_executor.execute_transform(
                transform=transform,
                token=token,
                ctx=ctx,
                attempt=NodeAttempt(number=attempt, claim_first=0),
            )

        def is_retryable(e: BaseException) -> bool:
            return isinstance(e, ConnectionError | TimeoutError | OSError)

        # Execute with retry
        result, _out_token, _error_sink = retry_manager.execute_with_retry(
            operation=execute_attempt,
            is_retryable=is_retryable,
            check_coordination_latch=None,
        )

        # Should have succeeded after 3 attempts
        assert result.status == "success"
        assert transform.fail_count == 3

        # Query node_states for this node - should have 3 records
        with db.engine.connect() as conn:
            stmt = (
                select(node_states_table)
                .where(
                    node_states_table.c.run_id == run_id,
                    node_states_table.c.node_id == node_id,
                )
                .order_by(node_states_table.c.attempt)
            )
            rows = list(conn.execute(stmt))

        # Verify we have 3 node_state records (attempt 0, 1, 2)
        assert len(rows) == 3, f"Expected 3 node_states, got {len(rows)}"

        # Verify attempt numbers are correct
        attempts = [row.attempt for row in rows]
        assert attempts == [0, 1, 2], f"Expected attempts [0, 1, 2], got {attempts}"

        # Verify statuses: first 2 failed, last succeeded
        statuses = [row.status for row in rows]
        assert statuses == [
            "failed",
            "failed",
            "completed",
        ], f"Expected ['failed', 'failed', 'completed'], got {statuses}"

        # Verify all records reference the same token
        token_ids = [row.token_id for row in rows]
        assert all(t == token.token_id for t in token_ids)

    def test_max_retries_exceeded_all_attempts_recorded(
        self,
        test_env: dict[str, Any],
    ) -> None:
        """When max retries exceeded, all attempts are still recorded.

        This test verifies:
        1. AlwaysFailTransform fails on every attempt
        2. RetryManager exhausts max_attempts and raises MaxRetriesExceeded
        3. All 2 attempts are recorded with status "failed"
        4. Each attempt has the correct attempt number (0, 1)
        """
        db = test_env["db"]
        factory = test_env["factory"]
        span_factory = test_env["span_factory"]

        # Setup run and node
        run_id, node_id = self._setup_run_and_node(factory, "always_fail_transform")

        # Create a source node for the token
        from elspeth.contracts.schema import SchemaConfig

        schema_config = SchemaConfig(mode="observed", fields=None)
        source_node = factory.data_flow.register_node(
            plugin_name="test_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            schema_config=schema_config,
            coordination_token=leader_coordination_token(factory, run_id),
        )

        # Create token
        row_data = {"value": 99}
        token = self._create_token(factory, run_id, source_node.node_id, row_data)

        # Create transform that always fails
        transform = AlwaysFailTransform({})
        transform.node_id = node_id

        # Create transform executor
        step_resolver = lambda node_id: 1  # noqa: E731
        transform_executor = TransformExecutor(
            factory.execution, span_factory, step_resolver, data_flow=factory.data_flow, check_coordination_latch=None, stop_cause=None
        )

        # Create retry manager with only 2 attempts
        retry_manager = RetryManager(RuntimeRetryConfig(max_attempts=2, base_delay=0.01, max_delay=60.0, jitter=0.0, exponential_base=2.0))

        ctx = make_context(
            run_id=run_id, landscape=factory.plugin_audit_writer(), member_token=leader_coordination_token(factory, run_id).membership
        )
        transform.on_start(ctx)

        # Track attempt number
        attempt_tracker = {"current": 0}

        def execute_attempt() -> tuple[TransformResult, TokenInfo, str | None]:
            attempt = attempt_tracker["current"]
            attempt_tracker["current"] += 1
            return transform_executor.execute_transform(
                transform=transform,
                token=token,
                ctx=ctx,
                attempt=NodeAttempt(number=attempt, claim_first=0),
            )

        def is_retryable(e: BaseException) -> bool:
            return isinstance(e, ConnectionError | TimeoutError | OSError)

        # Execute with retry - should raise MaxRetriesExceeded
        with pytest.raises(MaxRetriesExceeded) as exc_info:
            retry_manager.execute_with_retry(
                operation=execute_attempt,
                is_retryable=is_retryable,
                check_coordination_latch=None,
            )

        # Verify exception contains correct attempt count
        assert exc_info.value.attempts == 2
        assert isinstance(exc_info.value.last_error, ConnectionError)

        # Transform should have been called twice
        assert transform.fail_count == 2

        # Query node_states for this node - should have 2 records
        with db.engine.connect() as conn:
            stmt = (
                select(node_states_table)
                .where(
                    node_states_table.c.run_id == run_id,
                    node_states_table.c.node_id == node_id,
                )
                .order_by(node_states_table.c.attempt)
            )
            rows = list(conn.execute(stmt))

        # Verify we have 2 node_state records (attempt 0, 1)
        assert len(rows) == 2, f"Expected 2 node_states, got {len(rows)}"

        # Verify attempt numbers are correct
        attempts = [row.attempt for row in rows]
        assert attempts == [0, 1], f"Expected attempts [0, 1], got {attempts}"

        # Verify all statuses are failed
        statuses = [row.status for row in rows]
        assert statuses == [
            "failed",
            "failed",
        ], f"Expected ['failed', 'failed'], got {statuses}"

        # Verify error_json is populated for both attempts
        errors = [row.error_json for row in rows]
        assert all(e is not None for e in errors), "All failed states should have error_json"

        # Verify all records reference the same token
        token_ids = [row.token_id for row in rows]
        assert all(t == token.token_id for t in token_ids)

    def test_single_attempt_no_retry_records_single_node_state(
        self,
        test_env: dict[str, Any],
    ) -> None:
        """Single successful attempt records exactly one node_state.

        This is a sanity check - when no retries are needed, only one
        node_state should exist with attempt=0.
        """
        db = test_env["db"]
        factory = test_env["factory"]
        span_factory = test_env["span_factory"]

        # Setup run and node
        run_id, node_id = self._setup_run_and_node(factory, "flaky_transform")

        # Create a source node for the token
        from elspeth.contracts.schema import SchemaConfig

        schema_config = SchemaConfig(mode="observed", fields=None)
        source_node = factory.data_flow.register_node(
            plugin_name="test_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            schema_config=schema_config,
            coordination_token=leader_coordination_token(factory, run_id),
        )

        # Create token
        row_data = {"value": 123}
        token = self._create_token(factory, run_id, source_node.node_id, row_data)

        # Create transform that succeeds immediately (max_fails=0)
        transform = FlakyTransform({"max_fails": 0})
        transform.node_id = node_id

        # Create transform executor
        step_resolver = lambda node_id: 1  # noqa: E731
        transform_executor = TransformExecutor(
            factory.execution, span_factory, step_resolver, data_flow=factory.data_flow, check_coordination_latch=None, stop_cause=None
        )

        ctx = make_context(
            run_id=run_id, landscape=factory.plugin_audit_writer(), member_token=leader_coordination_token(factory, run_id).membership
        )
        transform.on_start(ctx)

        # Execute without retry manager (single attempt)
        result, _out_token, _error_sink = transform_executor.execute_transform(
            transform=transform,
            token=token,
            ctx=ctx,
            attempt=FIRST_NODE_ATTEMPT,
        )

        # Should succeed immediately
        assert result.status == "success"
        assert transform.fail_count == 1  # process() was called once

        # Query node_states - should have exactly 1 record
        with db.engine.connect() as conn:
            stmt = select(node_states_table).where(
                node_states_table.c.run_id == run_id,
                node_states_table.c.node_id == node_id,
            )
            rows = list(conn.execute(stmt))

        assert len(rows) == 1, f"Expected 1 node_state, got {len(rows)}"
        assert rows[0].attempt == 0
        assert rows[0].status == "completed"


class TestRetryExponentialBackoff:
    """Verify exponential_base config actually affects retry backoff timing.

    P2-2026-01-21 bug: exponential_base was defined in RetrySettings but
    never wired to RetryConfig or tenacity's wait_exponential_jitter.

    These tests ensure the config-to-runtime mapping works end-to-end.
    """

    def test_exponential_base_passed_to_tenacity(self) -> None:
        """Verify exponential_base is wired from config to tenacity.

        This test verifies the full chain by checking that wait_exponential_jitter
        is called with the configured exp_base parameter. We use mocking because
        timing-based tests are unreliable due to jitter dominating small delays.

        The chain being tested:
        RetrySettings.exponential_base -> RetryConfig.exponential_base
            -> RetryManager._config.exponential_base
            -> wait_exponential_jitter(exp_base=...)
        """
        from unittest.mock import patch

        from elspeth.contracts.config import RuntimeRetryConfig
        from elspeth.core.config import RetrySettings
        from elspeth.engine.retry import RetryManager

        # Create config with non-default exponential_base
        settings = RetrySettings(
            max_attempts=2,
            initial_delay_seconds=0.5,
            max_delay_seconds=10.0,
            exponential_base=5.0,  # Non-default, should be passed to tenacity
        )
        config = RuntimeRetryConfig.from_settings(settings)
        manager = RetryManager(config)

        # Verify config has correct exponential_base
        assert config.exponential_base == 5.0

        captured_exp_base: list[float] = []

        # Patch wait_exponential_jitter to capture the exp_base argument
        original_wait_exp_jitter = __import__("tenacity.wait", fromlist=["wait_exponential_jitter"]).wait_exponential_jitter

        def capturing_wait_exponential_jitter(
            initial: float = 1,
            max: float = 4.611686018427388e18,
            exp_base: float = 2,
            jitter: float = 1,
        ) -> Any:
            captured_exp_base.append(exp_base)
            # Return a zero-wait to make test fast
            return original_wait_exp_jitter(initial=0, max=0, exp_base=exp_base, jitter=0)

        with patch(
            "elspeth.engine.retry.wait_exponential_jitter",
            capturing_wait_exponential_jitter,
        ):
            # Run an operation that fails once then succeeds
            call_count = 0

            def flaky_op() -> str:
                nonlocal call_count
                call_count += 1
                if call_count < 2:
                    raise ValueError("Transient failure")
                return "success"

            result = manager.execute_with_retry(
                flaky_op,
                is_retryable=lambda e: isinstance(e, ValueError),
                check_coordination_latch=None,
            )

            assert result == "success"

        # Verify exp_base was captured with the configured value
        assert len(captured_exp_base) == 1, "wait_exponential_jitter should be called once"
        assert captured_exp_base[0] == 5.0, (
            f"exp_base should be 5.0 (from config), got {captured_exp_base[0]}. "
            f"This means exponential_base is not being passed to tenacity."
        )

    def test_from_settings_preserves_exponential_base(self) -> None:
        """Verify RuntimeRetryConfig.from_settings() maps exponential_base.

        This is the integration test that would have caught the bug:
        - RetrySettings.exponential_base was defined
        - But RuntimeRetryConfig.from_settings() didn't map it
        - So configured values were silently ignored
        """
        from elspeth.contracts.config import RuntimeRetryConfig
        from elspeth.core.config import RetrySettings

        # Test with non-default exponential_base
        settings = RetrySettings(
            max_attempts=5,
            initial_delay_seconds=2.0,
            max_delay_seconds=120.0,
            exponential_base=3.0,  # Non-default value
        )

        config = RuntimeRetryConfig.from_settings(settings)

        # ALL settings must be mapped, including exponential_base
        assert config.max_attempts == 5
        assert config.base_delay == 2.0
        assert config.max_delay == 120.0
        assert config.exponential_base == 3.0, (
            "exponential_base not mapped from RetrySettings to RetryConfig. This is the P2-2026-01-21 bug."
        )


class TestExponentialBaseRegressionP2_2026_01_21:
    """Regression tests for P2-2026-01-21: exponential_base was ignored.

    Bug: RetrySettings.exponential_base existed but was never wired to
    RetryConfig or tenacity's wait_exponential_jitter. The field was
    silently ignored, causing backoff to always use tenacity default (2.0).

    Root cause: Incomplete config-to-runtime mapping.

    These tests ensure the bug stays fixed.
    """

    def test_exponential_base_bug_regression(self) -> None:
        """P2-2026-01-21 regression: exponential_base must reach tenacity.

        This test verifies the complete chain:
        1. RetrySettings.exponential_base is defined
        2. RuntimeRetryConfig.from_settings() maps it correctly
        3. RetryManager passes it to wait_exponential_jitter(exp_base=...)

        If any link in the chain breaks, this test fails.
        """
        from unittest.mock import patch

        from elspeth.core.config import RetrySettings

        # Step 1: Verify RetrySettings has exponential_base
        assert "exponential_base" in RetrySettings.model_fields, "P2-2026-01-21 REGRESSION: exponential_base removed from RetrySettings!"

        # Step 2: Create settings with non-default exponential_base
        settings = RetrySettings(
            max_attempts=2,
            initial_delay_seconds=0.1,
            max_delay_seconds=10.0,
            exponential_base=7.5,  # Non-default value
        )

        # Step 3: Verify from_settings() maps exponential_base
        config = RuntimeRetryConfig.from_settings(settings)
        assert config.exponential_base == 7.5, (
            f"P2-2026-01-21 REGRESSION: exponential_base not mapped! Expected 7.5, got {config.exponential_base}"
        )

        # Step 4: Verify RetryManager passes exponential_base to tenacity
        manager = RetryManager(config)
        captured_exp_base: list[float] = []

        # Capture what tenacity receives
        original_wait = __import__("tenacity.wait", fromlist=["wait_exponential_jitter"]).wait_exponential_jitter

        def capturing_wait(
            initial: float = 1,
            max: float = 60,
            exp_base: float = 2,
            jitter: float = 1,
        ):
            captured_exp_base.append(exp_base)
            return original_wait(initial=0, max=0, exp_base=exp_base, jitter=0)

        with patch("elspeth.engine.retry.wait_exponential_jitter", capturing_wait):
            call_count = 0

            def flaky():
                nonlocal call_count
                call_count += 1
                if call_count < 2:
                    raise ValueError("fail")
                return "ok"

            result = manager.execute_with_retry(flaky, is_retryable=lambda e: isinstance(e, ValueError), check_coordination_latch=None)
            assert result == "ok"

        # Step 5: Verify tenacity received our exponential_base
        assert len(captured_exp_base) == 1, "wait_exponential_jitter should be called once"
        assert captured_exp_base[0] == 7.5, (
            f"P2-2026-01-21 REGRESSION: exponential_base not passed to tenacity! "
            f"Expected 7.5, got {captured_exp_base[0]}. "
            f"This means RetryManager._config.exponential_base is not used in wait_exponential_jitter()."
        )

    def test_settings_to_runtime_mapping_complete(self) -> None:
        """Verify ALL RetrySettings fields are mapped to RuntimeRetryConfig.

        This catches future field orphaning - if someone adds a field to
        RetrySettings but forgets to wire it to RuntimeRetryConfig.
        """
        from elspeth.core.config import RetrySettings

        # Known field name mappings
        FIELD_MAPPINGS = {
            "initial_delay_seconds": "base_delay",
            "max_delay_seconds": "max_delay",
        }

        # Internal-only fields (in RuntimeRetryConfig but not in Settings)
        INTERNAL_ONLY = {"jitter"}

        settings_fields = set(RetrySettings.model_fields.keys())
        config_fields = set(RuntimeRetryConfig.__dataclass_fields__.keys())

        # Map settings fields to their expected runtime names
        expected_from_settings = {FIELD_MAPPINGS.get(f, f) for f in settings_fields}

        # All settings fields must exist in config
        missing = expected_from_settings - config_fields
        assert not missing, (
            f"Settings fields not in RuntimeRetryConfig: {missing}. This is the P2-2026-01-21 bug pattern - add these fields!"
        )

        # Config should only have settings fields + internal-only
        expected_config = expected_from_settings | INTERNAL_ONLY
        extra = config_fields - expected_config
        assert not extra, f"RuntimeRetryConfig has undocumented fields: {extra}. Add to Settings, INTERNAL_ONLY, or remove."

    def test_from_settings_uses_sentinel_values(self) -> None:
        """Use sentinel values to detect forgotten field mappings.

        If from_settings() forgets to map a field, it would use the
        default instead of the settings value. Sentinel values catch this.
        """
        from elspeth.core.config import RetrySettings

        # Use values that are very different from defaults
        settings = RetrySettings(
            max_attempts=77,
            initial_delay_seconds=77.0,
            max_delay_seconds=777.0,
            exponential_base=7.77,
        )

        config = RuntimeRetryConfig.from_settings(settings)

        # Each field must have the sentinel value, not a default
        assert config.max_attempts == 77, "max_attempts used default instead of settings"
        assert config.base_delay == 77.0, "base_delay used default instead of settings"
        assert config.max_delay == 777.0, "max_delay used default instead of settings"
        assert config.exponential_base == 7.77, "exponential_base used default instead of settings - THIS IS THE P2-2026-01-21 BUG!"
