# tests/unit/engine/orchestrator/test_finalize_source_iteration.py
"""Tests for _finalize_source_iteration context restoration.

Verifies that post-loop finalization restores BOTH ctx.node_id and
ctx.operation_id to source-scoped values, preventing audit misattribution.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.types import NodeID
from elspeth.engine.orchestrator.core import Orchestrator
from elspeth.engine.orchestrator.run_state import LoopContext
from elspeth.engine.orchestrator.source_stream import SourceEnd
from elspeth.engine.orchestrator.types import (
    ExecutionCounters,
)
from tests.fixtures.landscape import make_landscape_db

_TOKEN = CoordinationToken(run_id="test-run", worker_id="worker:test-run:test", leader_epoch=1)


def _make_orchestrator() -> Orchestrator:
    """Create an Orchestrator with minimal dependencies."""
    return Orchestrator(make_landscape_db())


class _CallRecorder:
    def __init__(self, return_value: Any = None) -> None:
        self.return_value = return_value
        self.call_args: tuple[tuple[Any, ...], dict[str, Any]] | None = None
        self.call_args_list: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.call_args = (args, kwargs)
        self.call_args_list.append(self.call_args)
        return self.return_value

    @property
    def call_count(self) -> int:
        return len(self.call_args_list)

    def assert_called_once(self) -> None:
        assert self.call_count == 1

    def assert_not_called(self) -> None:
        assert self.call_count == 0

    def assert_called_once_with(self, *args: Any, **kwargs: Any) -> None:
        self.assert_called_once()
        assert self.call_args == (args, kwargs)


class _OutputSchemaDouble:
    def model_json_schema(self) -> dict[str, Any]:
        return {}


class _ActiveSourceDouble:
    name = "test-source"
    output_schema = _OutputSchemaDouble()

    def __init__(self) -> None:
        self.config: dict[str, Any] = {}
        self.field_resolution: tuple[dict[str, str], str | None] | None = None

    def get_field_resolution(self) -> tuple[dict[str, str], str | None] | None:
        return self.field_resolution

    def get_schema_contract(self) -> None:
        return None


class _ConfigDouble:
    def __init__(self) -> None:
        self.aggregation_settings: dict[str, Any] = {}
        self.sinks: dict[str, Any] = {}
        self.escalation_fixpoint_bound = 1_000


class _ProcessorDouble:
    run_id = "test-run"
    row_union_executor = None
    collector_executor = None

    def __init__(self) -> None:
        self.get_aggregation_buffer_count = _CallRecorder(0)
        self.count_unquiesced_scheduler_work = _CallRecorder(0)
        self.summarize_unquiesced_scheduler_work = _CallRecorder(())
        self.run_barrier_intake = _CallRecorder([])
        self.has_blocked_barrier_work = _CallRecorder(False)
        self.owes_escalation = _CallRecorder(False)


class _RunLifecycleDouble:
    def __init__(self) -> None:
        self.record_source_field_resolution = _CallRecorder()
        self.record_run_source = _CallRecorder()


class _RecorderFactoryDouble:
    def __init__(self) -> None:
        self.run_lifecycle = _RunLifecycleDouble()


class _CoalesceExecutorSentinel:
    pass


class _RowUnionExecutorSentinel:
    pass


class _AggregationSettingSentinel:
    pass


def _make_active_source() -> _ActiveSourceDouble:
    """Active-source stand-in that satisfies _record_run_source_lifecycle.

    The exhausted, non-interrupted finalization path records source lifecycle,
    which probes ``get_field_resolution()`` (unpacked as a 2-tuple), serialises
    ``output_schema.model_json_schema()`` via ``json.dumps``, and hashes
    ``config`` via ``stable_hash``. These tests assert on context restoration
    and flush gating — not on the recorded lifecycle — so empty/None evidence
    is sufficient and honest.
    """
    return _ActiveSourceDouble()


def _make_loop_ctx(ctx: PluginContext, *, coalesce_executor: _CoalesceExecutorSentinel | None = None) -> LoopContext:
    """Build minimal LoopContext for finalization tests.

    Config has empty aggregation_settings and sinks, and coalesce_executor
    is None — so aggregation/coalesce flush branches are no-ops on both
    the interrupted and normal-exit paths.
    """
    config = _ConfigDouble()
    processor = _ProcessorDouble()
    return LoopContext(
        counters=ExecutionCounters(),
        pending_tokens={},
        processor=processor,
        ctx=ctx,
        config=config,
        agg_transform_lookup=MappingProxyType({}),
        coalesce_executor=coalesce_executor,
        coalesce_node_map=MappingProxyType({}),
    )


class TestFinalizeFieldResolutionRerecord:
    """finalize_source_iteration re-records the field-resolution union at EOF.

    Regression (elspeth-fb108a77c9): the EOF path was gated on "not yet
    recorded", so sparse sources that extended the mapping after row 1 never
    refreshed the run-level overwrite UPDATE. The finalizer now re-records
    unconditionally, skipping the write (and its telemetry) only when the
    mapping is unchanged from the provisional first-row snapshot.
    """

    def _finalize(
        self,
        source: _ActiveSourceDouble,
        recorded: tuple[dict[str, str], str | None] | None,
    ) -> _RecorderFactoryDouble:
        ctx = PluginContext(
            run_id="test-run",
            config={},
            node_id="source-node",
            operation_id=None,
        )
        orchestrator = _make_orchestrator()
        loop_ctx = _make_loop_ctx(ctx)
        factory = _RecorderFactoryDouble()
        orchestrator._source_driver.finalize_source_iteration(
            loop_ctx,
            factory=factory,
            source_id=NodeID("source-node"),
            active_source_name="rows",
            source_operation_id="op-source-load",
            recorded_field_resolution=recorded,
            schema_contract_recorded=True,
            source_end=SourceEnd(None),
            interrupted_by_shutdown=False,
            flush_end_of_input=False,
            active_source=source,
            coordination_token=_TOKEN,
            check_coordination_latch=None,
        )
        return factory

    def test_grown_union_is_rerecorded_at_eof(self) -> None:
        source = _make_active_source()
        union = {"id": "id", "Extra Field": "extra_field"}
        source.field_resolution = (union, "v1")

        factory = self._finalize(source, recorded=({"id": "id"}, "v1"))

        factory.run_lifecycle.record_source_field_resolution.assert_called_once_with(
            resolution_mapping=union,
            normalization_version="v1",
            coordination_token=_TOKEN,
        )

    def test_unchanged_mapping_is_not_rewritten(self) -> None:
        source = _make_active_source()
        snapshot = ({"id": "id"}, "v1")
        source.field_resolution = snapshot

        factory = self._finalize(source, recorded=snapshot)

        factory.run_lifecycle.record_source_field_resolution.assert_not_called()

    def test_empty_loop_source_still_records_once_at_finalize(self) -> None:
        """Header-only sources where the loop never ran keep their single record."""
        source = _make_active_source()
        source.field_resolution = ({"id": "id"}, "v1")

        factory = self._finalize(source, recorded=None)

        factory.run_lifecycle.record_source_field_resolution.assert_called_once()


@pytest.mark.parametrize("discard", [False, True])
def test_finalize_publishes_first_contract_without_a_valid_delivery(discard: bool) -> None:
    from tests.fixtures.landscape import make_recorder_with_run
    from tests.fixtures.plugins import ListSource
    from tests.unit.core.landscape.test_run_source_integrity import _record_end, _refusal
    from tests.unit.engine.test_processor import _make_contract

    with make_landscape_db() as db:
        setup = make_recorder_with_run(db=db, run_id="test-run", source_node_id="source-node", source_plugin_name="csv")
        _record_end(setup, "loading", None)
        if discard:
            _refusal(setup, "invalid record")
        ctx = PluginContext(run_id=setup.run_id, config={}, node_id=setup.source_node_id)
        source = ListSource([], name="csv")
        contract = _make_contract()
        source._schema_contract = contract
        Orchestrator(db)._source_driver.finalize_source_iteration(
            _make_loop_ctx(ctx),
            factory=setup.factory,
            source_id=NodeID(setup.source_node_id),
            active_source_name="orders",
            source_operation_id=None,
            recorded_field_resolution=None,
            schema_contract_recorded=False,
            source_end=SourceEnd(None),
            interrupted_by_shutdown=False,
            flush_end_of_input=False,
            active_source=source,
            coordination_token=setup.coordination_token,
            check_coordination_latch=None,
        )
        assert ctx.contract is contract
        assert setup.data_flow.get_node_contracts(setup.run_id, setup.source_node_id) == (None, contract)
        saved = setup.run_lifecycle.get_run_source_resume_records(setup.run_id)[setup.source_node_id]
        assert saved.schema_contract == contract and saved.lifecycle_state == "exhausted"


class TestFinalizeSourceIterationContext:
    """Verify _finalize_source_iteration restores both node_id and operation_id."""

    def test_node_id_restored_after_shutdown_interrupt(self) -> None:
        """ctx.node_id must be restored to source_id after shutdown break.

        Bug: _finalize_source_iteration restores ctx.operation_id but not
        ctx.node_id. After the iteration loop, ctx.node_id still points
        to whatever the last transform was. Post-loop audit operations
        are then misattributed to the wrong node.
        """
        source_id = NodeID("source-node-001")
        source_operation_id = "op-source-load-001"

        ctx = PluginContext(
            run_id="test-run",
            config={},
            node_id="transform-residue-should-be-overwritten",
            operation_id=None,
        )

        orchestrator = _make_orchestrator()
        loop_ctx = _make_loop_ctx(ctx)

        orchestrator._source_driver.finalize_source_iteration(
            loop_ctx,
            factory=_RecorderFactoryDouble(),
            source_id=source_id,
            active_source_name="source-node-001",
            source_operation_id=source_operation_id,
            recorded_field_resolution=None,
            schema_contract_recorded=True,
            source_end=None,
            interrupted_by_shutdown=True,
            flush_end_of_input=False,
            active_source=_make_active_source(),
            coordination_token=_TOKEN,
            check_coordination_latch=None,
        )

        assert ctx.node_id == source_id, (
            f"ctx.node_id should be '{source_id}' but was '{ctx.node_id}' — audit operations after source iteration would be misattributed"
        )
        assert ctx.operation_id == source_operation_id

    def test_node_id_restored_on_normal_exit(self) -> None:
        """ctx.node_id must also be restored on normal (non-interrupted) exit."""
        source_id = NodeID("source-node-002")
        source_operation_id = "op-source-load-002"

        ctx = PluginContext(
            run_id="test-run",
            config={},
            node_id="transform-residue",
            operation_id=None,
        )

        orchestrator = _make_orchestrator()
        loop_ctx = _make_loop_ctx(ctx)

        orchestrator._source_driver.finalize_source_iteration(
            loop_ctx,
            factory=_RecorderFactoryDouble(),
            source_id=source_id,
            active_source_name="source-node-002",
            source_operation_id=source_operation_id,
            recorded_field_resolution=None,
            schema_contract_recorded=True,
            source_end=SourceEnd(None),
            interrupted_by_shutdown=False,
            flush_end_of_input=True,
            active_source=_make_active_source(),
            coordination_token=_TOKEN,
            check_coordination_latch=None,
        )

        assert ctx.node_id == source_id
        assert ctx.operation_id == source_operation_id

    def test_coalesce_flush_is_skipped_for_source_local_finalization(self) -> None:
        """Multi-source source completion is not global end-of-input."""
        ctx = PluginContext(
            run_id="test-run",
            config={},
            node_id="transform-residue",
            operation_id=None,
        )
        orchestrator = _make_orchestrator()
        coalesce_executor = _CoalesceExecutorSentinel()
        loop_ctx = _make_loop_ctx(ctx, coalesce_executor=coalesce_executor)

        # Slice 3 re-pin: the EOF flush moved behind run_end_of_input_barrier_flush
        # (orchestrator/leader_drain.py), so the seam lives in that module now.
        with patch("elspeth.engine.orchestrator.leader_drain.flush_coalesce_pending") as flush_coalesce:
            orchestrator._source_driver.finalize_source_iteration(
                loop_ctx,
                factory=_RecorderFactoryDouble(),
                source_id=NodeID("source-orders"),
                active_source_name="orders",
                source_operation_id="op-source-load-orders",
                recorded_field_resolution=None,
                schema_contract_recorded=True,
                source_end=SourceEnd(None),
                interrupted_by_shutdown=False,
                flush_end_of_input=False,
                active_source=_make_active_source(),
                coordination_token=_TOKEN,
                check_coordination_latch=None,
            )

        flush_coalesce.assert_not_called()

    def test_coalesce_flush_runs_at_true_end_of_input(self) -> None:
        """Final source completion owns run-global coalesce flushing."""
        ctx = PluginContext(
            run_id="test-run",
            config={},
            node_id="transform-residue",
            operation_id=None,
        )
        orchestrator = _make_orchestrator()
        coalesce_executor = _CoalesceExecutorSentinel()
        loop_ctx = _make_loop_ctx(ctx, coalesce_executor=coalesce_executor)

        # Slice 3 re-pin: the EOF flush moved behind run_end_of_input_barrier_flush
        # (orchestrator/leader_drain.py), so the seam lives in that module now.
        with patch("elspeth.engine.orchestrator.leader_drain.flush_coalesce_pending") as flush_coalesce:
            orchestrator._source_driver.finalize_source_iteration(
                loop_ctx,
                factory=_RecorderFactoryDouble(),
                source_id=NodeID("source-refunds"),
                active_source_name="refunds",
                source_operation_id="op-source-load-refunds",
                recorded_field_resolution=None,
                schema_contract_recorded=True,
                source_end=SourceEnd(None),
                interrupted_by_shutdown=False,
                flush_end_of_input=True,
                active_source=_make_active_source(),
                coordination_token=_TOKEN,
                check_coordination_latch=None,
            )

        flush_coalesce.assert_called_once()

    def test_row_union_flush_runs_at_true_end_of_input_without_other_barriers(self) -> None:
        """A row_union-only pipeline must enter the EOF barrier flush."""
        ctx = PluginContext(
            run_id="test-run",
            config={},
            node_id="transform-residue",
            operation_id=None,
        )
        orchestrator = _make_orchestrator()
        loop_ctx = _make_loop_ctx(ctx)
        row_union_executor = _RowUnionExecutorSentinel()
        loop_ctx.processor.row_union_executor = row_union_executor

        with patch("elspeth.engine.orchestrator.leader_drain.flush_row_union_pending") as flush_row_union:
            orchestrator._source_driver.finalize_source_iteration(
                loop_ctx,
                factory=_RecorderFactoryDouble(),
                source_id=NodeID("source-refunds"),
                active_source_name="refunds",
                source_operation_id="op-source-load-refunds",
                recorded_field_resolution=None,
                schema_contract_recorded=True,
                source_end=SourceEnd(None),
                interrupted_by_shutdown=False,
                flush_end_of_input=True,
                active_source=_make_active_source(),
                coordination_token=_TOKEN,
                check_coordination_latch=None,
            )

        flush_row_union.assert_called_once()
        call = flush_row_union.call_args.kwargs
        assert call["row_union_executor"] is row_union_executor
        assert call["processor"] is loop_ctx.processor
        assert call["counters"] is loop_ctx.counters
        assert call["ctx"].run_id == "test-run"
        assert call["ctx"].node_id == "source-refunds"
        assert call["ctx"].operation_id == "op-source-load-refunds"

    def test_aggregation_flush_is_skipped_for_source_local_finalization(self) -> None:
        """Multi-source source completion must not flush shared aggregations."""
        ctx = PluginContext(
            run_id="test-run",
            config={},
            node_id="transform-residue",
            operation_id=None,
        )
        orchestrator = _make_orchestrator()
        loop_ctx = _make_loop_ctx(ctx)
        loop_ctx.config.aggregation_settings = {"aggregation_total_amounts": _AggregationSettingSentinel()}

        # Slice 3 re-pin: the EOF flush moved behind run_end_of_input_barrier_flush
        # (orchestrator/leader_drain.py), so the seam lives in that module now.
        with patch("elspeth.engine.orchestrator.leader_drain.flush_remaining_aggregation_buffers") as flush_aggregation:
            orchestrator._source_driver.finalize_source_iteration(
                loop_ctx,
                factory=_RecorderFactoryDouble(),
                source_id=NodeID("source-orders"),
                active_source_name="orders",
                source_operation_id="op-source-load-orders",
                recorded_field_resolution=None,
                schema_contract_recorded=True,
                source_end=SourceEnd(None),
                interrupted_by_shutdown=False,
                flush_end_of_input=False,
                active_source=_make_active_source(),
                coordination_token=_TOKEN,
                check_coordination_latch=None,
            )

        flush_aggregation.assert_not_called()

    def test_aggregation_flush_runs_at_true_end_of_input(self) -> None:
        """Final source completion owns run-global aggregation flushing."""
        ctx = PluginContext(
            run_id="test-run",
            config={},
            node_id="transform-residue",
            operation_id=None,
        )
        orchestrator = _make_orchestrator()
        loop_ctx = _make_loop_ctx(ctx)
        loop_ctx.config.aggregation_settings = {"aggregation_total_amounts": _AggregationSettingSentinel()}

        # Slice 3 re-pin: the EOF flush moved behind run_end_of_input_barrier_flush
        # (orchestrator/leader_drain.py), so the seam lives in that module now.
        with patch("elspeth.engine.orchestrator.leader_drain.flush_remaining_aggregation_buffers") as flush_aggregation:
            flush_aggregation.return_value = ExecutionCounters().to_flush_result()
            orchestrator._source_driver.finalize_source_iteration(
                loop_ctx,
                factory=_RecorderFactoryDouble(),
                source_id=NodeID("source-refunds"),
                active_source_name="refunds",
                source_operation_id="op-source-load-refunds",
                recorded_field_resolution=None,
                schema_contract_recorded=True,
                source_end=SourceEnd(None),
                interrupted_by_shutdown=False,
                flush_end_of_input=True,
                active_source=_make_active_source(),
                coordination_token=_TOKEN,
                check_coordination_latch=None,
            )

        flush_aggregation.assert_called_once()
        loop_ctx.processor.get_aggregation_buffer_count.assert_called_once_with(NodeID("aggregation_total_amounts"))
