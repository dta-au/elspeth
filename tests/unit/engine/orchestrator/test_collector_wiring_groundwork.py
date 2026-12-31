"""Collector executor groundwork (WS3+WS4 integration phase 1, C0 / META-29).

Everything a collector-bearing graph needs BEFORE the hard refusal lifts:
the graph's transform-instance accessor, traversal classification of the
collector node, plugin-backed audit metadata for it, and the processor
factory's leader/follower wiring plus its fail-closed settings guards. None
of this makes a collector run — the refusal in ``graph_registration.py``
still stands until the lift commit — but every piece here is exercised
against a REAL built graph, not a stub.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts.config import RuntimeConcurrencyConfig, RuntimeRetryConfig, RuntimeTelemetryConfig
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.enums import NodeType, RoutingMode
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.identity import TokenInfo
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose, SinkEffectInputKind
from elspeth.contracts.types import CoalesceName, CollectorName, NodeID, RowUnionName
from elspeth.core.config import CoalesceSettings, ElspethSettings, RowUnionSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.barrier_coordination import BarrierJournalRestoreContext
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import PipelineConfig, processor_factory
from elspeth.engine.orchestrator.follower import build_follower_processor
from elspeth.engine.orchestrator.graph_wiring import assign_plugin_node_ids, build_dag_traversal_context, load_edge_map
from elspeth.engine.orchestrator.landscape_registration import resolve_node_audit_metadata
from elspeth.engine.orchestrator.preflight import (
    assemble_and_validate_pipeline_config,
    execution_sink_bindings_for_runtime,
    execution_sinks_for_runtime,
    sink_effect_modes_from_runtime_bindings,
    validate_pipeline_sink_effect_capabilities,
)
from elspeth.engine.orchestrator.processor_factory import ProcessorFactory, build_row_processor
from elspeth.engine.processor import CollectorRelease
from elspeth.engine.scheduler_drain import ProcessorMode
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config
from elspeth.telemetry.manager import TelemetryManager
from tests.fixtures.base_classes import create_observed_contract
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run, register_test_node
from tests.fixtures.stores import MockPayloadStore

_ONE_COLLECTOR_YAML = """
sources:
  main:
    plugin: csv
    on_success: rows
    options:
      path: in.csv
      on_validation_failure: discard
      schema:
        mode: observed
transforms:
  - name: explode
    plugin: json_explode
    input: rows
    on_success: pages
    on_error: discard
    options:
      array_field: items
      schema:
        mode: observed
collectors:
  - name: page_stitcher
    plugin: batch_stats
    input: pages
    on_success: out
    options:
      value_field: item
      schema:
        mode: observed
scopes:
  - name: document_pages
    opener: explode
    closer: page_stitcher
    policy: require_all
sinks:
  out:
    plugin: json
    options:
      path: out.json
      schema:
        mode: observed
    on_write_failure: discard
"""

_TWO_COLLECTOR_YAML = """
sources:
  main:
    plugin: csv
    on_success: rows
    options:
      path: in.csv
      on_validation_failure: discard
      schema:
        mode: observed
transforms:
  - name: explode_a
    plugin: json_explode
    input: rows
    on_success: pages_a
    on_error: discard
    options:
      array_field: items
      schema:
        mode: observed
  - name: explode_b
    plugin: json_explode
    input: mid
    on_success: pages_b
    on_error: discard
    options:
      array_field: items
      schema:
        mode: observed
collectors:
  - name: stitch_a
    plugin: batch_stats
    input: pages_a
    on_success: mid
    options:
      value_field: item
      schema:
        mode: observed
  - name: stitch_b
    plugin: batch_stats
    input: pages_b
    on_success: out
    options:
      value_field: item
      schema:
        mode: observed
scopes:
  - name: scope_a
    opener: explode_a
    closer: stitch_a
    policy: require_all
  - name: scope_b
    opener: explode_b
    closer: stitch_b
    policy: require_all
sinks:
  out:
    plugin: json
    options:
      path: out.json
      schema:
        mode: observed
    on_write_failure: discard
"""

# Two last closers of each kind, each with a sink of its own.
_TWO_SINKS_YAML = """
sources:
  main:
    plugin: csv
    on_success: rows
    options:
      path: in.csv
      on_validation_failure: discard
      schema: {mode: observed}
gates:
  - name: kind
    input: rows
    condition: "row['id'] > 2"
    on_error: discard
    routes: {"true": plain, "false": document}
  - name: which_plain
    input: plain
    condition: "row['id'] > 3"
    on_error: discard
    routes: {"true": plain_one, "false": plain_two}
  - name: fork_one
    input: plain_one
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [one_a, one_b]
  - name: fork_two
    input: plain_two
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [two_a, two_b]
  - name: which_document
    input: document
    condition: "row['id'] > 1"
    on_error: discard
    routes: {"true": document_one, "false": document_two}
transforms:
  - name: explode_one
    plugin: json_explode
    input: document_one
    on_success: pages_one
    on_error: discard
    options:
      array_field: items
      schema: {mode: observed}
  - name: explode_two
    plugin: json_explode
    input: document_two
    on_success: pages_two
    on_error: discard
    options:
      array_field: items
      schema: {mode: observed}
coalesce:
  - name: merge_one
    branches: {one_a: one_a, one_b: one_b}
    policy: require_all
    merge: nested
    on_success: first
  - name: merge_two
    branches: {two_a: two_a, two_b: two_b}
    policy: require_all
    merge: nested
    on_success: second
collectors:
  - name: stitch_one
    plugin: batch_stats
    input: pages_one
    on_success: first
    options:
      value_field: item
      schema: {mode: observed}
  - name: stitch_two
    plugin: batch_stats
    input: pages_two
    on_success: second
    options:
      value_field: item
      schema: {mode: observed}
scopes:
  - name: scope_one
    opener: explode_one
    closer: stitch_one
    policy: require_all
  - name: scope_two
    opener: explode_two
    closer: stitch_two
    policy: require_all
sinks:
  first:
    plugin: json
    options:
      path: first.json
      schema: {mode: observed}
    on_write_failure: discard
  second:
    plugin: json
    options:
      path: second.json
      schema: {mode: observed}
    on_write_failure: discard
"""

# Every kind of closer and an aggregation: a last coalesce, a row union, and a last collector.
# A fork without a closer sends one branch straight to a sink and one to a step.
_EVERY_CLOSER_YAML = """
sources:
  main:
    plugin: csv
    on_success: rows
    options:
      path: in.csv
      on_validation_failure: discard
      schema: {mode: observed}
aggregations:
  - name: buffer
    plugin: batch_replicate
    input: rows
    on_success: buffered
    on_error: discard
    trigger: {count: 2}
    options:
      copies_field: copies
      schema: {mode: observed}
gates:
  - name: size
    input: buffered
    condition: "row['id'] > 9"
    on_error: discard
    routes: {"true": large, "false": small}
  - name: large_fork
    input: large
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [out, copy]
  - name: kind
    input: small
    condition: "row['id'] > 1"
    on_error: discard
    routes: {"true": plain, "false": document}
  - name: plain_fork
    input: plain
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [plain_a, plain_b]
  - name: document_fork
    input: document
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [document_a, document_b]
transforms:
  - name: explode
    plugin: json_explode
    input: united
    on_success: pages
    on_error: discard
    options:
      array_field: items
      schema: {mode: observed}
  - name: finish_copy
    plugin: passthrough
    input: copy
    on_success: out
    on_error: discard
    options:
      schema: {mode: observed}
coalesce:
  - name: merge_last
    branches: {plain_a: plain_a, plain_b: plain_b}
    policy: require_all
    merge: nested
    on_success: out
row_unions:
  - name: unite
    branches: {document_a: document_a, document_b: document_b}
    on_success: united
collectors:
  - name: page_stitcher
    plugin: batch_stats
    input: pages
    on_success: out
    options:
      value_field: item
      schema: {mode: observed}
scopes:
  - name: document_pages
    opener: explode
    closer: page_stitcher
    policy: require_all
sinks:
  out:
    plugin: json
    options:
      path: out.json
      schema: {mode: observed}
    on_write_failure: discard
"""


def _build(settings_yaml: str) -> tuple[ElspethSettings, Any, ExecutionGraph, PipelineConfig]:
    """Settings -> plugin bundle -> real graph -> PipelineConfig, the production shape."""
    settings = load_settings_from_yaml_string(settings_yaml)
    bundle = instantiate_plugins_from_config(settings, preflight_mode=True, sink_effect_purpose=SinkEffectExecutionPurpose.FRESH)
    execution_sinks = execution_sinks_for_runtime(settings, bundle.sinks)
    execution_bindings = execution_sink_bindings_for_runtime(settings, bundle.sink_effect_bindings)
    sink_effect_modes = sink_effect_modes_from_runtime_bindings(
        execution_sinks,
        execution_bindings,
        purpose=SinkEffectExecutionPurpose.FRESH,
        configured_options={name: settings.sinks[name].options for name in execution_sinks},
    )
    sink_effect_admission = validate_pipeline_sink_effect_capabilities(
        execution_sinks,
        configured_modes=sink_effect_modes,
        required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
    )
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=execution_sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        coalesce_settings=list(settings.coalesce),
        row_union_settings=list(settings.row_unions),
        collectors=bundle.collectors,
        scope_settings=list(settings.scopes),
        max_bound_region_depth=settings.max_bound_region_depth,
    )
    graph.validate()
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
        sink_effect_modes=sink_effect_modes,
        sink_effect_admission=sink_effect_admission,
    )
    source_id_map = {name: graph.get_sources()[0] for name in config.sources}
    assign_plugin_node_ids(
        sources=config.sources,
        transforms=config.transforms,
        sinks=config.sinks,
        source_id_map=source_id_map,
        transform_id_map=graph.get_transform_id_map(),
        sink_id_map=graph.get_sink_id_map(),
        aggregation_node_ids=frozenset(graph.get_aggregation_id_map().values()),
    )
    return settings, bundle, graph, config


def _build_processor(graph: ExecutionGraph, config: PipelineConfig, settings: ElspethSettings | None, *, mode: ProcessorMode) -> Any:
    setup = make_recorder_with_run(source_node_id=str(graph.get_sources()[0]))
    leader = leader_coordination_token(setup.factory, setup.run_id)
    run = setup.run_lifecycle.get_run(setup.run_id)
    assert run is not None
    member = (
        setup.factory.run_coordination.admit_follower(
            run_id=setup.run_id,
            worker_id="follower-1",
            config_hash=run.config_hash,
            window_seconds=80,
        )
        if mode is ProcessorMode.FOLLOWER
        else leader.membership
    )
    processor, _coalesce_map, _coalesce_executor = build_row_processor(
        graph=graph,
        config=config,
        settings=settings,
        factory=setup.factory,
        run_id=setup.run_id,
        source_id=graph.get_sources()[0],
        edge_map={},
        route_resolution_map=None,
        config_gate_id_map=graph.get_config_gate_id_map(),
        coalesce_id_map=graph.get_coalesce_id_map(),
        payload_store=MockPayloadStore(),
        span_factory=SpanFactory(),
        clock=None,
        max_workers=None,
        telemetry=None,
        mode=mode,
        coordination_token=leader if mode is ProcessorMode.LEADER else None,
        scheduler_lease_owner="follower-1" if mode is ProcessorMode.FOLLOWER else None,
        member_token=member if mode is ProcessorMode.FOLLOWER else None,
        follower_retry_config=(
            RuntimeRetryConfig(max_attempts=3, base_delay=0.01, max_delay=0.1, jitter=0.0, exponential_base=2.0)
            if mode is ProcessorMode.FOLLOWER
            else None
        ),
        answered_beats=AnsweredBeats() if mode is ProcessorMode.LEADER else None,
        check_coordination_latch=None,
        stop_cause=None,
    )
    return processor


class TestGraphAccessor:
    def test_transform_map_returns_the_exact_instances_the_builder_received(self) -> None:
        _settings, bundle, graph, _config = _build(_ONE_COLLECTOR_YAML)
        transform_map = graph.get_collector_transform_map()
        assert set(transform_map) == set(graph.get_collector_id_map()) == {CollectorName("page_stitcher")}
        # Identity, not equality: plugin lifecycles key on the instance.
        assert transform_map[CollectorName("page_stitcher")] is bundle.collectors["page_stitcher"][0]

    def test_transform_map_is_a_copy(self) -> None:
        _settings, _bundle, graph, _config = _build(_ONE_COLLECTOR_YAML)
        graph.get_collector_transform_map().clear()
        assert set(graph.get_collector_transform_map()) == {CollectorName("page_stitcher")}


class TestTraversalClassification:
    def test_collector_node_is_structural_and_in_node_to_next(self) -> None:
        _settings, _bundle, graph, config = _build(_ONE_COLLECTOR_YAML)
        collector_node = graph.get_collector_id_map()[CollectorName("page_stitcher")]

        traversal = build_dag_traversal_context(graph, config, {})

        assert traversal.collector_node_map == {CollectorName("page_stitcher"): collector_node}
        assert collector_node in traversal.structural_node_ids
        assert collector_node in traversal.node_to_next
        assert collector_node not in traversal.node_to_plugin
        assert graph.get_node_info(collector_node).node_type is NodeType.COLLECTOR


class TestAuditMetadata:
    def test_collector_node_resolves_plugin_backed_metadata_from_the_accessor(self) -> None:
        _settings, bundle, graph, config = _build(_ONE_COLLECTOR_YAML)
        collector_node = graph.get_collector_id_map()[CollectorName("page_stitcher")]
        collector_plugin = bundle.collectors["page_stitcher"][0]

        metadata = resolve_node_audit_metadata(
            config,
            graph,
            source_id_map={"main": graph.get_sources()[0]},
            transform_id_map=graph.get_transform_id_map(),
            sink_id_map=graph.get_sink_id_map(),
            config_gate_node_ids=set(),
            aggregation_node_ids=set(),
            coalesce_node_ids=set(),
            collector_id_map=graph.get_collector_id_map(),
            collector_transforms=graph.get_collector_transform_map(),
        )

        assert metadata[collector_node].plugin_version == collector_plugin.plugin_version
        assert metadata[collector_node].determinism is collector_plugin.determinism
        assert metadata[collector_node].source_file_hash == collector_plugin.source_file_hash

    def test_collector_id_without_instance_fails_closed(self) -> None:
        _settings, _bundle, graph, config = _build(_ONE_COLLECTOR_YAML)
        with pytest.raises(OrchestrationInvariantError, match="no transform instance"):
            resolve_node_audit_metadata(
                config,
                graph,
                source_id_map={"main": graph.get_sources()[0]},
                transform_id_map=graph.get_transform_id_map(),
                sink_id_map=graph.get_sink_id_map(),
                config_gate_node_ids=set(),
                aggregation_node_ids=set(),
                coalesce_node_ids=set(),
                collector_id_map=graph.get_collector_id_map(),
                collector_transforms={},
            )


class TestFactoryWiring:
    def test_leader_registers_every_collector_with_its_scope(self) -> None:
        settings, _bundle, graph, config = _build(_TWO_COLLECTOR_YAML)
        processor = _build_processor(graph, config, settings, mode=ProcessorMode.LEADER)
        executor = processor.collector_executor
        assert executor is not None
        assert sorted(executor.get_registered_names()) == ["stitch_a", "stitch_b"]
        assert processor._collector_node_ids == graph.get_collector_id_map()

    def test_follower_gets_no_collector_executor_and_no_settings_raise(self) -> None:
        _settings, _bundle, graph, config = _build(_ONE_COLLECTOR_YAML)
        processor = _build_processor(graph, config, None, mode=ProcessorMode.FOLLOWER)
        assert processor.collector_executor is None
        # The cursor map still exists on a follower — arrival routing keys on it.
        assert processor._collector_node_ids == graph.get_collector_id_map()

    @pytest.mark.parametrize("mode", list(ProcessorMode))
    def test_every_mode_knows_the_sink_behind_each_last_closer(self, mode: ProcessorMode) -> None:
        settings, _bundle, graph, config = _build(_TWO_SINKS_YAML)
        nav = _build_processor(graph, config, settings if mode is ProcessorMode.LEADER else None, mode=mode)._nav
        assert [nav.resolve_coalesce_sink(CoalesceName(name), context="test") for name in ("merge_one", "merge_two")] == ["first", "second"]
        assert [nav.resolve_collector_sink(CollectorName(name), context="test") for name in ("stitch_one", "stitch_two")] == [
            "first",
            "second",
        ]

    @pytest.mark.parametrize("mode", list(ProcessorMode))
    def test_a_closer_followed_by_a_step_has_no_sink_of_its_own(self, mode: ProcessorMode) -> None:
        settings, _bundle, graph, config = _build(_TWO_COLLECTOR_YAML)
        processor = _build_processor(graph, config, settings if mode is ProcessorMode.LEADER else None, mode=mode)
        assert processor._collector_on_success_map == {CollectorName("stitch_b"): "out"}

    def test_a_follower_differs_from_the_leader_in_these_and_nothing_else(
        self, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
    ) -> None:
        """Whatever a follower lacks, a row it claims must never need. Name a new entry here only with that proof."""
        settings, _bundle, graph, config = _build(_EVERY_CLOSER_YAML)
        config = replace(config, max_expand_group_width=7)
        setup = make_recorder_with_run(source_node_id=str(graph.get_sources()[0]))
        gate = register_test_node(setup.data_flow, setup.run_id, "gate")
        token = leader_coordination_token(setup.factory, setup.run_id)
        setup.data_flow.register_edge(str(graph.get_sources()[0]), gate, "continue", RoutingMode.MOVE, coordination_token=token)
        run = setup.run_lifecycle.get_run(setup.run_id)
        assert run is not None
        member = setup.factory.run_coordination.admit_follower(
            run_id=setup.run_id, worker_id="follower-1", config_hash=run.config_hash, window_seconds=80
        )
        payload_store, clock = MockPayloadStore(), MockClock()
        telemetry = TelemetryManager(RuntimeTelemetryConfig.default(), exporters=[])
        request.addfinalizer(telemetry.close)
        concurrency = RuntimeConcurrencyConfig(max_workers=3)

        built: list[dict[str, Any]] = []
        monkeypatch.setattr(processor_factory, "RowProcessor", lambda **wiring: built.append(wiring))
        # Every optional value is given, so that a follower which lacks it differs here.
        ProcessorFactory(
            span_factory=SpanFactory(telemetry_emit=telemetry.handle_event),
            clock=clock,
            concurrency_config=concurrency,
            telemetry=telemetry,
            coalesce_completed_keys_limit=10,
        ).build_processor(
            graph=graph,
            config=config,
            settings=settings,
            factory=setup.factory,
            run_id=setup.run_id,
            source_id=graph.get_sources()[0],
            edge_map=load_edge_map(setup.data_flow, setup.run_id),
            route_resolution_map=graph.get_route_resolution_map(),
            config_gate_id_map=graph.get_config_gate_id_map(),
            coalesce_id_map=graph.get_coalesce_id_map(),
            payload_store=payload_store,
            barrier_restore=BarrierJournalRestoreContext(resume_checkpoint_id="checkpoint", barrier_scalars=None, batch_id_remap={}),
            coordination_token=token,
            answered_beats=AnsweredBeats(),
            check_coordination_latch=lambda: None,
            stop_cause=lambda: StopCause.HOST,
        )
        build_follower_processor(
            factory=setup.factory,
            member_token=member,
            graph=graph,
            config=config,
            payload_store=payload_store,
            clock=clock,
            concurrency_config=concurrency,
            telemetry=telemetry,
            retry_config=RuntimeRetryConfig.from_settings(settings.retry),
        )
        leader, follower = built
        for wiring in built:
            # Each builds its own of these two; compare what it is built from.
            wiring["span_factory"] = wiring["span_factory"]._telemetry_emit
            wiring["retry_manager"] = wiring["retry_manager"]._config
        assert {name: follower[name] for name in leader if leader[name] != follower[name]} == {
            # Closing a group and running a batch are the leader's work; the row is held for it.
            "coalesce_executor": None,
            "row_union_executor": None,
            "collector_executor": None,
            "aggregation_settings": {},
            "follower_barrier_node_ids": frozenset(graph.get_aggregation_id_map().values()),
            # Only the leader reads the source.
            "source_plugin": None,
            # Only the leader evicts dead workers, which it judges by its own answered beats.
            "answered_beats": None,
            # Only a resuming leader rebuilds the held rows.
            "barrier_restore": None,
            "settlement_bindings": None,
            # The leader's authority, and the follower's own in its place.
            "coordination_token": None,
            "run_coordination": None,
            "member_token": member,
            "scheduler_lease_owner": "follower-1",
            "mode": ProcessorMode.FOLLOWER,
            # No caller holds a follower. Its stop event is set only after its
            # run has ended, so no row in work meets a stop and asks for its cause.
            "check_coordination_latch": None,
            "stop_cause": None,
        }
        # A value that is empty for both would hide a difference: give the leader every new argument.
        assert [name for name in leader if not leader[name] and not follower[name]] == []

    @pytest.mark.parametrize("complete", ["coalesce", "row_union", "collector"])
    def test_a_follower_cannot_close_a_group(self, complete: str) -> None:
        _settings, _bundle, graph, config = _build(_EVERY_CLOSER_YAML)
        processor = _build_processor(graph, config, None, mode=ProcessorMode.FOLLOWER)
        member = TokenInfo(row_id="r", token_id="member", row_data=PipelineRow({"id": 1}, create_observed_contract({"id": 1})))
        with pytest.raises(OrchestrationInvariantError, match="require the coordination token"):
            if complete == "coalesce":
                processor._complete_coalesce_fire(coalesce_name=CoalesceName("merge_last"), consumed_tokens=(member,), scope_row_id="r")
            elif complete == "row_union":
                processor._complete_row_union_fire(row_union_name=RowUnionName("unite"), consumed_tokens=(member,), scope_row_id="r")
            else:
                processor._complete_collector_fire(
                    collector_name=CollectorName("page_stitcher"),
                    group_id="g",
                    consumed_tokens=(member,),
                    scope_row_id="r",
                    release=CollectorRelease(items=(), sink_results=()),
                )

    def test_collector_free_graph_accepts_only_collector_free_settings(self) -> None:
        plain_yaml = _ONE_COLLECTOR_YAML.split("collectors:")[0] + "sinks:" + _ONE_COLLECTOR_YAML.split("sinks:")[1]
        plain_yaml = plain_yaml.replace("on_success: pages", "on_success: out")
        settings, _bundle, graph, config = _build(plain_yaml)
        processor = _build_processor(graph, config, settings, mode=ProcessorMode.LEADER)
        assert processor.collector_executor is None
        assert processor._collector_node_ids == {}

        configured = load_settings_from_yaml_string(_ONE_COLLECTOR_YAML)
        with pytest.raises(OrchestrationInvariantError, match=r"Collector names differ between settings.*page_stitcher.*and graph \[\]"):
            _build_processor(graph, config, configured, mode=ProcessorMode.LEADER)

    def test_missing_collector_settings_fails_closed(self) -> None:
        settings, _bundle, graph, config = _build(_ONE_COLLECTOR_YAML)
        with pytest.raises(OrchestrationInvariantError, match=r"settings\.collectors is missing"):
            _build_processor(graph, config, None, mode=ProcessorMode.LEADER)
        stripped = settings.model_copy(update={"collectors": [], "scopes": []})
        with pytest.raises(OrchestrationInvariantError, match=r"Collector names differ between settings \[\] and graph.*page_stitcher"):
            _build_processor(graph, config, stripped, mode=ProcessorMode.LEADER)

    def test_settings_naming_a_subset_of_the_graphs_collectors_fails_closed(self) -> None:
        settings, _bundle, graph, config = _build(_TWO_COLLECTOR_YAML)
        subset = settings.model_copy(update={"collectors": [settings.collectors[0]]})
        with pytest.raises(OrchestrationInvariantError, match=r"Collector names differ between settings.*stitch_a.*and graph.*stitch_b"):
            _build_processor(graph, config, subset, mode=ProcessorMode.LEADER)

    def test_settings_naming_a_collector_the_graph_lacks_fails_closed(self) -> None:
        settings, _bundle, graph, config = _build(_ONE_COLLECTOR_YAML)
        foreign = settings.collectors[0].model_copy(update={"name": "ghost"})
        scope = settings.scopes[0].model_copy(update={"closer": "ghost"})
        renamed = settings.model_copy(update={"collectors": [foreign], "scopes": [scope]})
        with pytest.raises(OrchestrationInvariantError, match=r"Collector names differ between settings.*ghost.*and graph.*page_stitcher"):
            _build_processor(graph, config, renamed, mode=ProcessorMode.LEADER)

    def test_collector_without_a_scope_entry_fails_closed(self) -> None:
        settings, _bundle, graph, config = _build(_ONE_COLLECTOR_YAML)
        scopeless = settings.model_copy(update={"scopes": []})
        with pytest.raises(OrchestrationInvariantError, match="no scopes: entry"):
            _build_processor(graph, config, scopeless, mode=ProcessorMode.LEADER)


@pytest.mark.parametrize(
    ("field", "entry"),
    [
        ("coalesce", CoalesceSettings(name="extra", branches={"a": "a", "b": "b"})),
        ("row_unions", RowUnionSettings(name="extra", branches={"a": "a", "b": "b"}, on_success="out")),
    ],
)
def test_barrier_settings_must_match_the_graph(field: str, entry: CoalesceSettings | RowUnionSettings) -> None:
    settings, _bundle, graph, config = _build(_ONE_COLLECTOR_YAML)
    foreign = settings.model_copy(update={field: [entry]})
    with pytest.raises(OrchestrationInvariantError, match=r"names differ between settings.*extra.*and graph"):
        _build_processor(graph, config, foreign, mode=ProcessorMode.LEADER)


def test_collector_node_id_type_is_the_graphs() -> None:
    _settings, _bundle, graph, _config = _build(_ONE_COLLECTOR_YAML)
    node_id = graph.get_collector_id_map()[CollectorName("page_stitcher")]
    assert isinstance(node_id, str)
    assert NodeID(node_id) == node_id
