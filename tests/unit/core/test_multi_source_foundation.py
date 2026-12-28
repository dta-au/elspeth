"""Schema-first foundation tests for multi-source roots and token scheduling."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from sqlalchemy import create_engine, event, insert, select
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import Update
from sqlalchemy.sql.compiler import SQLCompiler

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import NodeType, RoutingMode
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.core.config import SourceSettings
from elspeth.core.dag import ExecutionGraph, GraphValidationError
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import (
    metadata,
    nodes_table,
    rows_table,
    run_coordination_table,
    run_sources_table,
    run_workers_table,
    runs_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import (
    assert_stamped_between,
    expire_lease,
    expire_worker,
    landscape_database_now,
    leader_coordination_token,
    member_token_for,
)

_SchedulerTransition = Literal["blocked", "terminal", "failed"]


def _is_token_work_items_update(context: object) -> bool:
    """True when a ``before_cursor_execute`` context carries a compiled UPDATE
    against ``token_work_items``.

    The listener signature hands over SQLAlchemy's own execution context, so the
    concrete types are known and narrowed with ``isinstance`` instead of probed:
    raw driver SQL arrives with ``compiled is None``, and only a compiled
    ``Update`` naming this table is the statement these races interpose on.
    """
    if not isinstance(context, DefaultExecutionContext):
        return False
    compiled = context.compiled
    if not isinstance(compiled, SQLCompiler):
        return False
    statement = compiled.statement
    return isinstance(statement, Update) and statement.table.name == token_work_items_table.name


def test_plural_sources_are_canonical_and_stable_named() -> None:
    settings = load_settings_from_yaml_string(
        """
sources:
  primary_csv:
    plugin: csv
    on_success: normalize
    options:
      path: data/a.csv
  enrichment_json:
    plugin: json
    on_success: normalize
    options:
      path: data/b.json
sinks:
  output:
    plugin: json
    on_write_failure: discard
transforms:
  - name: normalize_rows
    plugin: identity
    input: normalize
    on_success: output
    on_error: discard
"""
    )

    assert list(settings.sources) == ["primary_csv", "enrichment_json"]
    assert settings.sources["primary_csv"].plugin == "csv"
    assert settings.sources["enrichment_json"].on_success == "normalize"


def test_legacy_singular_source_yaml_is_rejected() -> None:
    """ADR-025 §1: a YAML config that uses 'source:' instead of 'sources:'
    is a configuration error, not a transition shim activation. The
    pre-pydantic top-level key check now lists ``source`` as unknown."""
    with pytest.raises(ValueError, match=r"Unknown configuration keys.*source"):
        load_settings_from_yaml_string(
            """
source:
  plugin: csv
  on_success: output
sinks:
  output:
    plugin: json
    on_write_failure: discard
"""
        )


def test_legacy_singular_source_pydantic_construct_is_rejected() -> None:
    """ADR-025 §1: a raw config dict that carries the legacy ``source`` key
    is rejected by the ``reject_legacy_source_field`` mode-before validator."""
    from pydantic import TypeAdapter
    from pydantic import ValidationError as PydanticValidationError

    from elspeth.core.config import ElspethSettings

    adapter = TypeAdapter(ElspethSettings)
    with pytest.raises(PydanticValidationError, match="deleted singular 'source:' field"):
        adapter.validate_python(
            {
                "source": {"plugin": "csv", "on_success": "output"},
                "sinks": {"output": {"plugin": "csv", "on_write_failure": "discard"}},
            }
        )


def test_settings_round_trip_plural_only() -> None:
    """ADR-025 §1: ElspethSettings carries only the plural 'sources' field."""
    settings = load_settings_from_yaml_string(
        """
sources:
  primary:
    plugin: csv
    on_success: output
sinks:
  output:
    plugin: json
    on_write_failure: discard
"""
    )
    assert list(settings.sources) == ["primary"]
    # ADR-025 §1: the singular 'source' field is deleted. Pydantic models always
    # expose model_fields, so its absence is the correct hasattr-free invariant.
    assert "source" not in type(settings).model_fields


def test_elspeth_settings_has_no_singular_source_field() -> None:
    """ADR-025 §1: the singular 'source' field is deleted from ElspethSettings."""
    from elspeth.core.config import ElspethSettings

    assert "source" not in ElspethSettings.model_fields, (
        "ElspethSettings still exposes a singular 'source' field; per ADR-025 §1 this transition shim is deleted."
    )


def test_build_execution_graph_rejects_singular_kwargs() -> None:
    """ADR-025 §2: build_execution_graph no longer accepts source=/source_settings=."""
    from tests.fixtures.plugins import CollectSink, ListSource

    source = ListSource([{"id": 1}], name="list_source", on_success="output")
    settings = SourceSettings(plugin="list_source", on_success="output")
    # Use **kwargs unpacking so a co-evolving migration script that mechanically
    # rewrites ``source=X`` into ``sources={"primary": X}`` cannot mask the
    # deletion-targeted assertion.
    legacy_kwargs = {"source": source, "source_settings": settings}
    with pytest.raises(TypeError, match="unexpected keyword argument 'source'"):
        ExecutionGraph.from_plugin_instances(
            sinks={"output": CollectSink("output")},
            **legacy_kwargs,  # type: ignore[arg-type]
        )


def test_explicit_named_sources_keep_source_name_in_identity_and_audit_config() -> None:
    from tests.fixtures.plugins import CollectSink, ListSource

    orders = ListSource([{"id": 1}], name="list_source", on_success="output")
    refunds = ListSource([{"id": 2}], name="list_source", on_success="output")
    graph = ExecutionGraph.from_plugin_instances(
        sources={"orders": orders, "refunds": refunds},
        source_settings_map={
            "orders": SourceSettings(plugin="list_source", on_success="output"),
            "refunds": SourceSettings(plugin="list_source", on_success="output"),
        },
        sinks={"output": CollectSink("output")},
    )

    source_ids = {str(source_id): graph.get_node_info(source_id).config for source_id in graph.get_sources()}

    assert len(source_ids) == 2
    assert all(source_id.startswith("source_") for source_id in source_ids)
    assert {config["source_name"] for config in source_ids.values()} == {"orders", "refunds"}


def test_plugin_bundle_instantiates_named_sources_via_production_path(tmp_path) -> None:
    orders_path = tmp_path / "orders.csv"
    refunds_path = tmp_path / "refunds.csv"
    output_path = tmp_path / "out.jsonl"
    orders_path.write_text("id,total\n1,10\n")
    refunds_path.write_text("id,total\n2,-3\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  orders:
    plugin: csv
    on_success: inbound
    options:
      path: {orders_path}
      on_validation_failure: discard
      schema:
        mode: observed
  refunds:
    plugin: csv
    on_success: inbound
    options:
      path: {refunds_path}
      on_validation_failure: discard
      schema:
        mode: observed
queues:
  inbound: {{}}
transforms:
  - name: normalize_rows
    plugin: passthrough
    input: inbound
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}
      format: jsonl
      schema:
        mode: observed
"""
    )

    from elspeth.cli_helpers import instantiate_plugins_from_config

    bundle = instantiate_plugins_from_config(settings, preflight_mode=True)

    assert list(bundle.sources) == ["orders", "refunds"]
    assert list(bundle.source_settings_map) == ["orders", "refunds"]
    # Per ADR-025 §1 PluginBundle exposes only the plural surfaces.
    with pytest.raises(AttributeError):
        bundle.source  # type: ignore[attr-defined]  # noqa: B018
    with pytest.raises(AttributeError):
        bundle.source_settings  # type: ignore[attr-defined]  # noqa: B018
    with pytest.raises(TypeError):
        bundle.sources["late"] = bundle.sources["orders"]  # type: ignore[index]


def test_from_plugin_instances_builds_declared_queue_fan_in_via_production_path(tmp_path) -> None:
    orders_path = tmp_path / "orders.csv"
    refunds_path = tmp_path / "refunds.csv"
    output_path = tmp_path / "out.jsonl"
    orders_path.write_text("id,total\n1,10\n")
    refunds_path.write_text("id,total\n2,-3\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  orders:
    plugin: csv
    on_success: inbound
    options:
      path: {orders_path}
      on_validation_failure: discard
      schema:
        mode: observed
  refunds:
    plugin: csv
    on_success: inbound
    options:
      path: {refunds_path}
      on_validation_failure: discard
      schema:
        mode: observed
queues:
  inbound:
    description: fan-in for scheduling only
transforms:
  - name: normalize_rows
    plugin: passthrough
    input: inbound
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}
      format: jsonl
      schema:
        mode: observed
"""
    )

    from elspeth.cli_helpers import instantiate_plugins_from_config

    bundle = instantiate_plugins_from_config(settings, preflight_mode=True)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        queues=settings.queues,
    )

    graph.validate()
    queue_nodes = [node for node in graph.get_nodes() if node.node_type == NodeType.QUEUE]
    assert [node.plugin_name for node in queue_nodes] == ["queue:inbound"]

    queue_id = queue_nodes[0].node_id
    incoming_sources = {
        graph.get_node_info(edge.from_node).plugin_name
        for edge in graph.get_incoming_edges(queue_id)
        if graph.get_node_info(edge.from_node).node_type == NodeType.SOURCE
    }
    assert incoming_sources == {"csv"}
    assert len(graph.get_incoming_edges(queue_id)) == 2

    step_map = graph.build_step_map()
    assert {step_map[source_id] for source_id in graph.get_sources()} == {0}
    assert step_map[queue_id] == 1
    assert graph.get_node_info(graph.get_pipeline_node_sequence()[1]).plugin_name == "passthrough"


def test_pipeline_config_assembly_preserves_named_sources(tmp_path) -> None:
    orders_path = tmp_path / "orders.csv"
    refunds_path = tmp_path / "refunds.csv"
    output_path = tmp_path / "out.jsonl"
    orders_path.write_text("id,total\n1,10\n")
    refunds_path.write_text("id,total\n2,-3\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  orders:
    plugin: csv
    on_success: inbound
    options:
      path: {orders_path}
      on_validation_failure: discard
      schema:
        mode: observed
  refunds:
    plugin: csv
    on_success: inbound
    options:
      path: {refunds_path}
      on_validation_failure: discard
      schema:
        mode: observed
queues:
  inbound: {{}}
transforms:
  - name: normalize_rows
    plugin: passthrough
    input: inbound
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}
      format: jsonl
      schema:
        mode: observed
"""
    )
    from elspeth.cli_helpers import instantiate_plugins_from_config
    from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config

    bundle = instantiate_plugins_from_config(settings, preflight_mode=True)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        queues=settings.queues,
    )

    pipeline_config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
    )

    assert list(pipeline_config.sources) == ["orders", "refunds"]
    # Per ADR-025 §1 PipelineConfig exposes only the plural ``sources`` field.
    with pytest.raises(AttributeError):
        pipeline_config.source  # type: ignore[attr-defined]  # noqa: B018


def test_graph_allows_multiple_source_roots_when_reachable() -> None:
    graph = ExecutionGraph()
    graph.add_node("source_a", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("source_b", node_type=NodeType.SOURCE, plugin_name="json")
    graph.add_node("queue_ingest", node_type=NodeType.QUEUE, plugin_name="queue")
    graph.add_node("normalize", node_type=NodeType.TRANSFORM, plugin_name="identity")
    graph.add_node("sink", node_type=NodeType.SINK, plugin_name="json")
    graph.add_edge("source_a", "queue_ingest", label="continue", mode=RoutingMode.MOVE)
    graph.add_edge("source_b", "queue_ingest", label="continue", mode=RoutingMode.MOVE)
    graph.add_edge("queue_ingest", "normalize", label="continue", mode=RoutingMode.MOVE)
    graph.add_edge("normalize", "sink", label="on_success", mode=RoutingMode.MOVE)

    graph.validate()
    step_map = graph.build_step_map()

    assert step_map["source_a"] == 0
    assert step_map["source_b"] == 0
    assert step_map["queue_ingest"] == 1
    assert step_map["normalize"] == 2


def test_graph_rejects_fan_in_without_queue() -> None:
    graph = ExecutionGraph()
    graph.add_node("source_a", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("source_b", node_type=NodeType.SOURCE, plugin_name="json")
    graph.add_node("normalize", node_type=NodeType.TRANSFORM, plugin_name="identity")
    graph.add_node("sink", node_type=NodeType.SINK, plugin_name="json")
    graph.add_edge("source_a", "normalize", label="continue", mode=RoutingMode.MOVE)
    graph.add_edge("source_b", "normalize", label="continue", mode=RoutingMode.MOVE)
    graph.add_edge("normalize", "sink", label="on_success", mode=RoutingMode.MOVE)

    with pytest.raises(GraphValidationError, match=r"fan-in.*queue"):
        graph.validate()


def test_run_sources_and_source_scoped_rows_are_schema_enforced() -> None:
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    now = landscape_database_now(engine)

    with engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id="run-1",
                started_at=now,
                config_hash=fake_sha256("cfg"),
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="test",
                status="running",
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        for source_node_id in ("source_a", "source_b"):
            conn.execute(
                insert(nodes_table).values(
                    node_id=source_node_id,
                    run_id="run-1",
                    plugin_name="csv",
                    node_type="source",
                    plugin_version="test",
                    determinism="deterministic",
                    config_hash=fake_sha256(source_node_id),
                    config_json="{}",
                    registered_at=now,
                )
            )
            conn.execute(
                insert(run_sources_table).values(
                    run_id="run-1",
                    source_node_id=source_node_id,
                    source_name=source_node_id,
                    plugin_name="csv",
                    config_hash=fake_sha256(source_node_id),
                    lifecycle_state="ready",
                    recorded_at=now,
                )
            )

        conn.execute(
            insert(rows_table).values(
                row_id="row-a-0",
                run_id="run-1",
                source_node_id="source_a",
                source_row_index=0,
                ingest_sequence=0,
                source_data_hash=fake_sha256("hash-a"),
                created_at=now,
            )
        )
        conn.execute(
            insert(rows_table).values(
                row_id="row-b-0",
                run_id="run-1",
                source_node_id="source_b",
                source_row_index=0,
                ingest_sequence=1,
                source_data_hash=fake_sha256("hash-b"),
                created_at=now,
            )
        )

        rows = conn.execute(select(rows_table.c.source_node_id, rows_table.c.source_row_index)).all()

    assert rows == [("source_a", 0), ("source_b", 0)]


def test_record_run_source_rejects_missing_source_node() -> None:
    from elspeth.core.landscape import LandscapeDB, RecorderFactory

    db = LandscapeDB.in_memory()
    factory = RecorderFactory(db)
    run = factory.run_lifecycle.begin_run(config={}, canonical_version="test", run_id="run-missing-source-node")

    with pytest.raises(AuditIntegrityError, match=r"run_sources.*source_node_id='missing-source'.*does not exist"):
        factory.run_lifecycle.record_run_source(
            source_node_id="missing-source",
            source_name="missing",
            plugin_name="csv",
            config_hash=fake_sha256("cfg"),
            lifecycle_state="ready",
            coordination_token=leader_coordination_token(factory, run.run_id),
        )


def test_record_run_source_rejects_non_source_node() -> None:
    from elspeth.contracts.schema import SchemaConfig
    from elspeth.core.landscape import LandscapeDB, RecorderFactory

    db = LandscapeDB.in_memory()
    factory = RecorderFactory(db)
    run = factory.run_lifecycle.begin_run(config={}, canonical_version="test", run_id="run-non-source-node")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, run.run_id),
        plugin_name="passthrough",
        node_type=NodeType.TRANSFORM,
        plugin_version="test",
        config={},
        node_id="transform-node",
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
    )

    with pytest.raises(
        AuditIntegrityError, match=r"run_sources.*source_node_id='transform-node'.*node_type='transform'.*expected 'source'"
    ):
        factory.run_lifecycle.record_run_source(
            source_node_id="transform-node",
            source_name="not_a_source",
            plugin_name="csv",
            config_hash=fake_sha256("cfg"),
            lifecycle_state="ready",
            coordination_token=leader_coordination_token(factory, run.run_id),
        )


def test_record_run_source_rejects_unknown_lifecycle_state() -> None:
    from elspeth.contracts.schema import SchemaConfig
    from elspeth.core.landscape import LandscapeDB, RecorderFactory

    db = LandscapeDB.in_memory()
    factory = RecorderFactory(db)
    run = factory.run_lifecycle.begin_run(config={}, canonical_version="test", run_id="run-invalid-source-lifecycle")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, run.run_id),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="test",
        config={},
        node_id="source-node",
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
    )

    with pytest.raises(AuditIntegrityError, match=r"Invalid run source lifecycle_state='done'"):
        factory.run_lifecycle.record_run_source(
            source_node_id="source-node",
            source_name="orders",
            plugin_name="csv",
            config_hash=fake_sha256("cfg"),
            lifecycle_state="done",
            coordination_token=leader_coordination_token(factory, run.run_id),
        )


def test_run_sources_foreign_key_rejects_node_from_different_run() -> None:
    from sqlalchemy.exc import IntegrityError

    from elspeth.core.landscape import LandscapeDB

    db = LandscapeDB.in_memory()
    now = landscape_database_now(db.engine)
    with db.engine.begin() as conn:
        for run_id in ("run-1", "run-2"):
            conn.execute(
                insert(runs_table).values(
                    run_id=run_id,
                    started_at=now,
                    config_hash=fake_sha256("cfg"),
                    settings_json="{}",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                    canonical_version="test",
                    status="running",
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
        conn.execute(
            insert(nodes_table).values(
                node_id="shared-source-id",
                run_id="run-2",
                plugin_name="csv",
                node_type="source",
                plugin_version="test",
                determinism="deterministic",
                config_hash=fake_sha256("cfg"),
                config_json="{}",
                registered_at=now,
            )
        )

        with pytest.raises(IntegrityError):
            conn.execute(
                insert(run_sources_table).values(
                    run_id="run-1",
                    source_node_id="shared-source-id",
                    source_name="source",
                    plugin_name="csv",
                    config_hash=fake_sha256("cfg"),
                    lifecycle_state="ready",
                    recorded_at=now,
                )
            )


def test_run_lifecycle_records_per_source_contract_and_resolution() -> None:
    from elspeth.contracts.schema_contract import FieldContract, SchemaContract
    from elspeth.core.landscape import LandscapeDB, RecorderFactory

    db = LandscapeDB("sqlite:///:memory:")
    factory = RecorderFactory(db)
    run = factory.run_lifecycle.begin_run(config={}, canonical_version="test")
    now = landscape_database_now(db.engine)

    with db.write_connection() as conn:
        for source_node_id in ("source_orders", "source_refunds"):
            conn.execute(
                insert(nodes_table).values(
                    node_id=source_node_id,
                    run_id=run.run_id,
                    plugin_name="csv",
                    node_type="source",
                    plugin_version="test",
                    determinism="deterministic",
                    config_hash=fake_sha256(source_node_id),
                    config_json="{}",
                    registered_at=now,
                )
            )

    contract = SchemaContract(
        mode="OBSERVED",
        fields=(
            FieldContract(
                normalized_name="id",
                original_name="Order ID",
                python_type=str,
                source="declared",
                nullable=False,
                required=True,
            ),
        ),
        locked=True,
    )

    factory.run_lifecycle.record_run_source(
        source_node_id="source_orders",
        source_name="orders",
        plugin_name="csv",
        config_hash=fake_sha256("orders-hash"),
        source_schema_json='{"title":"Orders"}',
        schema_contract=contract,
        field_resolution_mapping={"Order ID": "id"},
        normalization_version="v1",
        lifecycle_state="exhausted",
        coordination_token=leader_coordination_token(factory, run.run_id),
    )
    factory.run_lifecycle.record_run_source(
        source_node_id="source_refunds",
        source_name="refunds",
        plugin_name="csv",
        config_hash=fake_sha256("refunds-hash"),
        source_schema_json='{"title":"Refunds"}',
        field_resolution_mapping={"Refund ID": "id"},
        normalization_version="v1",
        lifecycle_state="exhausted",
        coordination_token=leader_coordination_token(factory, run.run_id),
    )

    with db.connection() as conn:
        rows = conn.execute(
            select(
                run_sources_table.c.source_name,
                run_sources_table.c.schema_contract_hash,
                run_sources_table.c.field_resolution_json,
            )
            .where(run_sources_table.c.run_id == run.run_id)
            .order_by(run_sources_table.c.source_name)
        ).all()

    assert [row.source_name for row in rows] == ["orders", "refunds"]
    assert rows[0].schema_contract_hash == contract.version_hash()
    assert '"Order ID":"id"' in rows[0].field_resolution_json
    assert '"Refund ID":"id"' in rows[1].field_resolution_json


def test_data_flow_create_row_with_token_accepts_source_row_index_and_ingest_sequence() -> None:
    from elspeth.core.landscape import LandscapeDB, RecorderFactory

    db = LandscapeDB("sqlite:///:memory:")
    factory = RecorderFactory(db)
    run = factory.run_lifecycle.begin_run(config={}, canonical_version="test")
    now = landscape_database_now(db.engine)

    with db.write_connection() as conn:
        for source_node_id in ("source_orders", "source_refunds"):
            conn.execute(
                insert(nodes_table).values(
                    node_id=source_node_id,
                    run_id=run.run_id,
                    plugin_name="csv",
                    node_type="source",
                    plugin_version="test",
                    determinism="deterministic",
                    config_hash=fake_sha256(source_node_id),
                    config_json="{}",
                    registered_at=now,
                )
            )

    factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, run.run_id),
        source_node_id="source_orders",
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"id": "order-1"},
    )
    factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, run.run_id),
        source_node_id="source_refunds",
        row_index=1,
        source_row_index=0,
        ingest_sequence=1,
        data={"id": "refund-1"},
    )

    with db.connection() as conn:
        rows = conn.execute(
            select(rows_table.c.source_node_id, rows_table.c.source_row_index, rows_table.c.ingest_sequence)
            .where(rows_table.c.run_id == run.run_id)
            .order_by(rows_table.c.ingest_sequence)
        ).all()

    assert rows == [("source_orders", 0, 0), ("source_refunds", 0, 1)]


def test_two_sources_feed_queue_end_to_end_with_source_scoped_rows(tmp_path) -> None:
    orders_path = tmp_path / "orders.csv"
    refunds_path = tmp_path / "refunds.csv"
    output_path = tmp_path / "out.jsonl"
    orders_path.write_text("id,total\n1,10\n2,20\n")
    refunds_path.write_text("id,total\nr1,-3\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  orders:
    plugin: csv
    on_success: inbound
    options:
      path: {orders_path}
      on_validation_failure: discard
      schema:
        mode: observed
  refunds:
    plugin: csv
    on_success: inbound
    options:
      path: {refunds_path}
      on_validation_failure: discard
      schema:
        mode: observed
queues:
  inbound: {{}}
transforms:
  - name: normalize_rows
    plugin: passthrough
    input: inbound
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}
      format: jsonl
      schema:
        mode: observed
"""
    )

    from elspeth.cli_helpers import instantiate_plugins_from_config
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.payload_store import FilesystemPayloadStore
    from elspeth.engine.orchestrator import Orchestrator
    from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config

    bundle = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        queues=settings.queues,
    )
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    result = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))

    assert result.rows_processed == 3
    with db.connection() as conn:
        rows = conn.execute(
            select(rows_table.c.source_node_id, rows_table.c.source_row_index, rows_table.c.ingest_sequence)
            .where(rows_table.c.run_id == result.run_id)
            .order_by(rows_table.c.ingest_sequence)
        ).all()
        source_records = conn.execute(
            select(run_sources_table.c.source_name, run_sources_table.c.lifecycle_state)
            .where(run_sources_table.c.run_id == result.run_id)
            .order_by(run_sources_table.c.source_name)
        ).all()
        scheduled_work = conn.execute(
            select(
                token_work_items_table.c.status,
                token_work_items_table.c.ingest_sequence,
                token_work_items_table.c.row_payload_json,
            )
            .where(token_work_items_table.c.run_id == result.run_id)
            .order_by(token_work_items_table.c.ingest_sequence)
        ).all()

    assert [row.source_row_index for row in rows] == [0, 1, 0]
    assert [row.ingest_sequence for row in rows] == [0, 1, 2]
    assert rows[0].source_node_id == rows[1].source_node_id
    assert rows[2].source_node_id != rows[0].source_node_id
    assert source_records == [("orders", "exhausted"), ("refunds", "exhausted")]
    assert [work.status for work in scheduled_work] == ["terminal", "terminal", "terminal"]
    assert [work.ingest_sequence for work in scheduled_work] == [0, 1, 2]
    scrubbed_payloads = [json.loads(work.row_payload_json) for work in scheduled_work]
    assert scrubbed_payloads == [
        {"payload_hash": scrubbed_payloads[0]["payload_hash"], "row_payload": "purged"},
        {"payload_hash": scrubbed_payloads[1]["payload_hash"], "row_payload": "purged"},
        {"payload_hash": scrubbed_payloads[2]["payload_hash"], "row_payload": "purged"},
    ]
    assert all("id" not in work.row_payload_json for work in scheduled_work)


def test_source_validation_failure_isolated_to_one_source(tmp_path) -> None:
    good_path = tmp_path / "good.csv"
    bad_path = tmp_path / "bad.csv"
    output_path = tmp_path / "out.jsonl"
    quarantine_path = tmp_path / "quarantine.jsonl"
    good_path.write_text("id,total\n1,10\n")
    bad_path.write_text("id\nnot-an-int\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  good:
    plugin: csv
    on_success: inbound
    options:
      path: {good_path}
      on_validation_failure: discard
      schema:
        mode: observed
  bad:
    plugin: csv
    on_success: inbound
    options:
      path: {bad_path}
      on_validation_failure: quarantine
      schema:
        mode: fixed
        fields: ["id: int"]
queues:
  inbound: {{}}
transforms:
  - name: normalize_rows
    plugin: passthrough
    input: inbound
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}
      format: jsonl
      schema:
        mode: observed
  quarantine:
    plugin: json
    on_write_failure: discard
    options:
      path: {quarantine_path}
      format: jsonl
      schema:
        mode: observed
"""
    )

    from elspeth.cli_helpers import instantiate_plugins_from_config
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.payload_store import FilesystemPayloadStore
    from elspeth.engine.orchestrator import Orchestrator
    from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config

    bundle = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        queues=settings.queues,
    )
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    result = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))

    assert result.rows_processed == 2
    assert result.rows_succeeded == 1
    assert result.rows_quarantined == 1
    assert output_path.read_text().count("\n") == 1
    assert quarantine_path.read_text().count("\n") == 1
    with db.connection() as conn:
        source_rows = conn.execute(
            select(run_sources_table.c.source_name, rows_table.c.source_row_index)
            .join(
                rows_table,
                (rows_table.c.run_id == run_sources_table.c.run_id) & (rows_table.c.source_node_id == run_sources_table.c.source_node_id),
            )
            .where(rows_table.c.run_id == result.run_id)
            .order_by(rows_table.c.ingest_sequence)
        ).all()

    assert source_rows == [("good", 0), ("bad", 0)]


def test_two_independent_source_branches_end_to_end(tmp_path) -> None:
    orders_path = tmp_path / "orders.csv"
    refunds_path = tmp_path / "refunds.csv"
    orders_output = tmp_path / "orders.jsonl"
    refunds_output = tmp_path / "refunds.jsonl"
    orders_path.write_text("id,total\n1,10\n2,20\n")
    refunds_path.write_text("id,total\nr1,-3\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  orders:
    plugin: csv
    on_success: orders_in
    options:
      path: {orders_path}
      on_validation_failure: discard
      schema:
        mode: observed
  refunds:
    plugin: csv
    on_success: refunds_in
    options:
      path: {refunds_path}
      on_validation_failure: discard
      schema:
        mode: observed
transforms:
  - name: normalize_orders
    plugin: passthrough
    input: orders_in
    on_success: orders_out
    on_error: discard
    options:
      schema:
        mode: observed
  - name: normalize_refunds
    plugin: passthrough
    input: refunds_in
    on_success: refunds_out
    on_error: discard
    options:
      schema:
        mode: observed
sinks:
  orders_out:
    plugin: json
    on_write_failure: discard
    options:
      path: {orders_output}
      format: jsonl
      schema:
        mode: observed
  refunds_out:
    plugin: json
    on_write_failure: discard
    options:
      path: {refunds_output}
      format: jsonl
      schema:
        mode: observed
"""
    )

    from elspeth.cli_helpers import instantiate_plugins_from_config
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.payload_store import FilesystemPayloadStore
    from elspeth.engine.orchestrator import Orchestrator
    from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config

    bundle = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        queues=settings.queues,
    )
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")

    result = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))

    assert result.rows_processed == 3
    assert result.rows_succeeded == 3
    assert orders_output.read_text().count("\n") == 2
    assert refunds_output.read_text().count("\n") == 1
    with db.connection() as conn:
        source_to_sink = conn.execute(
            select(run_sources_table.c.source_name, rows_table.c.source_row_index)
            .join(
                rows_table,
                (rows_table.c.run_id == run_sources_table.c.run_id) & (rows_table.c.source_node_id == run_sources_table.c.source_node_id),
            )
            .where(rows_table.c.run_id == result.run_id)
            .order_by(rows_table.c.ingest_sequence)
        ).all()
    assert source_to_sink == [("orders", 0), ("orders", 1), ("refunds", 0)]


def test_source_only_multi_source_routes_each_source_to_its_own_sink(tmp_path) -> None:
    orders_path = tmp_path / "orders.csv"
    refunds_path = tmp_path / "refunds.csv"
    orders_output = tmp_path / "orders.jsonl"
    refunds_output = tmp_path / "refunds.jsonl"
    orders_path.write_text("id,total\n1,10\n2,20\n")
    refunds_path.write_text("id,total\nr1,-3\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  orders:
    plugin: csv
    on_success: orders_out
    options:
      path: {orders_path}
      on_validation_failure: discard
      schema:
        mode: observed
  refunds:
    plugin: csv
    on_success: refunds_out
    options:
      path: {refunds_path}
      on_validation_failure: discard
      schema:
        mode: observed
sinks:
  orders_out:
    plugin: json
    on_write_failure: discard
    options:
      path: {orders_output}
      format: jsonl
      schema:
        mode: observed
  refunds_out:
    plugin: json
    on_write_failure: discard
    options:
      path: {refunds_output}
      format: jsonl
      schema:
        mode: observed
"""
    )

    from elspeth.cli_helpers import instantiate_plugins_from_config
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.payload_store import FilesystemPayloadStore
    from elspeth.engine.orchestrator import Orchestrator
    from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config

    bundle = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        queues=settings.queues,
    )
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")

    result = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))

    assert result.rows_processed == 3
    assert result.rows_succeeded == 3
    orders_rows = [json.loads(line) for line in orders_output.read_text().splitlines()]
    refunds_rows = [json.loads(line) for line in refunds_output.read_text().splitlines()]
    assert orders_rows == [{"id": "1", "total": "10"}, {"id": "2", "total": "20"}]
    assert refunds_rows == [{"id": "r1", "total": "-3"}]


def test_mixed_direct_and_transformed_sources_route_to_their_own_sinks(tmp_path) -> None:
    direct_path = tmp_path / "direct.csv"
    transformed_path = tmp_path / "transformed.csv"
    direct_output = tmp_path / "direct.jsonl"
    transformed_output = tmp_path / "transformed.jsonl"
    direct_path.write_text("id,total\n1,10\n")
    transformed_path.write_text("id,total\nr1,-3\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  direct_orders:
    plugin: csv
    on_success: direct_out
    options:
      path: {direct_path}
      on_validation_failure: discard
      schema:
        mode: observed
  transformed_refunds:
    plugin: csv
    on_success: refund_inbound
    options:
      path: {transformed_path}
      on_validation_failure: discard
      schema:
        mode: observed
queues:
  refund_inbound: {{}}
transforms:
  - name: normalize_refunds
    plugin: passthrough
    input: refund_inbound
    on_success: transformed_out
    on_error: discard
    options:
      schema:
        mode: observed
sinks:
  direct_out:
    plugin: json
    on_write_failure: discard
    options:
      path: {direct_output}
      format: jsonl
      schema:
        mode: observed
  transformed_out:
    plugin: json
    on_write_failure: discard
    options:
      path: {transformed_output}
      format: jsonl
      schema:
        mode: observed
"""
    )

    from elspeth.cli_helpers import instantiate_plugins_from_config
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.payload_store import FilesystemPayloadStore
    from elspeth.engine.orchestrator import Orchestrator
    from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config

    bundle = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        queues=settings.queues,
    )
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")

    result = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))

    assert result.rows_processed == 2
    assert result.rows_succeeded == 2
    assert [json.loads(line) for line in direct_output.read_text().splitlines()] == [{"id": "1", "total": "10"}]
    assert [json.loads(line) for line in transformed_output.read_text().splitlines()] == [{"id": "r1", "total": "-3"}]


def test_multi_source_aggregation_flushes_once_after_all_sources_exhaust(tmp_path) -> None:
    orders_path = tmp_path / "orders.csv"
    refunds_path = tmp_path / "refunds.csv"
    output_path = tmp_path / "totals.jsonl"
    orders_path.write_text("id,amount\n1,10\n")
    refunds_path.write_text("id,amount\nr1,5\n")

    settings = load_settings_from_yaml_string(
        f"""
sources:
  orders:
    plugin: csv
    on_success: batch_in
    options:
      path: {orders_path}
      on_validation_failure: discard
      schema:
        mode: fixed
        fields:
          - "id: str"
          - "amount: int"
  refunds:
    plugin: csv
    on_success: batch_in
    options:
      path: {refunds_path}
      on_validation_failure: discard
      schema:
        mode: fixed
        fields:
          - "id: str"
          - "amount: int"
queues:
  batch_in: {{}}
aggregations:
  - name: total_amounts
    plugin: batch_stats
    input: batch_in
    on_success: output
    on_error: discard
    trigger:
      count: 3
    output_mode: transform
    options:
      schema:
        mode: observed
      value_field: amount
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}
      format: jsonl
      schema:
        mode: observed
"""
    )

    from elspeth.cli_helpers import instantiate_plugins_from_config
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.payload_store import FilesystemPayloadStore
    from elspeth.engine.orchestrator import Orchestrator
    from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config

    bundle = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        queues=settings.queues,
    )
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")

    result = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))

    assert result.rows_processed == 2
    assert result.rows_succeeded == 1
    rows = [json.loads(line) for line in output_path.read_text().splitlines()]
    assert rows == [
        {
            "batch_size": 2,
            "count": 2,
            "mean": 7.5,
            "sum": 15,
        }
    ]


def test_scheduler_claims_ready_work_and_recovers_expired_leases() -> None:
    from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(
            FieldContract(
                normalized_name="id",
                original_name="id",
                python_type=int,
                required=True,
                source="declared",
            ),
            FieldContract(
                normalized_name="total",
                original_name="total",
                python_type=int,
                required=True,
                source="declared",
            ),
        ),
        locked=True,
    )
    payload = repo.serialize_row_payload(
        PipelineRow(
            {"id": 1, "total": 10},
            contract,
        )
    )
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))

    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
        on_success_sink="default",
    )

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert claimed is not None
    assert claimed.status is TokenWorkStatus.LEASED
    assert claimed.lease_owner == "worker-a"
    assert claimed.row_payload_json == item.row_payload_json
    assert claimed.on_success_sink == "default"
    restored = repo.deserialize_row_payload(claimed.row_payload_json)
    assert restored.to_dict() == {"id": 1, "total": 10}
    assert restored.contract.version_hash() == contract.version_hash()

    assert repo.claim_ready(member_token=_scheduler_member(engine, "worker-b"), lease_owner="worker-b", lease_seconds=30) is None

    expire_lease(engine, item.work_item_id)
    expire_worker(engine, "worker-a", seconds_ago=3600)
    recovered = repo.recover_expired_leases(
        coordination_token=_scheduler_leader(engine),
    )
    assert recovered == 1

    reclaimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-b"), lease_owner="worker-b", lease_seconds=30)
    assert reclaimed is not None
    assert reclaimed.status is TokenWorkStatus.LEASED
    assert reclaimed.lease_owner == "worker-b"
    assert reclaimed.on_success_sink == "default"
    assert reclaimed.attempt == item.attempt + 1
    assert reclaimed.work_item_id != item.work_item_id


def test_scheduler_recover_expired_leases_skips_caller_owned_leases() -> None:
    """Regression: a worker must not reap its own still-running lease.

    ``recover_expired_leases`` is for crash-recovery — it returns work held by
    *other* workers (a previous crashed RowProcessor with a different uuid, or
    in future a peer worker) back to READY. When a token's processing exceeds
    the lease window (LLM/HTTP pipelines easily exceed the 300s default), the
    next scheduler iteration must NOT silently reap the in-flight worker's
    lease — doing so leaves the worker holding a stale ``expected_lease_owner``
    that fails CAS in ``mark_terminal`` / ``mark_pending_sink`` / ``mark_blocked``
    and kills the run with ``AuditIntegrityError``.

    archived issue elspeth-941f1508f5.
    """
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    contract = SchemaContract(mode="OBSERVED", fields=(), locked=True)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, contract))
    _insert_scheduler_owner_records(
        engine,
        token_specs=(("token-caller", "row-caller", 0), ("token-prior", "row-prior", 1)),
        node_ids=("normalize",),
    )

    caller_owner = _scheduler_leader(engine).worker_id
    prior_owner = "row-processor:run-1:prior-crashed-uuid"

    caller_item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-caller",
        row_id="row-caller",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    prior_item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-prior",
        row_id="row-prior",
        node_id="normalize",
        step_index=1,
        ingest_sequence=1,
        row_payload_json=payload,
    )

    caller_claim = repo.claim_ready(
        member_token=_scheduler_member(engine, caller_owner),
        lease_owner=caller_owner,
        lease_seconds=30,
    )
    prior_claim = repo.claim_ready(
        member_token=_scheduler_member(engine, prior_owner),
        lease_owner=prior_owner,
        lease_seconds=30,
    )
    assert caller_claim is not None
    assert prior_claim is not None
    assert caller_claim.lease_owner == caller_owner
    assert prior_claim.lease_owner == prior_owner
    assert {caller_claim.work_item_id, prior_claim.work_item_id} == {
        caller_item.work_item_id,
        prior_item.work_item_id,
    }

    # Both leases are expired on the database clock. The caller is still
    # mid-iteration — its lease must NOT be recovered.
    expire_lease(engine, caller_claim.work_item_id)
    expire_lease(engine, prior_claim.work_item_id)
    # Age both registry heartbeats so the caller exclusion is the only
    # protection for the leader's item, independently of registry liveness.
    expire_worker(engine, caller_owner, seconds_ago=3600)
    expire_worker(engine, prior_owner, seconds_ago=3600)
    recovered = repo.recover_expired_leases(
        coordination_token=_scheduler_leader(engine),
    )
    assert recovered == 1, "Only the prior worker's lease should have been recovered"

    with engine.connect() as conn:
        rows = {
            row.work_item_id: (row.status, row.lease_owner, row.attempt)
            for row in conn.execute(
                select(
                    token_work_items_table.c.work_item_id,
                    token_work_items_table.c.status,
                    token_work_items_table.c.lease_owner,
                    token_work_items_table.c.attempt,
                )
            ).all()
        }

    caller_row = rows[caller_claim.work_item_id]
    assert caller_row == (TokenWorkStatus.LEASED.value, caller_owner, caller_claim.attempt), f"Caller's lease was clobbered: {caller_row!r}"

    # The prior worker's row was rewritten with a bumped attempt + new work_item_id
    # under READY status; the original work_item_id no longer exists.
    assert prior_claim.work_item_id not in rows
    surviving_prior = [
        (work_item_id, status, lease_owner, attempt)
        for work_item_id, (status, lease_owner, attempt) in rows.items()
        if work_item_id != caller_claim.work_item_id
    ]
    assert len(surviving_prior) == 1
    _, prior_status, prior_lease_owner, prior_attempt = surviving_prior[0]
    assert prior_status == TokenWorkStatus.READY.value
    assert prior_lease_owner is None
    assert prior_attempt == prior_claim.attempt + 1


def test_scheduler_recover_expired_leases_skips_pending_sink_row_with_fresh_lease() -> None:
    """Regression: ``recover_expired_leases`` must not clobber a peer's fresh lease
    on a PENDING_SINK row across the SELECT → per-row UPDATE window.

    PENDING_SINK-recovery keeps the row's existing ``work_item_id`` (unlike
    READY-recovery, which rotates the id when bumping the attempt). Without a
    ``lease_expires_at < now`` predicate on the UPDATE, a peer reaper that
    returns the row to PENDING_SINK followed by a peer claimant that re-leases
    it between the caller's SELECT and UPDATE would have its fresh lease
    silently overwritten with ``lease_owner=NULL`` and a regressed status.

    The race is simulated with ``before_cursor_execute``: between the caller's
    SELECT (which observed the expired row) and the per-row UPDATE, a peer
    transitions the same row to ``LEASED`` with a fresh ``lease_expires_at``
    and a different ``lease_owner``. With the symmetric predicate on the
    UPDATE, the UPDATE matches 0 rows and ``recovered`` returns 0; without the
    fix, ``recovered`` returns 1 and the peer's lease is destroyed.

    archived issue elspeth-28aaa36a62 (G1 P2).
    """
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))
    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    # Worker-a leases the row, then its lease expires.
    first_claim = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert first_claim is not None
    # Promote the row to a PENDING_SINK-shaped state with an expired lease so
    # the recovery sweep's SELECT will observe it as a PENDING_SINK candidate.
    with engine.begin() as conn:
        conn.execute(
            token_work_items_table.update()
            .where(token_work_items_table.c.work_item_id == item.work_item_id)
            .values(
                pending_sink_name="default",
                pending_outcome="success",
                pending_path="default_flow",
                lease_expires_at=read_landscape_transaction_time(conn) - timedelta(seconds=1),  # expired on the database clock
            )
        )

    expire_worker(engine, "worker-a", seconds_ago=3600)
    _scheduler_member(engine, "peer-claimant")
    # Keep registry liveness out of this CAS proof: the fresh item deadline
    # must itself prevent the reaper from overwriting the raced lease.
    expire_worker(engine, "peer-claimant", seconds_ago=3600)
    raced = False
    raced_at = landscape_database_now(engine)
    fresh_expires_at = raced_at + timedelta(seconds=300)

    @event.listens_for(engine, "before_cursor_execute")
    def peer_re_leases_between_select_and_update(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        nonlocal raced
        if raced or not _is_token_work_items_update(context):
            return
        raced = True
        # Simulate: peer reaper has already returned the row to PENDING_SINK
        # and peer claimant has re-leased it with a fresh lease window.
        cursor.execute(
            "UPDATE token_work_items SET status = ?, lease_owner = ?, lease_expires_at = ?, updated_at = ? WHERE work_item_id = ?",
            (
                TokenWorkStatus.LEASED.value,
                "peer-claimant",
                fresh_expires_at.isoformat(sep=" "),
                raced_at.isoformat(sep=" "),
                item.work_item_id,
            ),
        )

    recovered = repo.recover_expired_leases(coordination_token=_scheduler_leader(engine))
    assert raced is True
    # With the fix, the UPDATE's ``lease_expires_at < now`` predicate spots the
    # peer's fresh lease and matches zero rows; without it, ``recovered`` would
    # be 1 and the row below would show ``lease_owner=NULL`` (clobbered).
    assert recovered == 0
    with engine.connect() as conn:
        row = conn.execute(
            select(
                token_work_items_table.c.status,
                token_work_items_table.c.lease_owner,
                token_work_items_table.c.lease_expires_at,
            ).where(token_work_items_table.c.work_item_id == item.work_item_id)
        ).one()
    assert row.status == TokenWorkStatus.LEASED.value
    assert row.lease_owner == "peer-claimant"
    # Compare via .replace(tzinfo=...) because SQLite stores naive ISO strings.
    assert row.lease_expires_at.replace(tzinfo=UTC) == fresh_expires_at


def test_scheduler_recover_expired_leases_reaps_null_owner_wedged_row() -> None:
    """Regression: ``lease_owner IS NULL`` rows with expired leases must be reaped.

    SQLite three-valued logic makes ``NULL != 'caller_owner'`` evaluate to NULL
    (not TRUE), so a row wedged with ``status=LEASED`` and ``lease_owner=NULL``
    is invisible to a sweep that only filters on ``lease_owner != caller_owner``.
    Such rows represent a Tier-1 invariant violation we want to *recover from*,
    not leak. The OR-NULL predicate makes them recoverable.

    archived issue elspeth-28aaa36a62 (G1 P2, adjacent embedded-database-reviewer fix).
    """
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))
    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    # Forge an invariant-violating wedge: status=LEASED but lease_owner=NULL.
    # ``ck_token_work_items_lease_owner_required_when_leased`` (elspeth-36d5635402)
    # now actually rejects this in normal writes; the wedge can still appear in
    # production via direct DB tampering, manual operator UPDATE, schema
    # migration drift, or restore from a backup taken before the CHECK
    # literal was corrected. ``recover_expired_leases`` is defence-in-depth
    # for those out-of-band scenarios, so the test temporarily bypasses
    # ``ignore_check_constraints`` to construct the otherwise-unreachable
    # input state.
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
        conn.execute(
            token_work_items_table.update()
            .where(token_work_items_table.c.work_item_id == item.work_item_id)
            .values(
                status=TokenWorkStatus.LEASED.value,
                lease_owner=None,
                lease_expires_at=read_landscape_transaction_time(conn) - timedelta(seconds=1),
            )
        )
        conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")

    recovered = repo.recover_expired_leases(
        coordination_token=_scheduler_leader(engine),
    )
    assert recovered == 1
    with engine.connect() as conn:
        row = conn.execute(
            select(token_work_items_table.c.status, token_work_items_table.c.lease_owner).where(token_work_items_table.c.run_id == "run-1")
        ).one()
    assert row.status == TokenWorkStatus.READY.value
    assert row.lease_owner is None


@pytest.mark.parametrize("transition", ["blocked", "terminal", "failed"])
def test_scheduler_claimed_transition_rejects_stale_lease_owner_after_reclaim(transition: _SchedulerTransition) -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))

    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    first_claim = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert first_claim is not None
    assert first_claim.work_item_id == item.work_item_id

    expire_lease(engine, item.work_item_id)
    expire_worker(engine, "worker-a", seconds_ago=3600)
    recovered = repo.recover_expired_leases(
        coordination_token=_scheduler_leader(engine),
    )
    assert recovered == 1
    second_claim = repo.claim_ready(member_token=_scheduler_member(engine, "worker-b"), lease_owner="worker-b", lease_seconds=30)
    assert second_claim is not None
    assert second_claim.work_item_id != item.work_item_id
    assert second_claim.attempt == item.attempt + 1

    with pytest.raises(AuditIntegrityError, match=r"expected lease_owner 'worker-a'.*actual lease_owner 'worker-b'"):
        _apply_scheduler_transition(
            repo,
            transition,
            member_token=_scheduler_member(engine, "worker-a"),
            work_item_id=second_claim.work_item_id,
            expected_lease_owner="worker-a",
        )

    with engine.connect() as conn:
        row = conn.execute(
            select(token_work_items_table.c.status, token_work_items_table.c.lease_owner).where(
                token_work_items_table.c.work_item_id == second_claim.work_item_id
            )
        ).one()
    assert row == (TokenWorkStatus.LEASED.value, "worker-b")


@pytest.mark.parametrize(
    ("row_payload_json", "message"),
    [
        ("not json", "Corrupt scheduler row payload JSON"),
        ('"a string"', "expected object, got str"),
        ("[1, 2, 3]", "expected object, got list"),
        ("null", "expected object, got NoneType"),
        ('{"contract": {}}', "missing 'row'"),
        ('{"row": {}}', "missing 'contract'"),
        ('{"row": [], "contract": {}}', "row must be object, got list"),
        ('{"row": {}, "contract": "not-an-object"}', "contract must be object, got str"),
    ],
)
def test_scheduler_deserialize_row_payload_rejects_corrupt_payload_branches(row_payload_json: str, message: str) -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    with pytest.raises(AuditIntegrityError, match=message):
        TokenSchedulerRepository.deserialize_row_payload(row_payload_json)


def test_scheduler_claim_ready_returns_none_when_selected_row_was_claimed_by_peer() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))
    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    _scheduler_member(engine, "worker-a")
    _scheduler_member(engine, "worker-racer")
    raced = False

    @event.listens_for(engine, "before_cursor_execute")
    def lease_selected_item_before_claim_update(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        nonlocal raced
        if raced or not _is_token_work_items_update(context):
            return
        raced = True
        cursor.execute(
            "UPDATE token_work_items SET status = ?, lease_owner = ?, lease_expires_at = ?, updated_at = ? WHERE work_item_id = ?",
            (
                TokenWorkStatus.LEASED.value,
                "worker-racer",
                (now + timedelta(seconds=30)).isoformat(sep=" "),
                now.isoformat(sep=" "),
                item.work_item_id,
            ),
        )

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)

    assert raced is True
    assert claimed is None
    with engine.connect() as conn:
        row = conn.execute(
            select(token_work_items_table.c.status, token_work_items_table.c.lease_owner).where(
                token_work_items_table.c.work_item_id == item.work_item_id
            )
        ).one()
    assert row.status == TokenWorkStatus.LEASED.value
    assert row.lease_owner == "worker-racer"


def test_scheduler_claim_pending_sink_returns_none_when_selected_row_was_claimed_by_peer() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus
    from elspeth.core.landscape.schema import scheduler_events_table

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))
    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    first_claim = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert first_claim is not None
    repo.mark_pending_sink(
        member_token=_scheduler_member(engine, "worker-a"),
        work_item_id=item.work_item_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome="success",
        path="default_flow",
        error_hash=None,
        error_message=None,
        expected_lease_owner="worker-a",
    )
    _scheduler_member(engine, "worker-racer")
    raced = False

    @event.listens_for(engine, "before_cursor_execute")
    def lease_selected_pending_sink_before_claim_update(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        nonlocal raced
        if raced or not _is_token_work_items_update(context):
            return
        raced = True
        cursor.execute(
            "UPDATE token_work_items SET status = ?, lease_owner = ?, lease_expires_at = ?, updated_at = ? WHERE work_item_id = ?",
            (
                TokenWorkStatus.LEASED.value,
                "worker-racer",
                (now + timedelta(seconds=30)).isoformat(sep=" "),
                now.isoformat(sep=" "),
                item.work_item_id,
            ),
        )

    claimed = repo.claim_pending_sink(
        coordination_token=_scheduler_leader(engine), lease_owner=_scheduler_leader(engine).worker_id, lease_seconds=30
    )

    assert raced is True
    assert claimed is None
    with engine.connect() as conn:
        row = conn.execute(
            select(token_work_items_table.c.status, token_work_items_table.c.lease_owner).where(
                token_work_items_table.c.work_item_id == item.work_item_id
            )
        ).one()
        caller_claim_events = conn.execute(
            select(scheduler_events_table.c.event_id).where(
                scheduler_events_table.c.run_id == "run-1",
                scheduler_events_table.c.event_type == SchedulerEventType.CLAIM_PENDING_SINK.value,
            )
        ).all()
    assert row.status == TokenWorkStatus.LEASED.value
    assert row.lease_owner == "worker-racer"
    assert caller_claim_events == []


def test_scheduler_claim_ready_two_workers_claim_distinct_items() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(
        engine,
        token_specs=(("token-1", "row-1", 0), ("token-2", "row-2", 1)),
        node_ids=("normalize",),
    )

    first = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    second = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-2",
        row_id="row-2",
        node_id="normalize",
        step_index=1,
        ingest_sequence=1,
        row_payload_json=payload,
    )

    claimed_a = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    claimed_b = repo.claim_ready(member_token=_scheduler_member(engine, "worker-b"), lease_owner="worker-b", lease_seconds=30)

    assert claimed_a is not None
    assert claimed_b is not None
    assert {claimed_a.work_item_id, claimed_b.work_item_id} == {first.work_item_id, second.work_item_id}
    assert claimed_a.work_item_id != claimed_b.work_item_id
    assert claimed_a.status is TokenWorkStatus.LEASED
    assert claimed_b.status is TokenWorkStatus.LEASED
    assert {claimed_a.lease_owner, claimed_b.lease_owner} == {"worker-a", "worker-b"}


def test_scheduler_claim_ready_tiebreaks_by_work_item_id_on_same_tick() -> None:
    """Regression: cross-source same-tick collisions must order by ``work_item_id``.

    When two rows share ``(ingest_sequence, step_index, created_at)``
    (cross-source ingests in the same monotonic tick), the ORDER BY appended
    ``work_item_id`` as the final tiebreaker (elspeth-6cb89db535). Without it,
    SQLite ordering is implementation-defined for the tied prefix, and a
    downstream observer that hashes the order of emitted RowResults would see
    a non-deterministic sequence across re-runs.

    The test forces the tie by writing two ``token_work_items`` rows directly
    with identical ordering columns and asserts ``claim_ready`` returns the
    lex-min ``work_item_id`` first.
    """
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(
        engine,
        token_specs=(("token-1", "row-1", 0), ("token-2", "row-2", 1)),
        node_ids=("normalize",),
    )
    # Force identical ordering columns on the work items themselves. Rows from
    # different sources can produce work items sharing
    # ``(ingest_sequence, step_index, created_at)`` after upstream
    # coalescing/forking even though the underlying ``rows`` records carry
    # distinct ``ingest_sequence`` values (one per source). ``work_item_id`` is
    # the only discriminator left.
    with engine.begin() as conn:
        conn.execute(
            token_work_items_table.insert().values(
                work_item_id="wi-zzz",
                run_id="run-1",
                token_id="token-2",
                row_id="row-2",
                node_id="normalize",
                step_index=1,
                ingest_sequence=0,
                row_payload_json=payload,
                status=TokenWorkStatus.READY.value,
                attempt=0,
                available_at=now,
                created_at=now,
                updated_at=now,
                lineage_path_json="[]",
            )
        )
        conn.execute(
            token_work_items_table.insert().values(
                work_item_id="wi-aaa",
                run_id="run-1",
                token_id="token-1",
                row_id="row-1",
                node_id="normalize",
                step_index=1,
                ingest_sequence=0,
                row_payload_json=payload,
                status=TokenWorkStatus.READY.value,
                attempt=0,
                available_at=now,
                created_at=now,
                updated_at=now,
                lineage_path_json="[]",
            )
        )

    first = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    second = repo.claim_ready(member_token=_scheduler_member(engine, "worker-b"), lease_owner="worker-b", lease_seconds=30)
    assert first is not None and second is not None
    # Lex-min wins the tie.
    assert first.work_item_id == "wi-aaa"
    assert second.work_item_id == "wi-zzz"


def _apply_scheduler_transition(
    repo,
    transition: _SchedulerTransition,
    *,
    member_token: WorkerMembershipToken,
    work_item_id: str,
    expected_lease_owner: str = "worker-a",
):
    if transition == "blocked":
        return repo.mark_blocked(
            member_token=member_token,
            work_item_id=work_item_id,
            # The transition contract under test is status/lease, not the held row.
            row_payload_json="{}",
            queue_key="queue:inbound",
            barrier_key="barrier:row-1",
            expected_lease_owner=expected_lease_owner,
        )
    if transition == "terminal":
        return repo.mark_terminal(member_token=member_token, work_item_id=work_item_id, expected_lease_owner=expected_lease_owner)
    if transition == "failed":
        return repo.mark_failed(member_token=member_token, work_item_id=work_item_id, expected_lease_owner=expected_lease_owner)
    raise AssertionError(f"Unhandled scheduler transition {transition!r}")


def _make_tier1_engine() -> Tier1Engine:
    """Create a Tier-1-compliant in-memory SQLite engine for scheduler tests.

    Mirrors :meth:`LandscapeDB.in_memory` but without creating schema or a
    LandscapeDB instance — the engine is passed directly to
    :class:`~elspeth.core.landscape.scheduler_repository.TokenSchedulerRepository`
    in tests that need to control schema setup themselves.

    ``LandscapeDB._configure_sqlite`` + ``LandscapeDB._verify_sqlite_pragmas``
    guarantee the engine satisfies the Tier-1 PRAGMA invariants the scheduler
    requires (``foreign_keys=ON``, ``journal_mode=wal/memory``).
    """
    from sqlalchemy import create_engine as _create_engine

    engine = _create_engine("sqlite:///:memory:", echo=False)
    LandscapeDB._configure_sqlite(engine)
    LandscapeDB._verify_sqlite_pragmas(engine, "sqlite:///:memory:")
    return Tier1Engine(engine)


def _insert_scheduler_owner_records(
    engine,
    *,
    run_id: str = "run-1",
    token_specs: tuple[tuple[str, str, int], ...] = (("token-1", "row-1", 0),),
    node_ids: tuple[str, ...] = ("normalize",),
    source_node_id: str | None = None,
) -> None:
    source_node_id = source_node_id or f"source:{run_id}"
    coordination = RunCoordinationRepository(engine)
    now = datetime.now(UTC)
    with engine.begin() as conn:
        if conn.execute(select(runs_table.c.run_id).where(runs_table.c.run_id == run_id)).scalar_one_or_none() is None:
            conn.execute(
                insert(runs_table).values(
                    run_id=run_id,
                    started_at=now,
                    config_hash=fake_sha256("config"),
                    settings_json="{}",
                    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                    canonical_version="v1",
                    status="running",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
        registered_nodes = conn.execute(
            select(nodes_table.c.node_id).where(nodes_table.c.run_id == run_id, nodes_table.c.node_id.in_((source_node_id, *node_ids)))
        ).scalars()
        missing_nodes = {source_node_id, *node_ids} - set(registered_nodes)
        for node_id in sorted(missing_nodes):
            conn.execute(
                insert(nodes_table).values(
                    run_id=run_id,
                    node_id=node_id,
                    plugin_name="csv" if node_id == source_node_id else "identity",
                    node_type=NodeType.SOURCE.value if node_id == source_node_id else NodeType.TRANSFORM.value,
                    plugin_version="1.0",
                    determinism="deterministic",
                    config_hash=fake_sha256("config"),
                    config_json="{}",
                    registered_at=now,
                )
            )
        for token_id, row_id, ingest_sequence in token_specs:
            if conn.execute(select(rows_table.c.row_id).where(rows_table.c.row_id == row_id)).scalar_one_or_none() is None:
                conn.execute(
                    insert(rows_table).values(
                        row_id=row_id,
                        run_id=run_id,
                        source_node_id=source_node_id,
                        row_index=ingest_sequence,
                        source_row_index=ingest_sequence,
                        ingest_sequence=ingest_sequence,
                        source_data_hash=fake_sha256(f"hash-{row_id}"),
                        created_at=now,
                    )
                )
            if conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.token_id == token_id)).scalar_one_or_none() is None:
                conn.execute(
                    insert(tokens_table).values(
                        token_id=token_id,
                        row_id=row_id,
                        run_id=run_id,
                        created_at=now,
                    )
                )
        # Register the leader's membership and seat through the production API.
        if (
            conn.execute(select(run_coordination_table.c.run_id).where(run_coordination_table.c.run_id == run_id)).scalar_one_or_none()
            is None
        ):
            coordination.register_run_leader_on(
                conn,
                run_id=run_id,
                worker_id=f"leader:{run_id}",
                window_seconds=3600,
            )


def _scheduler_leader(engine: Tier1Engine, run_id: str = "run-1") -> CoordinationToken:
    leader = RunCoordinationRepository(engine).seat_holder(run_id=run_id)
    assert leader is not None
    return CoordinationToken(run_id=run_id, worker_id=leader.leader_worker_id, leader_epoch=leader.leader_epoch)


def _scheduler_member(engine: Tier1Engine, worker_id: str, run_id: str = "run-1") -> WorkerMembershipToken:
    """Admit a fixture worker once; existing membership is never renewed or revived."""
    with engine.connect() as conn:
        exists = conn.execute(select(run_workers_table.c.worker_id).where(run_workers_table.c.worker_id == worker_id)).first()
    if exists is not None:
        return member_token_for(engine, worker_id=worker_id, run_id=run_id)
    return RunCoordinationRepository(engine).admit_follower(
        run_id=run_id,
        worker_id=worker_id,
        config_hash=fake_sha256("config"),
        window_seconds=3600,
    )


def _enqueue_scheduler_test_item(repo, *, engine, token_id: str = "token-1", ingest_sequence: int = 0):
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract

    metadata.create_all(engine)
    _insert_scheduler_owner_records(
        engine,
        token_specs=((token_id, f"row-{ingest_sequence + 1}", ingest_sequence),),
    )
    payload = repo.serialize_row_payload(PipelineRow({"id": ingest_sequence + 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    return repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id=token_id,
        row_id=f"row-{ingest_sequence + 1}",
        node_id="normalize",
        step_index=1,
        ingest_sequence=ingest_sequence,
        row_payload_json=payload,
    )


def test_scheduler_repository_rejects_token_from_other_run() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    _insert_scheduler_owner_records(engine, run_id="run-A", token_specs=(), node_ids=("normalize",))
    _insert_scheduler_owner_records(engine, run_id="run-B", token_specs=(("token-cross", "row-cross", 0),), node_ids=())
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))

    with pytest.raises(AuditIntegrityError, match=r"token_id='token-cross'.*run_id='run-A'"):
        repo.enqueue_ready(
            member_token=_scheduler_leader(engine, "run-A").membership,
            token_id="token-cross",
            row_id="row-cross",
            node_id="normalize",
            step_index=1,
            ingest_sequence=0,
            row_payload_json=payload,
        )


def test_scheduler_repository_rejects_node_from_other_run() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    _insert_scheduler_owner_records(engine, run_id="run-A", token_specs=(("token-1", "row-1", 0),), node_ids=())
    _insert_scheduler_owner_records(engine, run_id="run-B", token_specs=(), node_ids=("normalize",))
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))

    with pytest.raises(AuditIntegrityError, match=r"node_id='normalize'.*run_id='run-A'"):
        repo.enqueue_ready(
            member_token=_scheduler_leader(engine, "run-A").membership,
            token_id="token-1",
            row_id="row-1",
            node_id="normalize",
            step_index=1,
            ingest_sequence=0,
            row_payload_json=payload,
        )


def test_scheduler_repository_rejects_ready_work_with_wrong_ingest_sequence() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 7),), node_ids=("normalize",))
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))

    with pytest.raises(AuditIntegrityError, match=r"row_id='row-1'.*ingest_sequence=7.*not scheduled ingest_sequence=8"):
        repo.enqueue_ready(
            member_token=_scheduler_leader(engine).membership,
            token_id="token-1",
            row_id="row-1",
            node_id="normalize",
            step_index=1,
            ingest_sequence=8,
            row_payload_json=payload,
        )


def test_scheduler_repository_allows_terminal_cursor_without_fake_node() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    _insert_scheduler_owner_records(engine, token_specs=(("token-terminal", "row-terminal", 0),), node_ids=())
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))

    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-terminal",
        row_id="row-terminal",
        node_id=None,
        step_index=99,
        ingest_sequence=0,
        row_payload_json=payload,
    )

    assert item.node_id is None
    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-terminal"), lease_owner="worker-terminal", lease_seconds=30)
    assert claimed is not None
    assert claimed.status is TokenWorkStatus.LEASED
    assert claimed.node_id is None


def test_scheduler_repository_idempotently_accepts_duplicate_enqueue_with_identical_cursor() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(
        PipelineRow({"id": 1, "secret": "do-not-leak"}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )

    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )

    assert item.run_id == "run-1"
    assert item.token_id == "token-1"
    duplicate = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )

    assert duplicate == item


def test_scheduler_repository_rejects_duplicate_enqueue_with_incompatible_cursor() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.errors import LandscapeRecordError
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))
    repo = TokenSchedulerRepository(engine)
    payload = repo.serialize_row_payload(
        PipelineRow({"id": 1, "secret": "do-not-leak"}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )
    repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )

    with pytest.raises(LandscapeRecordError) as exc_info:
        repo.enqueue_ready(
            member_token=_scheduler_leader(engine).membership,
            token_id="token-1",
            row_id="row-1",
            node_id="normalize",
            step_index=2,
            ingest_sequence=0,
            row_payload_json=payload,
        )

    message = str(exc_info.value)
    assert "run_id='run-1'" in message
    assert "token_id='token-1'" in message
    assert "row_id='row-1'" in message
    assert "node_id='normalize'" in message
    assert "attempt=1" in message
    assert "do-not-leak" not in message


@pytest.mark.parametrize("transition", ["blocked", "terminal", "failed"])
def test_scheduler_transitions_raise_for_missing_work_item(transition: _SchedulerTransition) -> None:
    from sqlite3 import Cursor

    from elspeth.contracts.errors import SchedulerLeaseLostError
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.core.landscape.schema import scheduler_events_table

    engine = _make_tier1_engine()
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    _enqueue_scheduler_test_item(repo, engine=engine)

    member = _scheduler_member(engine, "worker-a")
    missing = f"missing-{transition}"
    with engine.connect() as conn:
        item_before = conn.execute(select(token_work_items_table)).one()
        events_before = conn.execute(select(scheduler_events_table)).all()

    # A claimed item can disappear during legitimate lease recovery. Check
    # the requested transition reached the write before testing that distinction.
    updates: list[tuple[str, int]] = []

    @event.listens_for(engine, "after_cursor_execute", named=True)
    def observe_transition(cursor: Cursor, context: DefaultExecutionContext, **kwargs: object) -> None:
        if _is_token_work_items_update(context):
            updates.append((context.compiled_parameters[0]["status"], cursor.rowcount))

    with pytest.raises(AuditIntegrityError, match=r"^Missing claimed scheduler item without a recovery event$") as refused:
        _apply_scheduler_transition(repo, transition, member_token=member, work_item_id=missing)

    assert updates == [(transition, 0)]
    lost = refused.value.__cause__
    assert isinstance(lost, SchedulerLeaseLostError)
    assert (lost.run_id, lost.work_item_id, lost.lease_owner) == ("run-1", missing, "worker-a")
    with engine.connect() as conn:
        assert conn.execute(select(token_work_items_table)).one() == item_before
        assert conn.execute(select(scheduler_events_table)).all() == events_before


@pytest.mark.parametrize("transition", ["blocked", "terminal", "failed"])
def test_scheduler_transitions_raise_when_work_item_already_in_target_status(transition: _SchedulerTransition) -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)
    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert claimed is not None

    _apply_scheduler_transition(repo, transition, member_token=_scheduler_member(engine, "worker-a"), work_item_id=item.work_item_id)

    with pytest.raises(AuditIntegrityError, match=f"transition to '{transition.upper()}'.*work_item_id='{item.work_item_id}'"):
        _apply_scheduler_transition(repo, transition, member_token=_scheduler_member(engine, "worker-a"), work_item_id=item.work_item_id)


@pytest.mark.parametrize("transition", ["blocked", "terminal"])
def test_scheduler_transitions_raise_when_work_item_is_not_leased(transition: _SchedulerTransition) -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)

    with pytest.raises(AuditIntegrityError, match=f"transition to '{transition.upper()}'.*expected status LEASED"):
        _apply_scheduler_transition(repo, transition, member_token=_scheduler_member(engine, "worker-a"), work_item_id=item.work_item_id)


def test_scheduler_marks_failed_clears_lease_and_blocks_reclaim() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert claimed is not None
    assert claimed.lease_owner == "worker-a"
    assert claimed.lease_expires_at is not None

    failed = repo.mark_failed(
        member_token=_scheduler_member(engine, "worker-a"),
        work_item_id=item.work_item_id,
        expected_lease_owner="worker-a",
    )

    assert failed.status is TokenWorkStatus.FAILED
    assert failed.lease_owner is None
    assert failed.lease_expires_at is None
    assert repo.count_active_work(run_id="run-1") == 0
    assert repo.claim_ready(member_token=_scheduler_member(engine, "worker-b"), lease_owner="worker-b", lease_seconds=30) is None


def test_scheduler_requeues_blocks_and_marks_terminal_with_leased_ownership() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(
        engine,
        token_specs=(("token-1", "row-1", 0), ("token-2", "row-2", 1)),
        node_ids=("normalize",),
    )

    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert claimed is not None
    assert claimed.status is TokenWorkStatus.LEASED

    now + timedelta(seconds=10)
    blocked = repo.mark_blocked(
        member_token=_scheduler_member(engine, "worker-a"),
        work_item_id=item.work_item_id,
        row_payload_json=item.row_payload_json,
        queue_key="queue:inbound",
        barrier_key="barrier:row-1",
        expected_lease_owner="worker-a",
    )
    assert blocked.status is TokenWorkStatus.BLOCKED
    assert blocked.queue_key == "queue:inbound"
    assert blocked.barrier_key == "barrier:row-1"
    restarted_repo = TokenSchedulerRepository(engine)
    assert restarted_repo.count_active_work(run_id="run-1") == 1
    assert restarted_repo.claim_ready(member_token=_scheduler_member(engine, "worker-c"), lease_owner="worker-c", lease_seconds=30) is None

    completed = repo.mark_blocked_barrier_terminal(
        barrier_key="barrier:row-1",
        token_ids=("token-1",),
        coordination_token=_scheduler_leader(engine),
    )
    assert completed == 1
    assert restarted_repo.count_active_work(run_id="run-1") == 0

    second = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-2",
        row_id="row-2",
        node_id="normalize",
        step_index=1,
        ingest_sequence=1,
        row_payload_json=payload,
    )
    claimed_second = repo.claim_ready(member_token=_scheduler_member(engine, "worker-d"), lease_owner="worker-d", lease_seconds=30)
    assert claimed_second is not None
    assert claimed_second.work_item_id == second.work_item_id

    terminal = repo.mark_terminal(
        member_token=_scheduler_member(engine, "worker-d"), work_item_id=second.work_item_id, expected_lease_owner="worker-d"
    )
    assert terminal.status is TokenWorkStatus.TERMINAL
    with pytest.raises(AuditIntegrityError, match=f"work_item_id='{second.work_item_id}'"):
        repo.mark_terminal(
            member_token=_scheduler_member(engine, "worker-d"),
            work_item_id=second.work_item_id,
            expected_lease_owner="worker-d",
        )
    assert repo.claim_ready(member_token=_scheduler_member(engine, "worker-c"), lease_owner="worker-c", lease_seconds=30) is None


def test_scheduler_barrier_completion_only_terminalizes_consumed_tokens() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(
        engine,
        token_specs=(("token-row-1-branch-a", "row-1", 0), ("token-row-2-branch-a", "row-2", 1)),
        node_ids=("coalesce_merge",),
    )
    first = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-row-1-branch-a",
        row_id="row-1",
        node_id="coalesce_merge",
        step_index=3,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    second = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-row-2-branch-a",
        row_id="row-2",
        node_id="coalesce_merge",
        step_index=3,
        ingest_sequence=1,
        row_payload_json=payload,
    )
    first_claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert first_claimed is not None
    assert first_claimed.work_item_id == first.work_item_id
    repo.mark_blocked(
        member_token=_scheduler_member(engine, "worker-a"),
        work_item_id=first.work_item_id,
        row_payload_json=first.row_payload_json,
        queue_key=None,
        barrier_key="merge",
        expected_lease_owner="worker-a",
    )

    second_claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-b"), lease_owner="worker-b", lease_seconds=30)
    assert second_claimed is not None
    assert second_claimed.work_item_id == second.work_item_id
    repo.mark_blocked(
        member_token=_scheduler_member(engine, "worker-b"),
        work_item_id=second.work_item_id,
        row_payload_json=second.row_payload_json,
        queue_key=None,
        barrier_key="merge",
        expected_lease_owner="worker-b",
    )

    completed = repo.mark_blocked_barrier_terminal(
        barrier_key="merge",
        token_ids=("token-row-1-branch-a",),
        coordination_token=_scheduler_leader(engine),
    )

    assert completed == 1
    assert repo.count_active_work(run_id="run-1") == 1
    with engine.connect() as conn:
        rows = conn.execute(
            select(token_work_items_table.c.token_id, token_work_items_table.c.status)
            .where(token_work_items_table.c.run_id == "run-1")
            .order_by(token_work_items_table.c.ingest_sequence)
        ).all()
    assert rows == [
        ("token-row-1-branch-a", TokenWorkStatus.TERMINAL.value),
        ("token-row-2-branch-a", TokenWorkStatus.BLOCKED.value),
    ]


def test_scheduler_unresolved_work_excludes_durable_sink_handoffs() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))

    assert repo.count_unresolved_work(run_id="run-1") == 1
    assert repo.summarize_unresolved_work(run_id="run-1") == ("status=ready, queue=None, barrier=None, count=1",)

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert claimed is not None
    assert repo.count_unresolved_work(run_id="run-1") == 1

    repo.mark_pending_sink(
        member_token=_scheduler_member(engine, "worker-a"),
        work_item_id=item.work_item_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome="success",
        path="default_flow",
        error_hash=None,
        error_message=None,
        expected_lease_owner="worker-a",
    )
    assert repo.count_unresolved_work(run_id="run-1") == 0
    assert repo.summarize_unresolved_work(run_id="run-1") == ()
    assert repo.count_active_work(run_id="run-1") == 1

    reclaimed = repo.claim_pending_sink(
        coordination_token=_scheduler_leader(engine), lease_owner=_scheduler_leader(engine).worker_id, lease_seconds=30
    )
    assert reclaimed is not None
    assert reclaimed.pending_sink_name == "sink-a"
    assert repo.count_unresolved_work(run_id="run-1") == 0

    terminalized = repo.mark_pending_sink_terminal(
        token_id="token-1",
        expected_lease_owner=_scheduler_leader(engine).worker_id,
        coordination_token=_scheduler_leader(engine),
    )
    assert terminalized == 1
    assert repo.count_unresolved_work(run_id="run-1") == 0
    assert repo.count_active_work(run_id="run-1") == 0


def test_scheduler_mark_blocked_rejects_missing_release_keys() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(engine, token_specs=(("token-1", "row-1", 0),), node_ids=("normalize",))
    item = repo.enqueue_ready(
        member_token=_scheduler_leader(engine).membership,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert claimed is not None

    with pytest.raises(AuditIntegrityError, match=rf"work_item_id='{item.work_item_id}'.*queue_key.*barrier_key"):
        repo.mark_blocked(
            member_token=_scheduler_member(engine, "worker-a"),
            work_item_id=item.work_item_id,
            row_payload_json=item.row_payload_json,
            queue_key=None,
            barrier_key=None,
            expected_lease_owner="worker-a",
        )


def _scheduler_work_values(
    *,
    work_item_id: str,
    run_id: str,
    token_id: str,
    row_id: str,
    node_id: str | None,
    now: datetime,
    coalesce_node_id: str | None = None,
) -> dict[str, object]:
    return {
        "work_item_id": work_item_id,
        "run_id": run_id,
        "token_id": token_id,
        "row_id": row_id,
        "node_id": node_id,
        "step_index": 1,
        "ingest_sequence": 0,
        "row_payload_json": "{}",
        "status": "ready",
        "attempt": 1,
        "available_at": now,
        "created_at": now,
        "updated_at": now,
        "lineage_path_json": "[]",
        "coalesce_node_id": coalesce_node_id,
    }


def test_scheduler_schema_rejects_cross_run_token_reference() -> None:
    from sqlalchemy.exc import IntegrityError

    from elspeth.contracts import NodeType
    from elspeth.contracts.schema import SchemaConfig
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    schema_config = SchemaConfig.from_dict({"mode": "observed"})
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-A")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-A"),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=schema_config,
    )
    row_a, token_a = factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, "run-A"),
        source_node_id="source-0",
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"value": 1},
    )

    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-B"),
        plugin_name="normalize",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={},
        node_id="normalize",
        schema_config=schema_config,
    )
    now = datetime.now(UTC)

    with pytest.raises(IntegrityError), db.write_connection() as conn:
        conn.execute(
            token_work_items_table.insert().values(
                **_scheduler_work_values(
                    work_item_id="cross-run-token",
                    run_id="run-B",
                    token_id=token_a.token_id,
                    row_id=row_a.row_id,
                    node_id="normalize",
                    now=now,
                )
            )
        )


def test_scheduler_schema_rejects_cross_run_node_reference() -> None:
    from sqlalchemy.exc import IntegrityError

    from elspeth.contracts import NodeType
    from elspeth.contracts.schema import SchemaConfig
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    schema_config = SchemaConfig.from_dict({"mode": "observed"})
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-A")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-A"),
        plugin_name="normalize",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={},
        node_id="normalize",
        schema_config=schema_config,
    )
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-B"),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=schema_config,
    )
    row_b, token_b = factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, "run-B"),
        source_node_id="source-0",
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"value": 1},
    )
    now = datetime.now(UTC)

    with pytest.raises(IntegrityError), db.write_connection() as conn:
        conn.execute(
            token_work_items_table.insert().values(
                **_scheduler_work_values(
                    work_item_id="cross-run-node",
                    run_id="run-B",
                    token_id=token_b.token_id,
                    row_id=row_b.row_id,
                    node_id="normalize",
                    now=now,
                )
            )
        )


def test_scheduler_schema_allows_null_node_for_terminal_cursor() -> None:
    from elspeth.contracts import NodeType
    from elspeth.contracts.schema import SchemaConfig
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    schema_config = SchemaConfig.from_dict({"mode": "observed"})
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-1"),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=schema_config,
    )
    row, token = factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, "run-1"),
        source_node_id="source-0",
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"value": 1},
    )
    now = datetime.now(UTC)

    with db.write_connection() as conn:
        conn.execute(
            token_work_items_table.insert().values(
                **_scheduler_work_values(
                    work_item_id="terminal-cursor",
                    run_id="run-1",
                    token_id=token.token_id,
                    row_id=row.row_id,
                    node_id=None,
                    now=now,
                )
            )
        )


def test_scheduler_schema_rejects_duplicate_null_node_terminal_identity() -> None:
    from elspeth.contracts import NodeType
    from elspeth.contracts.schema import SchemaConfig
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    schema_config = SchemaConfig.from_dict({"mode": "observed"})
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-1"),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=schema_config,
    )
    row, token = factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, "run-1"),
        source_node_id="source-0",
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"value": 1},
    )
    now = datetime.now(UTC)

    with db.write_connection() as conn:
        conn.execute(
            token_work_items_table.insert().values(
                **_scheduler_work_values(
                    work_item_id="terminal-cursor-a",
                    run_id="run-1",
                    token_id=token.token_id,
                    row_id=row.row_id,
                    node_id=None,
                    now=now,
                )
            )
        )
        with pytest.raises(IntegrityError):
            conn.execute(
                token_work_items_table.insert().values(
                    **_scheduler_work_values(
                        work_item_id="terminal-cursor-b",
                        run_id="run-1",
                        token_id=token.token_id,
                        row_id=row.row_id,
                        node_id=None,
                        now=now,
                    )
                )
            )


def test_scheduler_barrier_terminal_raises_when_live_tokens_missing_from_durable_blocked_rows() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(
        engine,
        token_specs=(("token-a", "row-0", 0), ("token-b", "row-1", 1)),
        node_ids=("coalesce_merge",),
    )

    for index, token_id in enumerate(("token-a", "token-b")):
        item = repo.enqueue_ready(
            member_token=_scheduler_leader(engine).membership,
            token_id=token_id,
            row_id=f"row-{index}",
            node_id="coalesce_merge",
            step_index=3,
            ingest_sequence=index,
            row_payload_json=payload,
        )
        claimed = repo.claim_ready(
            member_token=_scheduler_member(engine, f"worker-{index}"), lease_owner=f"worker-{index}", lease_seconds=30
        )
        assert claimed is not None
        assert claimed.work_item_id == item.work_item_id
        repo.mark_blocked(
            member_token=_scheduler_member(engine, f"worker-{index}"),
            work_item_id=item.work_item_id,
            row_payload_json=item.row_payload_json,
            queue_key=None,
            barrier_key="merge",
            expected_lease_owner=f"worker-{index}",
        )

    with pytest.raises(AuditIntegrityError, match=r"live consumed 3 token.*durable BLOCKED rows.*2 matching.*missing token_ids.*token-c"):
        repo.mark_blocked_barrier_terminal(
            barrier_key="merge",
            token_ids=("token-a", "token-b", "token-c"),
            coordination_token=_scheduler_leader(engine),
        )

    with engine.connect() as conn:
        statuses = conn.execute(
            select(token_work_items_table.c.token_id, token_work_items_table.c.status)
            .where(token_work_items_table.c.run_id == "run-1")
            .order_by(token_work_items_table.c.token_id)
        ).all()
    assert statuses == [
        ("token-a", TokenWorkStatus.BLOCKED.value),
        ("token-b", TokenWorkStatus.BLOCKED.value),
    ]


def test_scheduler_barrier_terminal_raises_when_durable_blocked_token_set_is_disjoint() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(
        engine,
        token_specs=(("durable-a", "row-0", 0), ("durable-b", "row-1", 1), ("durable-c", "row-2", 2)),
        node_ids=("coalesce_merge",),
    )

    for index, token_id in enumerate(("durable-a", "durable-b", "durable-c")):
        item = repo.enqueue_ready(
            member_token=_scheduler_leader(engine).membership,
            token_id=token_id,
            row_id=f"row-{index}",
            node_id="coalesce_merge",
            step_index=3,
            ingest_sequence=index,
            row_payload_json=payload,
        )
        claimed = repo.claim_ready(
            member_token=_scheduler_member(engine, f"worker-{index}"), lease_owner=f"worker-{index}", lease_seconds=30
        )
        assert claimed is not None
        assert claimed.work_item_id == item.work_item_id
        repo.mark_blocked(
            member_token=_scheduler_member(engine, f"worker-{index}"),
            work_item_id=item.work_item_id,
            row_payload_json=item.row_payload_json,
            queue_key=None,
            barrier_key="merge",
            expected_lease_owner=f"worker-{index}",
        )

    with pytest.raises(AuditIntegrityError, match=r"live consumed 3 token.*0 matching.*missing token_ids.*live-a"):
        repo.mark_blocked_barrier_terminal(
            barrier_key="merge",
            token_ids=("live-a", "live-b", "live-c"),
            coordination_token=_scheduler_leader(engine),
        )

    with engine.connect() as conn:
        statuses = conn.execute(
            select(token_work_items_table.c.token_id, token_work_items_table.c.status)
            .where(token_work_items_table.c.run_id == "run-1")
            .order_by(token_work_items_table.c.token_id)
        ).all()
    assert statuses == [
        ("durable-a", TokenWorkStatus.BLOCKED.value),
        ("durable-b", TokenWorkStatus.BLOCKED.value),
        ("durable-c", TokenWorkStatus.BLOCKED.value),
    ]


def test_scheduler_barrier_terminal_rejects_empty_live_token_set() -> None:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    payload = repo.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))
    _insert_scheduler_owner_records(
        engine,
        token_specs=(("token-a", "row-0", 0), ("token-b", "row-1", 1)),
        node_ids=("coalesce_merge",),
    )

    for index, token_id in enumerate(("token-a", "token-b")):
        item = repo.enqueue_ready(
            member_token=_scheduler_leader(engine).membership,
            token_id=token_id,
            row_id=f"row-{index}",
            node_id="coalesce_merge",
            step_index=3,
            ingest_sequence=index,
            row_payload_json=payload,
        )
        claimed = repo.claim_ready(
            member_token=_scheduler_member(engine, f"worker-{index}"), lease_owner=f"worker-{index}", lease_seconds=30
        )
        assert claimed is not None
        assert claimed.work_item_id == item.work_item_id
        repo.mark_blocked(
            member_token=_scheduler_member(engine, f"worker-{index}"),
            work_item_id=item.work_item_id,
            row_payload_json=item.row_payload_json,
            queue_key=None,
            barrier_key="merge",
            expected_lease_owner=f"worker-{index}",
        )

    with pytest.raises(AuditIntegrityError, match="requires at least one live token_id"):
        repo.mark_blocked_barrier_terminal(
            barrier_key="merge",
            token_ids=(),
            coordination_token=_scheduler_leader(engine),
        )

    with engine.connect() as conn:
        statuses = conn.execute(
            select(token_work_items_table.c.token_id, token_work_items_table.c.status)
            .where(token_work_items_table.c.run_id == "run-1")
            .order_by(token_work_items_table.c.token_id)
        ).all()
    assert statuses == [
        ("token-a", TokenWorkStatus.BLOCKED.value),
        ("token-b", TokenWorkStatus.BLOCKED.value),
    ]


# =============================================================================
# Lease heartbeat primitive (ADR-026 RC6 multi-worker, archived issue elspeth-ddde8144b6)
# =============================================================================
# A worker mid-processing extends its own ``lease_expires_at`` periodically so
# a peer's ``recover_expired_leases`` sweep does NOT reap an alive-but-slow
# worker. The CAS contract on the heartbeat write raises
# ``SchedulerLeaseLostError`` when the row has been reaped or reassigned, so
# the caller can abandon its in-flight work without a follow-up ``mark_*``
# that would cascade into Tier-1 ``AuditIntegrityError``.


def test_scheduler_heartbeat_lease_extends_expires_at_for_held_lease() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)

    before_claim = landscape_database_now(engine)
    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    after_claim = landscape_database_now(engine)
    assert claimed is not None
    assert_stamped_between(claimed.lease_expires_at, start=before_claim, end=after_claim, offset=timedelta(seconds=30))

    before_heartbeat = landscape_database_now(engine)
    new_expires_at = repo.heartbeat_lease(
        member_token=_scheduler_member(engine, "worker-a"),
        work_item_id=item.work_item_id,
        lease_owner="worker-a",
        lease_seconds=30,
    )
    after_heartbeat = landscape_database_now(engine)
    assert_stamped_between(new_expires_at, start=before_heartbeat, end=after_heartbeat, offset=timedelta(seconds=30))

    with engine.connect() as conn:
        row = conn.execute(
            select(
                token_work_items_table.c.status,
                token_work_items_table.c.lease_owner,
                token_work_items_table.c.lease_expires_at,
            ).where(token_work_items_table.c.work_item_id == item.work_item_id)
        ).one()
    assert row.status == TokenWorkStatus.LEASED.value
    assert row.lease_owner == "worker-a"
    # SQLite returns naive datetimes; compare with tz stripped to avoid coupling
    # this test to driver-level tzinfo behavior — the unit under test is the
    # extension write, not datetime canonicalization.
    persisted = row.lease_expires_at if row.lease_expires_at.tzinfo is not None else row.lease_expires_at.replace(tzinfo=UTC)
    assert persisted == new_expires_at


def test_scheduler_heartbeat_lease_prevents_peer_reaper_from_reaping_alive_slow_worker() -> None:
    """Composes with ``recover_expired_leases``: an alive-but-slow worker that
    heartbeats keeps its lease fresh, so a peer reaper observing the run sees
    the row as ``LEASED`` with ``lease_expires_at > now`` and does NOT reap
    it. Pins the single-timestamp design's correctness against the ticket's
    scenario.
    """
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)

    caller_owner = "row-processor:run-1:alive-slow"

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, caller_owner), lease_owner=caller_owner, lease_seconds=30)
    assert claimed is not None

    # Simulate alive-but-slow: the 30 s lease has already lapsed on the
    # database clock when the worker heartbeats; the heartbeat moves the
    # deadline 30 s past database time, so the peer's sweep finds nothing.
    expire_lease(engine, item.work_item_id)
    # A stale registry heartbeat prevents the separate worker-liveness guard
    # from masking the item heartbeat's protection in this test.
    expire_worker(engine, caller_owner, seconds_ago=3600)
    repo.heartbeat_lease(
        member_token=_scheduler_member(engine, caller_owner),
        work_item_id=item.work_item_id,
        lease_owner=caller_owner,
        lease_seconds=30,
    )
    recovered = repo.recover_expired_leases(
        coordination_token=_scheduler_leader(engine),
    )
    assert recovered == 0, "Heartbeat-fresh lease must NOT be reaped by peer"

    with engine.connect() as conn:
        row = conn.execute(
            select(
                token_work_items_table.c.work_item_id,
                token_work_items_table.c.status,
                token_work_items_table.c.lease_owner,
                token_work_items_table.c.attempt,
            ).where(token_work_items_table.c.work_item_id == item.work_item_id)
        ).one()
    assert row.work_item_id == item.work_item_id
    assert row.status == TokenWorkStatus.LEASED.value
    assert row.lease_owner == caller_owner
    assert row.attempt == claimed.attempt, "Attempt must NOT bump for heartbeat-fresh lease"


def test_scheduler_heartbeat_lease_does_not_block_reaping_dead_worker() -> None:
    """Negative companion: a worker that did NOT heartbeat is reaped normally.

    Pins the correctness of the dead-worker path — the heartbeat primitive
    extends the alive case but must not interfere with the dead case.
    """
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, TokenWorkStatus

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    _enqueue_scheduler_test_item(repo, engine=engine)

    dead_owner = "row-processor:run-1:dead-worker"

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, dead_owner), lease_owner=dead_owner, lease_seconds=30)
    assert claimed is not None

    # No heartbeat call — the dead worker never wakes up to extend its lease.
    expire_lease(engine, claimed.work_item_id)
    expire_worker(engine, dead_owner, seconds_ago=3600)
    recovered = repo.recover_expired_leases(
        coordination_token=_scheduler_leader(engine),
    )
    assert recovered == 1

    with engine.connect() as conn:
        rows = conn.execute(
            select(
                token_work_items_table.c.status,
                token_work_items_table.c.lease_owner,
                token_work_items_table.c.attempt,
            )
        ).all()
    # The original work_item_id was rewritten under a bumped attempt + READY.
    assert len(rows) == 1
    surviving = rows[0]
    assert surviving.status == TokenWorkStatus.READY.value
    assert surviving.lease_owner is None
    assert surviving.attempt == claimed.attempt + 1


def test_scheduler_heartbeat_lease_raises_lease_lost_when_lease_was_reaped() -> None:
    """CAS protection: a worker discovering its lease has been reaped must
    raise ``SchedulerLeaseLostError`` instead of silently succeeding. The
    drain loop catches this specifically to abandon the in-flight work
    without a follow-up ``mark_*`` write that would CAS-fail and cascade
    into Tier-1 ``AuditIntegrityError``.
    """
    from elspeth.contracts.errors import SchedulerLeaseLostError
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)

    dead_owner = "row-processor:run-1:dead-worker"

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, dead_owner), lease_owner=dead_owner, lease_seconds=30)
    assert claimed is not None

    # Peer reaps the expired lease while the (no-longer-dead, just slow)
    # worker is still in-flight. The reaper rewrites work_item_id under a
    # bumped attempt.
    expire_lease(engine, item.work_item_id)
    expire_worker(engine, dead_owner, seconds_ago=3600)
    repo.recover_expired_leases(
        coordination_token=_scheduler_leader(engine),
    )

    # Slow worker wakes up and tries to heartbeat its old work_item_id /
    # lease_owner — CAS rowcount=0 → SchedulerLeaseLostError.
    with pytest.raises(SchedulerLeaseLostError) as exc_info:
        repo.heartbeat_lease(
            member_token=_scheduler_member(engine, dead_owner),
            work_item_id=item.work_item_id,
            lease_owner=dead_owner,
            lease_seconds=30,
        )
    assert exc_info.value.work_item_id == item.work_item_id
    assert exc_info.value.lease_owner == dead_owner
    assert exc_info.value.run_id == "run-1"


def test_scheduler_heartbeat_lease_raises_lease_lost_for_non_owner_caller() -> None:
    """CAS protection (positive case still LEASED, but wrong owner): another
    worker that does not own the lease cannot heartbeat it. Pins the
    ``lease_owner`` clause of the CAS.
    """
    from elspeth.contracts.errors import SchedulerLeaseLostError
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, "worker-a"), lease_owner="worker-a", lease_seconds=30)
    assert claimed is not None

    # Worker-B tries to heartbeat a lease owned by worker-a.
    with pytest.raises(SchedulerLeaseLostError):
        repo.heartbeat_lease(
            member_token=_scheduler_member(engine, "worker-b"),
            work_item_id=item.work_item_id,
            lease_owner="worker-b",
            lease_seconds=30,
        )


def test_scheduler_heartbeat_lease_composes_with_peer_active_leases() -> None:
    """``peer_active_leases`` reads ``lease_expires_at > now``. A heartbeat
    extends that timestamp, so a peer drain that runs while the original
    holder has heartbeated sees the lease as active and refuses to start
    (preserving single-active-resume from commit 63d573c7c). Without
    heartbeat, a slow worker would silently disappear from peer_active_leases
    after lease_expires_at and a peer drain would proceed against a still-
    in-flight original holder.
    """
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_tier1_engine()
    metadata.create_all(engine)
    repo = TokenSchedulerRepository(engine)
    landscape_database_now(engine)
    item = _enqueue_scheduler_test_item(repo, engine=engine)

    original_owner = "row-processor:run-1:original"
    peer_owner = "row-processor:run-1:peer"

    claimed = repo.claim_ready(member_token=_scheduler_member(engine, original_owner), lease_owner=original_owner, lease_seconds=30)
    assert claimed is not None

    # With the 30 s lease live on the database clock, peer_active_leases
    # (called from the peer) reports the original holder.
    peers_seen_by_peer = repo.peer_active_leases(
        run_id="run-1",
        caller_owner=peer_owner,
    )
    assert peers_seen_by_peer == (original_owner,)

    # Once the lease has lapsed on the database clock the holder vanishes
    # from the peer set — the same expiry the reaper sweeps on.
    expire_lease(engine, item.work_item_id)
    assert repo.peer_active_leases(run_id="run-1", caller_owner=peer_owner) == ()

    # The original heartbeats — the lease is refreshed past database time.
    repo.heartbeat_lease(
        member_token=_scheduler_member(engine, original_owner),
        work_item_id=item.work_item_id,
        lease_owner=original_owner,
        lease_seconds=30,
    )

    # After the heartbeat, peer_active_leases reports the original as active
    # again because the heartbeat refreshed lease_expires_at. Peer drain must
    # continue to refuse.
    peers_after_heartbeat = repo.peer_active_leases(
        run_id="run-1",
        caller_owner=peer_owner,
    )
    assert peers_after_heartbeat == (original_owner,), (
        "Heartbeat must keep the peer-active-leases check consistent with the "
        "reaper's view of liveness; otherwise single-active-resume invariant breaks."
    )
