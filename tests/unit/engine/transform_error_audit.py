"""Exercise both executor and error-routing scrubs through a real Landscape writer."""

import json
from typing import Any, cast

from elspeth.contracts import NodeType, TransformResult
from elspeth.contracts.types import NodeID
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token, register_test_node
from tests.unit.engine.test_processor import _make_factory, _make_mock_transform, _make_processor, _make_source_row


def persist_transform_error(result: TransformResult, *, plugin_name: str) -> dict[str, Any]:
    """Write the supplied transform outcome and read its durable error details."""
    run_id = "transform-error-audit"
    _, factory = _make_factory(run_id=run_id)
    register_test_node(factory.data_flow, run_id, "t1", node_type=NodeType.TRANSFORM, plugin_name=plugin_name)
    transform = _make_mock_transform(node_id="t1", name=plugin_name, result=result)
    transform._on_start_called = True
    processor = _make_processor(
        factory,
        run_id=run_id,
        node_step_map={NodeID("source-0"): 0, NodeID("t1"): 1},
        node_to_next={NodeID("source-0"): NodeID("t1"), NodeID("t1"): None},
        node_to_plugin={NodeID("t1"): transform},
    )
    ctx = make_context(
        run_id=run_id, landscape=factory.plugin_audit_writer(), coordination_token=leader_coordination_token(factory, run_id)
    )
    processor.process_row(
        row_index=0, source_row=_make_source_row(), transforms=[transform], ctx=ctx, source_row_index=0, ingest_sequence=0
    )
    (error,) = factory.data_flow.get_transform_errors_for_run(run_id)
    return cast(dict[str, Any], json.loads(error.error_details_json))
