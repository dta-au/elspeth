# tests/integration/pipeline/orchestrator/test_orchestrator_core.py
"""Core orchestrator tests.

Migrated from tests/engine/test_orchestrator_core.py.
Uses v2 fixtures and production assembly path (BUG-LINEAGE-01).
"""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.cli_helpers import instantiate_plugins_from_config
from elspeth.contracts import Determinism, NodeID, NodeType, PipelineRow, RoutingMode, RunStatus, SinkName, SourceRow
from elspeth.contracts.errors import OrchestrationInvariantError, RuntimePreflightFailedError, SourceGuaranteedFieldsViolation
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.config import ElspethSettings, RetrySettings, SinkSettings, SourceSettings
from elspeth.core.landscape.schema import rows_table, run_sources_table
from elspeth.engine.admission import AdmissionPermit, admit_work
from elspeth.engine.orchestrator import PipelineConfig
from elspeth.engine.orchestrator.core import Orchestrator
from elspeth.engine.orchestrator.run_state import LoopContext
from elspeth.engine.orchestrator.types import AggregationFlushResult, ExecutionCounters
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.clients.llm import RateLimitError
from elspeth.testing import make_pipeline_row, make_source_row
from tests.fixtures.base_classes import _TestSchema, _TestSourceBase, as_sink, as_source, as_transform
from tests.fixtures.landscape import make_factory, make_landscape_db
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink, ListSource, PassTransform

if TYPE_CHECKING:
    from elspeth.contracts.results import TransformResult
    from elspeth.core.landscape import LandscapeDB


def _admitted() -> AdmissionPermit:
    permit = admit_work(None)
    assert permit is not None
    return permit


# ---------------------------------------------------------------------------
# Shared test transforms (specific to orchestrator_core tests)
# ---------------------------------------------------------------------------


class DoubleTransform(BaseTransform):
    """Transform that doubles a value field."""

    name = "double"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        from elspeth.plugins.infrastructure.results import TransformResult

        return TransformResult.success(
            make_pipeline_row({"value": row["value"], "doubled": row["value"] * 2}),
            success_reason={"action": "double"},
        )


class AddOneTransform(BaseTransform):
    """Transform that adds 1 to a value field."""

    name = "add_one"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        from elspeth.plugins.infrastructure.results import TransformResult

        return TransformResult.success(make_pipeline_row({"value": row["value"] + 1}), success_reason={"action": "add_one"})


class MultiplyTwoTransform(BaseTransform):
    """Transform that multiplies value by 2."""

    name = "multiply_two"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        from elspeth.plugins.infrastructure.results import TransformResult

        return TransformResult.success(make_pipeline_row({"value": row["value"] * 2}), success_reason={"action": "multiply_two"})


class ValidationErrorAfterValidRowSource(_TestSourceBase):
    """Source that records a validation error after a valid row has been processed."""

    name = "validation_error_after_valid_row"
    output_schema = _TestSchema

    def __init__(self) -> None:
        super().__init__()
        self.on_success = "default"
        self._on_validation_failure = "quarantine"

    def load(self, ctx: Any) -> Any:
        yield make_source_row({"value": 1})
        ctx.record_validation_error(
            row={"value": "bad"},
            error="source parse failed on second row",
            schema_mode="parse",
            destination="quarantine",
        )
        yield SourceRow.quarantined(
            row={"value": "bad"},
            error="source parse failed on second row",
            destination="quarantine",
            source_row_index=1,
        )


class LoadTrackingSource(ListSource):
    """List source that records whether the processing loop reached load()."""

    determinism = Determinism.IO_READ

    def __init__(self, data: list[dict[str, Any]]) -> None:
        super().__init__(data)
        self.load_started = False

    def load(self, ctx: Any) -> Any:
        self.load_started = True
        yield from super().load(ctx)


class OnStartNodeRecordingSource(ListSource):
    """List source that records lifecycle attribution at on_start()."""

    determinism = Determinism.IO_READ

    def __init__(self, data: list[dict[str, Any]], *, name: str, on_success: str) -> None:
        super().__init__(data, name=name, on_success=on_success)
        self.on_start_node_id: str | None = None

    def on_start(self, ctx: Any) -> None:
        self.on_start_node_id = ctx.node_id


class ExplicitSourceRowIndexSource(ListSource):
    """Source that supplies non-enumeration source row identity."""

    determinism = Determinism.IO_READ

    def load(self, ctx: Any) -> Any:
        del ctx
        yield SourceRow.valid(
            {"value": 7},
            contract=self._contract_for({"value": 7}),
            source_row_index=42,
        )

    def _contract_for(self, row: dict[str, Any]) -> Any:
        from elspeth.contracts.schema_contract import FieldContract, SchemaContract

        return SchemaContract(
            mode="OBSERVED",
            fields=tuple(
                FieldContract(
                    normalized_name=key,
                    original_name=key,
                    python_type=object,
                    required=False,
                    source="inferred",
                )
                for key in row
            ),
            locked=True,
        )


class RuntimePreflightFailingTransform(PassTransform):
    """Transform whose runtime preflight fails before source iteration."""

    name = "runtime_preflight_failing"
    determinism = Determinism.DETERMINISTIC
    requires_runtime_preflight = True

    def runtime_preflight(self, ctx: Any) -> None:
        raise RuntimeError("pre_flight_failed: provider auth exploded")


class RuntimePreflightTransientTransform(PassTransform):
    """Transform whose runtime preflight succeeds after one transient provider failure."""

    name = "runtime_preflight_transient"
    determinism = Determinism.DETERMINISTIC
    requires_runtime_preflight = True

    def __init__(self) -> None:
        super().__init__()
        self.preflight_attempts = 0

    def runtime_preflight(self, ctx: Any) -> None:
        self.preflight_attempts += 1
        if self.preflight_attempts == 1:
            raise RuntimePreflightFailedError(
                plugin_name=self.name,
                provider="openrouter",
                cause=RateLimitError("429 Too Many Requests"),
            )


class _IdleTimeoutProcessorFake:
    """Placeholder processor for idle-timeout tests where timeout flushing is patched."""

    row_union_executor = None
    collector_executor = None


def _idle_polling_config(**overrides: Any) -> PipelineConfig:
    kwargs: dict[str, Any] = {
        "sources": {"primary": as_source(ListSource([]))},
        "transforms": (),
        "sinks": {"default": as_sink(CollectSink())},
    }
    kwargs.update(overrides)
    return PipelineConfig(**kwargs)


class _NodeIdRecordingSource(ListSource):
    def __init__(self, data: list[dict[str, Any]] | None = None, *, name: str = "csv", on_success: str = "output") -> None:
        self._node_id: str | None = None
        self.node_id_assignments: list[str | None] = []
        super().__init__(data or [], name=name, on_success=on_success)

    @property
    def node_id(self) -> str | None:
        return self._node_id

    @node_id.setter
    def node_id(self, value: str | None) -> None:
        self.node_id_assignments.append(value)
        self._node_id = value


class _NodeIdRecordingSink(CollectSink):
    determinism = Determinism.IO_WRITE

    def __init__(self, name: str) -> None:
        self._node_id: str | None = None
        self.node_id_assignments: list[str | None] = []
        super().__init__(name)
        self.node_id_assignments.clear()

    @property
    def node_id(self) -> str | None:
        return self._node_id

    @node_id.setter
    def node_id(self, value: str | None) -> None:
        self.node_id_assignments.append(value)
        self._node_id = value


def test_idle_timeout_polling_does_not_mutate_source_context_during_next(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source generator in flight must keep source node/operation attribution during idle timeout flushes."""
    orchestrator = Orchestrator(make_landscape_db())
    source_ctx = PluginContext(
        run_id="run-idle-context",
        config={},
        landscape=None,
        node_id="source-orders",
        operation_id="op-source-orders",
    )
    timeout_started = threading.Event()
    source_read = threading.Event()
    observed_source_identity: list[tuple[str | None, str | None]] = []

    def source_rows() -> Any:
        assert timeout_started.wait(60.0)
        observed_source_identity.append((source_ctx.node_id, source_ctx.operation_id))
        source_read.set()
        yield make_source_row({"value": 1})

    def fake_check_aggregation_timeouts(**kwargs: Any) -> AggregationFlushResult:
        timeout_started.set()
        assert source_read.wait(60.0)
        return AggregationFlushResult()

    monkeypatch.setattr(
        "elspeth.engine.orchestrator.source_iteration.check_aggregation_timeouts",
        fake_check_aggregation_timeouts,
    )
    config = _idle_polling_config()
    loop_ctx = LoopContext(
        counters=ExecutionCounters(),
        pending_tokens={"default": []},
        processor=_IdleTimeoutProcessorFake(),
        ctx=source_ctx,
        config=config,
        agg_transform_lookup={},
        coalesce_executor=None,
        coalesce_node_map={},
    )

    row = orchestrator._source_driver._next_source_item_with_idle_timeout_flushes(
        iter(source_rows()),
        loop_ctx,
        agg_transform_lookup={},
        coalesce_node_map={},
        source_id=NodeID("source-orders"),
        source_operation_id="op-source-orders",
        permit=_admitted(),
    )

    assert row.row == {"value": 1}
    assert observed_source_identity == [("source-orders", "op-source-orders")]
    assert (source_ctx.node_id, source_ctx.operation_id) == ("source-orders", "op-source-orders")


def test_initial_source_pull_uses_idle_timeout_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first source next() must use the same idle-timeout poller as later rows."""
    orchestrator = Orchestrator(make_landscape_db())
    monkeypatch.setattr(orchestrator._source_driver, "_SOURCE_IDLE_POLL_INTERVAL_SECONDS", 0.01)

    source_ctx = PluginContext(
        run_id="run-idle-first-row",
        config={},
        landscape=None,
        node_id="source-orders",
        operation_id="op-source-orders",
    )
    idle_flush_seen = threading.Event()

    class BlockingFirstRowSource:
        name = "blocking_first_row"

        def __init__(self) -> None:
            self.config: dict[str, Any] = {}

        def load(self, ctx: PluginContext) -> Any:
            del ctx
            if not idle_flush_seen.wait(60):
                raise AssertionError("initial source pull was not wrapped in idle-timeout polling")
            yield make_source_row({"value": 1})

    def fake_check_aggregation_timeouts(**_kwargs: Any) -> AggregationFlushResult:
        idle_flush_seen.set()
        return AggregationFlushResult()

    monkeypatch.setattr(
        "elspeth.engine.orchestrator.source_iteration.check_aggregation_timeouts",
        fake_check_aggregation_timeouts,
    )

    loop_ctx = LoopContext(
        counters=ExecutionCounters(),
        pending_tokens={"default": []},
        processor=_IdleTimeoutProcessorFake(),
        ctx=source_ctx,
        config=_idle_polling_config(),
        agg_transform_lookup={},
        coalesce_executor=None,
        coalesce_node_map={},
    )

    source_iterator = orchestrator._source_driver.load_source_with_events(
        "run-idle-first-row",
        source_ctx,
        active_source=BlockingFirstRowSource(),
    )

    row = orchestrator._source_driver._next_source_item_with_idle_timeout_flushes(
        source_iterator,
        loop_ctx,
        agg_transform_lookup={},
        coalesce_node_map={},
        source_id=NodeID("source-orders"),
        source_operation_id="op-source-orders",
        permit=_admitted(),
    )

    assert row.row == {"value": 1}


def test_coalesce_timeouts_enable_idle_polling_without_aggregation_triggers() -> None:
    """A coalesce timeout alone is time-sensitive and must enable source idle polling."""
    from elspeth.core.config import CoalesceSettings

    orchestrator = Orchestrator(make_landscape_db())
    config = _idle_polling_config(
        coalesce_settings=[
            CoalesceSettings(
                name="merge_branches",
                branches={"fast": "fast", "slow": "slow"},
                policy="best_effort",
                timeout_seconds=1.0,
            )
        ],
    )

    assert orchestrator._source_driver._requires_idle_aggregation_polling(config) is True


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestOrchestrator:
    """Full run orchestration."""

    def test_run_simple_pipeline(self, landscape_db: LandscapeDB, payload_store) -> None:
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        source = ListSource([{"value": 1}, {"value": 2}, {"value": 3}])
        transform = DoubleTransform()
        transform.on_success = "default"
        sink = CollectSink()

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={"default": as_sink(sink)},
        )

        orchestrator = Orchestrator(landscape_db)
        run_result = orchestrator.run(config, graph=build_production_graph(config), payload_store=payload_store)

        assert run_result.status == RunStatus.COMPLETED
        assert run_result.rows_processed == 3
        assert len(sink.results) == 3
        assert sink.results[0] == {"value": 1, "doubled": 2}

    def test_multi_source_on_start_receives_each_source_node_id(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Each named source lifecycle hook must receive its own source node id."""
        from elspeth.core.dag import ExecutionGraph
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        orders = OnStartNodeRecordingSource([{"value": 1}], name="orders_source", on_success="output")
        refunds = OnStartNodeRecordingSource([{"value": 2}], name="refunds_source", on_success="output")
        sink = CollectSink("output")
        source_settings = {
            "orders": SourceSettings(plugin=orders.name, on_success="output"),
            "refunds": SourceSettings(plugin=refunds.name, on_success="output"),
        }
        graph = ExecutionGraph.from_plugin_instances(
            sources={"orders": as_source(orders), "refunds": as_source(refunds)},
            source_settings_map=source_settings,
            transforms=[],
            sinks={"output": as_sink(sink)},
        )
        config = PipelineConfig(
            sources={"orders": as_source(orders), "refunds": as_source(refunds)},
            transforms=[],
            sinks={"output": as_sink(sink)},
        )

        run_result = Orchestrator(landscape_db).run(config, graph=graph, payload_store=payload_store)

        assert run_result.status == RunStatus.COMPLETED
        assert orders.node_id != refunds.node_id
        assert orders.on_start_node_id == orders.node_id
        assert refunds.on_start_node_id == refunds.node_id

    def test_source_authored_source_row_index_is_persisted(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Source-authored row identity must persist separately from ingest order."""
        source = ExplicitSourceRowIndexSource([{"value": 7}], name="explicit_source_index", on_success="default")
        sink = CollectSink()
        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={"default": as_sink(sink)},
        )
        graph = build_production_graph(config)

        run_result = Orchestrator(landscape_db).run(config, graph=graph, payload_store=payload_store)

        assert run_result.status == RunStatus.COMPLETED
        with landscape_db.engine.connect() as conn:
            row = conn.execute(
                select(rows_table.c.row_index, rows_table.c.source_row_index, rows_table.c.ingest_sequence).where(
                    rows_table.c.run_id == run_result.run_id
                )
            ).one()
        assert row.row_index == 0
        assert row.source_row_index == 42
        assert row.ingest_sequence == 0

    def test_runtime_preflight_failure_aborts_before_source_load(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Runtime preflight failures must fail the run before any row work starts."""
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        source = LoadTrackingSource([{"value": 1}])
        transform = RuntimePreflightFailingTransform()
        transform.on_success = "default"
        sink = CollectSink()
        run_id = "run-runtime-preflight-fails-before-load"

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={"default": as_sink(sink)},
        )

        orchestrator = Orchestrator(landscape_db)
        with (
            patch.object(source, "on_complete", wraps=source.on_complete) as source_on_complete,
            patch.object(source, "close", wraps=source.close) as source_close,
            patch.object(transform, "on_complete", wraps=transform.on_complete) as transform_on_complete,
            patch.object(transform, "close", wraps=transform.close) as transform_close,
            patch.object(sink, "on_complete", wraps=sink.on_complete) as sink_on_complete,
            patch.object(sink, "close", wraps=sink.close) as sink_close,
            pytest.raises(RuntimeError, match="pre_flight_failed: provider auth exploded"),
        ):
            orchestrator.run(config, graph=build_production_graph(config), payload_store=payload_store, run_id=run_id)

        assert source.load_started is False
        assert sink.results == []
        source_on_complete.assert_called_once()
        source_close.assert_called_once()
        transform_on_complete.assert_called_once()
        transform_close.assert_called_once()
        sink_on_complete.assert_called_once()
        sink_close.assert_called_once()

        factory = make_factory(landscape_db)
        run_row = factory.run_lifecycle.get_run(run_id)
        assert run_row is not None
        assert run_row.status == RunStatus.FAILED

        operations = factory.execution.get_operations_for_run(run_id)
        runtime_preflight_ops = [op for op in operations if op.operation_type == "runtime_preflight"]
        assert len(runtime_preflight_ops) == 1
        operation = runtime_preflight_ops[0]
        assert operation.node_id == transform.node_id
        assert operation.status == "failed"
        assert operation.error_message is not None
        assert "pre_flight_failed" in operation.error_message
        assert "provider auth exploded" in operation.error_message

    @pytest.mark.parametrize("configured", [True, False], ids=["settings", "defaults"])
    def test_invalid_json_preflight_reaches_source(self, landscape_db: LandscapeDB, payload_store, configured: bool) -> None:
        """L-184. The real OpenRouter decoder rejects attempt one, then source loading proceeds."""
        import httpx

        from elspeth.plugins.infrastructure.clients.llm import LLMClientError
        from elspeth.plugins.transforms.llm.providers.openrouter import _validate_chat_completion_response

        class Smoke(RuntimePreflightTransientTransform):
            determinism = Determinism.DETERMINISTIC

            def runtime_preflight(self, ctx: Any) -> None:
                self.preflight_attempts += 1
                reply = (
                    httpx.Response(200, content=b"{")
                    if self.preflight_attempts == 1
                    else httpx.Response(
                        200, json={"model": "example", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
                    )
                )
                try:
                    _validate_chat_completion_response(reply)
                except LLMClientError as exc:
                    raise RuntimePreflightFailedError(plugin_name=self.name, provider="openrouter", cause=exc) from exc

        source = LoadTrackingSource([{"value": 1}])
        transform = Smoke()
        transform.on_success = "default"
        sink = CollectSink()
        config = PipelineConfig(
            sources={"primary": as_source(source)}, transforms=[as_transform(transform)], sinks={"default": as_sink(sink)}
        )
        settings = (
            ElspethSettings(
                sources={"primary": SourceSettings(plugin="list", on_success="default")},
                sinks={"default": SinkSettings(plugin="collect", on_write_failure="discard")},
                retry=RetrySettings(max_attempts=2, initial_delay_seconds=0.01, max_delay_seconds=0.1),
            )
            if configured
            else None
        )
        try:
            Orchestrator(landscape_db).run(config, graph=build_production_graph(config), settings=settings, payload_store=payload_store)
        except RuntimePreflightFailedError:
            assert source.load_started, "malformed first reply stopped preflight"
            raise
        assert transform.preflight_attempts == 2
        assert source.load_started and sink.results == [{"value": 1}]

    def test_runtime_preflight_retries_transient_failures_before_source_load(
        self,
        landscape_db: LandscapeDB,
        payload_store,
    ) -> None:
        """Transient runtime preflight provider failures use the run retry policy."""
        source = LoadTrackingSource([{"value": 1}])
        transform = RuntimePreflightTransientTransform()
        transform.on_success = "default"
        sink = CollectSink()
        run_id = "run-runtime-preflight-retries-transient"

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={"default": as_sink(sink)},
        )
        settings = ElspethSettings(
            sources={"primary": SourceSettings(plugin="list", on_success="default")},
            sinks={"default": SinkSettings(plugin="collect", on_write_failure="discard")},
            retry=RetrySettings(max_attempts=2, initial_delay_seconds=0.01, max_delay_seconds=0.1),
        )

        orchestrator = Orchestrator(landscape_db)
        run_result = orchestrator.run(
            config,
            graph=build_production_graph(config),
            settings=settings,
            payload_store=payload_store,
            run_id=run_id,
        )

        assert run_result.status == RunStatus.COMPLETED
        assert transform.preflight_attempts == 2
        assert source.load_started is True
        assert sink.results == [{"value": 1}]

        factory = make_factory(landscape_db)
        operations = factory.execution.get_operations_for_run(run_id)
        runtime_preflight_ops = [op for op in operations if op.operation_type == "runtime_preflight"]
        assert len(runtime_preflight_ops) == 1
        operation = runtime_preflight_ops[0]
        assert operation.status == "completed"
        assert operation.output_data_ref is not None
        output_metadata = json.loads(payload_store.retrieve(operation.output_data_ref).decode("utf-8"))
        assert output_metadata == {
            "attempt_count": 2,
            "retry_count": 1,
            "retry_errors": [{"attempt": 0, "error_type": "RuntimePreflightFailedError"}],
        }

    def test_first_row_inferred_source_contract_persisted_before_processing_failure(self, landscape_db: LandscapeDB, payload_store) -> None:
        """A first-valid-row contract must reach run_sources before process_row can fail.

        Regression coverage for observed sources whose contract is unavailable
        when the source is recorded as ``loading``. The source boundary check
        fails after the row and token are stored. The stored contract explains that
        row, and the source ends as ``interrupted``: this run cannot be resumed.
        """
        source = ListSource([{"value": 1}], name="late_contract_source")
        source.declared_guaranteed_fields = frozenset({"required_field"})
        sink = CollectSink()
        run_id = "run-first-row-inferred-source-contract"

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={"default": as_sink(sink)},
        )
        graph = build_production_graph(config)
        source_node_id = graph.get_sources()[0]

        orchestrator = Orchestrator(landscape_db)
        with pytest.raises(SourceGuaranteedFieldsViolation, match="required_field"):
            orchestrator.run(config, graph=graph, payload_store=payload_store, run_id=run_id)

        with landscape_db.engine.connect() as conn:
            source_record = conn.execute(
                select(
                    run_sources_table.c.schema_contract_json,
                    run_sources_table.c.schema_contract_hash,
                    run_sources_table.c.lifecycle_state,
                )
                .where(run_sources_table.c.run_id == run_id)
                .where(run_sources_table.c.source_node_id == str(source_node_id))
            ).one()
            persisted_rows = conn.execute(
                select(rows_table.c.row_id).where(rows_table.c.run_id == run_id).where(rows_table.c.source_node_id == str(source_node_id))
            ).all()

        assert persisted_rows, "the regression must fail after source row persistence"
        assert source_record.schema_contract_json is not None
        assert source_record.schema_contract_hash == source.get_schema_contract().version_hash()
        assert source_record.lifecycle_state == "interrupted"

    def test_source_validation_error_after_transform_is_attributed_to_source_node(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Later generator-step validation errors must not inherit transform node_id."""
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        source = ValidationErrorAfterValidRowSource()
        transform = PassTransform()
        transform.on_success = "default"
        default_sink = CollectSink(name="default")
        quarantine_sink = CollectSink(name="quarantine")

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={
                "default": as_sink(default_sink),
                "quarantine": as_sink(quarantine_sink),
            },
        )

        orchestrator = Orchestrator(landscape_db)
        graph = build_production_graph(config)
        run_result = orchestrator.run(config, graph=graph, payload_store=payload_store)

        # Phase 2.2: rows_succeeded > 0 alongside rows_quarantined > 0 maps
        # to `completed_with_failures` under the presence-indicator predicate.
        assert run_result.status == RunStatus.COMPLETED_WITH_FAILURES
        assert run_result.rows_processed == 2
        assert run_result.rows_quarantined == 1
        assert len(default_sink.results) == 1
        assert len(quarantine_sink.results) == 1

        factory = make_factory(landscape_db)
        errors = factory.data_flow.get_validation_errors_for_run(run_result.run_id)
        assert len(errors) == 1
        assert errors[0].node_id == source.node_id
        assert errors[0].node_id != transform.node_id
        assert errors[0].error == "source parse failed on second row"

    def test_run_with_gate_routing(self, landscape_db: LandscapeDB, payload_store) -> None:
        from elspeth.core.config import GateSettings
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        # Config-driven gate: routes values > 50 to "high" sink, else to "default"
        threshold_gate = GateSettings(
            name="threshold",
            input="source_out",
            condition="row['value'] > 50",
            on_error="discard",
            routes={"true": "high", "false": "default"},
        )

        source = ListSource([{"value": 10}, {"value": 100}, {"value": 30}])
        default_sink = CollectSink(name="default")
        high_sink = CollectSink(name="high")

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={"default": as_sink(default_sink), "high": as_sink(high_sink)},
            gates=[threshold_gate],
        )

        orchestrator = Orchestrator(landscape_db)
        run_result = orchestrator.run(config, graph=build_production_graph(config), payload_store=payload_store)

        # ADR-019: gate route_to_sink is intentional MOVE provenance on top of
        # lifecycle SUCCESS. Gate-routed-only run -> COMPLETED.
        assert run_result.status == RunStatus.COMPLETED
        assert run_result.rows_succeeded == 3
        assert run_result.rows_routed_success == 3
        # value=10 and value=30 go to default, value=100 goes to high
        assert len(default_sink.results) == 2
        assert len(high_sink.results) == 1

    def test_nonterminal_coalesce_continues_to_downstream_gate(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Merged fork paths at a non-terminal coalesce must continue downstream."""
        from elspeth.core.config import CoalesceSettings, ElspethSettings, GateSettings
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        source = ListSource([{"value": 1}, {"value": 2}], on_success="source_sink")
        transform = PassTransform()
        output_sink = CollectSink(name="output")
        source_sink = CollectSink(name="source_sink")

        fork_gate = GateSettings(
            name="fork_gate",
            input="transform_out",
            condition="True",
            on_error="discard",
            routes={"true": "fork", "false": "output"},
            fork_to=["path_a", "path_b"],
        )
        terminal_gate = GateSettings(
            name="terminal_gate",
            input="merge_paths",
            condition="True",
            on_error="discard",
            routes={"true": "output", "false": "output"},
        )
        coalesce = CoalesceSettings(
            name="merge_paths",
            branches=["path_a", "path_b"],
            policy="require_all",
            merge="union",
        )
        runtime_coalesce = CoalesceSettings(
            name="merge_paths",
            branches=["path_a", "path_b"],
            policy="require_all",
            merge="union",
            on_success="output",
        )

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={
                "output": as_sink(output_sink),
                "source_sink": as_sink(source_sink),
            },
            gates=[fork_gate, terminal_gate],
            coalesce_settings=[coalesce],
        )

        settings = ElspethSettings(
            sources={"primary": {"plugin": "test", "on_success": "source_out", "options": {}}},
            sinks={
                "output": {"plugin": "test", "on_write_failure": "discard"},
                "source_sink": {"plugin": "test", "on_write_failure": "discard"},
            },
            gates=[fork_gate, terminal_gate],
            coalesce=[runtime_coalesce],
        )

        orchestrator = Orchestrator(landscape_db)
        run_result = orchestrator.run(
            config,
            graph=build_production_graph(config),
            settings=settings,
            payload_store=payload_store,
        )

        # ADR-019: gate route_to_sink is intentional MOVE provenance on top of
        # lifecycle SUCCESS. Gate-routed-only run -> COMPLETED.
        assert run_result.status == RunStatus.COMPLETED
        assert run_result.rows_processed == 2
        assert run_result.rows_succeeded == 2
        assert run_result.rows_routed_success == 2
        assert len(output_sink.results) == 2
        assert len(source_sink.results) == 0

    def test_traversal_context_keeps_nonterminal_coalesce_in_graph_step_order(self, landscape_db: LandscapeDB) -> None:
        """Traversal context must preserve graph step order for non-terminal coalesce nodes."""
        from elspeth.contracts.types import CoalesceName, GateName
        from elspeth.core.config import CoalesceSettings, GateSettings
        from elspeth.engine.orchestrator import PipelineConfig
        from elspeth.engine.orchestrator.graph_wiring import (
            assign_plugin_node_ids,
            build_dag_traversal_context,
        )

        source = ListSource([{"value": 1}], on_success="source_sink")
        transform = PassTransform()
        output_sink = CollectSink(name="output")
        source_sink = CollectSink(name="source_sink")

        fork_gate = GateSettings(
            name="fork_gate",
            input="transform_out",
            condition="True",
            on_error="discard",
            routes={"true": "fork", "false": "output"},
            fork_to=["path_a", "path_b"],
        )
        terminal_gate = GateSettings(
            name="terminal_gate",
            input="merge_paths",
            condition="True",
            on_error="discard",
            routes={"true": "output", "false": "output"},
        )
        coalesce = CoalesceSettings(
            name="merge_paths",
            branches=["path_a", "path_b"],
            policy="require_all",
            merge="union",
        )

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={
                "output": as_sink(output_sink),
                "source_sink": as_sink(source_sink),
            },
            gates=[fork_gate, terminal_gate],
            coalesce_settings=[coalesce],
        )
        graph = build_production_graph(config)

        source_id = graph.get_sources()[0]
        assert source_id is not None

        assign_plugin_node_ids(
            sources=config.sources,
            transforms=config.transforms,
            sinks=config.sinks,
            source_id_map={"primary": source_id},
            transform_id_map=graph.get_transform_id_map(),
            sink_id_map=graph.get_sink_id_map(),
            aggregation_node_ids=frozenset(graph.get_aggregation_id_map().values()),
        )

        graph_step_map = graph.build_step_map()
        coalesce_node_id = graph.get_coalesce_id_map()[CoalesceName("merge_paths")]
        downstream_gate_node_id = graph.get_config_gate_id_map()[GateName("terminal_gate")]
        assert graph_step_map[coalesce_node_id] < graph_step_map[downstream_gate_node_id]

        traversal = build_dag_traversal_context(
            graph=graph,
            config=config,
            config_gate_id_map=graph.get_config_gate_id_map(),
        )
        assert traversal.node_step_map[coalesce_node_id] == graph_step_map[coalesce_node_id]
        assert traversal.node_step_map[downstream_gate_node_id] == graph_step_map[downstream_gate_node_id]
        assert traversal.node_step_map[coalesce_node_id] < traversal.node_step_map[downstream_gate_node_id]


class TestOrchestratorMultipleTransforms:
    """Test pipelines with multiple transforms."""

    def test_run_multiple_transforms_in_sequence(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Test that multiple transforms execute in order."""
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        source = ListSource([{"value": 5}])
        transform1 = AddOneTransform()
        transform2 = MultiplyTwoTransform()
        transform2.on_success = "default"
        sink = CollectSink()

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform1), as_transform(transform2)],
            sinks={"default": as_sink(sink)},
        )

        orchestrator = Orchestrator(landscape_db)
        run_result = orchestrator.run(config, graph=build_production_graph(config), payload_store=payload_store)

        assert run_result.status == RunStatus.COMPLETED
        assert len(sink.results) == 1
        # (5 + 1) * 2 = 12
        assert sink.results[0]["value"] == 12


class TestOrchestratorEmptyPipeline:
    """Test edge cases."""

    def test_run_no_transforms(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Test pipeline with source directly to sink."""
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        source = ListSource([{"value": 99}])
        sink = CollectSink()

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={"default": as_sink(sink)},
        )

        orchestrator = Orchestrator(landscape_db)
        run_result = orchestrator.run(config, graph=build_production_graph(config), payload_store=payload_store)

        assert run_result.status == RunStatus.COMPLETED
        assert run_result.rows_processed == 1
        assert len(sink.results) == 1
        assert sink.results[0] == {"value": 99}

    def test_run_empty_source(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Test pipeline with no rows from source."""
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        source = ListSource([])  # Empty source
        transform = PassTransform()
        transform.on_success = "default"
        sink = CollectSink()

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={"default": as_sink(sink)},
        )

        orchestrator = Orchestrator(landscape_db)
        run_result = orchestrator.run(config, graph=build_production_graph(config), payload_store=payload_store)

        # Phase 2.2: status taxonomy now distinguishes this shape as EMPTY.
        assert run_result.status == RunStatus.EMPTY
        assert run_result.rows_processed == 0
        assert len(sink.results) == 0

    def test_flexible_source_contract_persisted_when_all_rows_quarantined(self, landscape_db: LandscapeDB, tmp_path, payload_store) -> None:
        """All-invalid FLEXIBLE runs still persist declared run contract."""
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
        from elspeth.plugins.sources.json_source import JSONSource

        json_file = tmp_path / "all_invalid.json"
        json_file.write_text('[{"id": "bad"}, {"id": "still_bad"}]')

        source = JSONSource(
            {
                "path": str(json_file),
                "schema": {"mode": "flexible", "fields": ["id: int"]},
                "on_validation_failure": "quarantine",
            }
        )
        default_sink = CollectSink(name="default")
        quarantine_sink = CollectSink(name="quarantine")

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={
                "default": as_sink(default_sink),
                "quarantine": as_sink(quarantine_sink),
            },
        )

        orchestrator = Orchestrator(landscape_db)
        run_result = orchestrator.run(config, graph=build_production_graph(config), payload_store=payload_store)

        # All rows fail source validation and are quarantined. Per the three-tier
        # trust model (docs/guides/data-trust-and-error-handling.md §The Three-Tier
        # Trust Model), Tier-3 quarantine is a clean terminal
        # outcome — the pipeline made a deliberate classification on every
        # row. With ``terminal_clean_indicator`` satisfied via quarantine
        # and no uncaught ``failure_indicator``, the predicate returns
        # COMPLETED_WITH_FAILURES rather than FAILED.
        assert run_result.status == RunStatus.COMPLETED_WITH_FAILURES
        assert run_result.rows_processed == 2
        assert run_result.rows_quarantined == 2
        assert len(default_sink.results) == 0
        assert len(quarantine_sink.results) == 2

        # Per ADR-025 §3 Decision 5 (G6) schema contracts live exclusively in
        # ``run_sources``; the single-source assertion below reads through that
        # surface (the deleted run-level singleton was the asymmetry that
        # elspeth-97bfe206bb resolved).
        factory = make_factory(landscape_db)
        source_records = factory.run_lifecycle.get_run_source_resume_records(run_result.run_id)
        assert len(source_records) == 1
        contract = next(iter(source_records.values())).schema_contract
        assert contract.mode == "FLEXIBLE"
        assert contract.locked is True
        assert [field.normalized_name for field in contract.fields] == ["id"]


class TestOrchestratorAcceptsGraph:
    """Orchestrator accepts ExecutionGraph parameter."""

    def test_orchestrator_uses_graph_node_ids(self, landscape_db: LandscapeDB, plugin_manager, payload_store) -> None:
        """Orchestrator uses node IDs from graph, not generated IDs."""
        from elspeth.core.config import ElspethSettings, SinkSettings, SourceSettings
        from elspeth.core.dag import ExecutionGraph
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        # Build config and graph from settings
        settings = ElspethSettings(
            sources={
                "primary": SourceSettings(
                    plugin="csv",
                    on_success="output",
                    options={
                        "path": "test.csv",
                        "on_validation_failure": "discard",
                        "schema": {"mode": "observed"},
                    },
                )
            },
            sinks={
                "output": SinkSettings(
                    plugin="json", on_write_failure="discard", options={"path": "output.json", "schema": {"mode": "observed"}}
                )
            },
        )
        plugins = instantiate_plugins_from_config(settings)

        graph = ExecutionGraph.from_plugin_instances(
            sources=plugins.sources,
            source_settings_map=plugins.source_settings_map,
            transforms=plugins.transforms,
            sinks=plugins.sinks,
            aggregations=plugins.aggregations,
            gates=list(settings.gates),
            coalesce_settings=settings.coalesce,
        )

        source = _NodeIdRecordingSource(name="csv", on_success="output")
        sink = _NodeIdRecordingSink(name="csv")

        pipeline_config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={"output": as_sink(sink)},
        )

        orchestrator = Orchestrator(landscape_db)
        orchestrator.run(pipeline_config, graph=graph, payload_store=payload_store)

        # Verify orchestrator called the node_id setter with correct value from graph
        expected_source_id = graph.get_sources()[0]
        assert source.node_id_assignments == [expected_source_id]

        # Verify sink node_id was set with correct value from graph's sink_id_map
        sink_id_map = graph.get_sink_id_map()
        expected_sink_id = sink_id_map[SinkName("output")]
        assert sink.node_id_assignments == [expected_sink_id]

    def test_orchestrator_assigns_unique_node_ids_to_multiple_sinks(self, landscape_db: LandscapeDB, plugin_manager, payload_store) -> None:
        """Each sink should get a unique node_id from the graph, not shared."""
        from elspeth.core.config import ElspethSettings, SinkSettings, SourceSettings
        from elspeth.core.dag import ExecutionGraph
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        # Build config with MULTIPLE sinks
        settings = ElspethSettings(
            sources={
                "primary": SourceSettings(
                    plugin="csv",
                    on_success="output_a",
                    options={
                        "path": "test.csv",
                        "on_validation_failure": "discard",
                        "schema": {"mode": "observed"},
                    },
                )
            },
            sinks={
                "output_a": SinkSettings(
                    plugin="json", on_write_failure="discard", options={"path": "a.json", "schema": {"mode": "observed"}}
                ),
                "output_b": SinkSettings(
                    plugin="json", on_write_failure="discard", options={"path": "b.json", "schema": {"mode": "observed"}}
                ),
            },
        )
        plugins = instantiate_plugins_from_config(settings)

        graph = ExecutionGraph.from_plugin_instances(
            sources=plugins.sources,
            source_settings_map=plugins.source_settings_map,
            transforms=plugins.transforms,
            sinks=plugins.sinks,
            aggregations=plugins.aggregations,
            gates=list(settings.gates),
            coalesce_settings=settings.coalesce,
        )

        source = _NodeIdRecordingSource(name="csv", on_success="output_a")
        sink_a = _NodeIdRecordingSink(name="output_a")
        sink_b = _NodeIdRecordingSink(name="output_b")

        pipeline_config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={"output_a": as_sink(sink_a), "output_b": as_sink(sink_b)},
        )

        orchestrator = Orchestrator(landscape_db)
        orchestrator.run(pipeline_config, graph=graph, payload_store=payload_store)

        # Verify each sink got a unique node_id from the graph
        sink_id_map = graph.get_sink_id_map()
        expected_sink_a_id = sink_id_map[SinkName("output_a")]
        expected_sink_b_id = sink_id_map[SinkName("output_b")]

        assert source.node_id_assignments == [graph.get_sources()[0]]
        assert sink_a.node_id_assignments == [expected_sink_a_id]
        assert sink_b.node_id_assignments == [expected_sink_b_id]

        # Verify node IDs are different
        assert expected_sink_a_id != expected_sink_b_id, "Sinks should have unique node IDs"

    def test_orchestrator_run_accepts_graph(self, landscape_db: LandscapeDB) -> None:
        """Orchestrator.run() accepts graph parameter."""
        import inspect

        from elspeth.core.dag import ExecutionGraph
        from elspeth.engine.orchestrator import Orchestrator

        # Build a simple graph
        graph = ExecutionGraph()
        schema_config = {"schema": {"mode": "observed"}}
        graph.add_node("source_1", node_type=NodeType.SOURCE, plugin_name="csv", config=schema_config)
        graph.add_node("sink_1", node_type=NodeType.SINK, plugin_name="csv", config=schema_config)
        graph.add_edge("source_1", "sink_1", label="continue", mode=RoutingMode.MOVE)

        orchestrator = Orchestrator(landscape_db)

        # Should accept graph parameter (signature check)
        sig = inspect.signature(orchestrator.run)
        assert "graph" in sig.parameters

    def test_orchestrator_run_requires_graph(self, landscape_db: LandscapeDB, payload_store) -> None:
        """Orchestrator.run() raises ValueError if graph is None."""
        from elspeth.engine.orchestrator import Orchestrator, PipelineConfig

        source = ListSource([])
        sink = CollectSink()

        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[],
            sinks={"default": as_sink(sink)},
        )

        orchestrator = Orchestrator(landscape_db)

        # graph=None should raise ValueError
        with pytest.raises(OrchestrationInvariantError, match="ExecutionGraph is required"):
            orchestrator.run(config, graph=None, payload_store=payload_store)
