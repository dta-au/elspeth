"""Exact changed-field paths emitted for owned Composer states."""

from dataclasses import replace

import pytest

from elspeth.contracts.composer_state import CompositionStatePayload
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.turn_effects import _changed_fields


def _state(
    *,
    version: int = 1,
    metadata: PipelineMetadata | None = None,
    sources: dict[str, SourceSpec] | None = None,
    nodes: tuple[NodeSpec, ...] = (),
    edges: tuple[EdgeSpec, ...] = (),
    outputs: tuple[OutputSpec, ...] = (),
) -> CompositionState:
    return CompositionState(
        version=version,
        metadata=metadata or PipelineMetadata(),
        sources=sources or {},
        nodes=nodes,
        edges=edges,
        outputs=outputs,
    )


SOURCE = SourceSpec(plugin="csv", on_success="first", options={"path": "one.csv"}, on_validation_failure="discard")
NODE_A = NodeSpec(
    id="zeta",
    node_type="transform",
    plugin="value_transform",
    input="source",
    on_success="next",
    on_error=None,
    options={"nested": {"alpha": [1, None]}},
    condition=None,
    routes=None,
    fork_to=None,
    branches=None,
    policy=None,
    merge=None,
)
NODE_B = replace(NODE_A, id="alpha")
EDGE = EdgeSpec(id="zeta", from_node="source", to_node="zeta", edge_type="on_success", label=None)
OUTPUT_A = OutputSpec(name="zeta", plugin="csv", options={"path": "out.csv"}, on_write_failure="discard")
OUTPUT_B = replace(OUTPUT_A, name="alpha")
EMPTY = _state()


def test_changed_fields_section_list_matches_state_payload() -> None:
    expected = {"version", "metadata", "sources", "nodes", "edges", "outputs"}
    actual = CompositionStatePayload.__required_keys__ | CompositionStatePayload.__optional_keys__
    assert actual == expected, "Update _changed_fields when CompositionStatePayload gains a section"


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        pytest.param(EMPTY, EMPTY, (), id="identical"),
        pytest.param(EMPTY, _state(version=2), (), id="version-only"),
        pytest.param(EMPTY, _state(metadata=PipelineMetadata(name="Renamed")), ("metadata.name",), id="metadata-name"),
        pytest.param(EMPTY, _state(metadata=PipelineMetadata(description="Details")), ("metadata.description",), id="metadata-description"),
        pytest.param(EMPTY, _state(sources={"zeta": SOURCE}), ("sources.zeta",), id="source-add"),
        pytest.param(_state(sources={"zeta": SOURCE}), EMPTY, ("sources.zeta",), id="source-remove"),
        pytest.param(
            _state(sources={"zeta": SOURCE}),
            _state(sources={"zeta": replace(SOURCE, options={"path": "two.csv"})}),
            ("sources.zeta.options.path",),
            id="source-option",
        ),
        pytest.param(EMPTY, _state(nodes=(NODE_A,)), ("nodes.zeta", "nodes_order"), id="node-add"),
        pytest.param(_state(nodes=(NODE_A,)), EMPTY, ("nodes.zeta", "nodes_order"), id="node-remove"),
        pytest.param(_state(nodes=(NODE_A, NODE_B)), _state(nodes=(NODE_B, NODE_A)), ("nodes_order",), id="node-reorder"),
        pytest.param(
            _state(nodes=(NODE_A,)),
            _state(nodes=(replace(NODE_A, options={"nested": {"alpha": [2, None]}}),)),
            ("nodes.zeta.options.nested.alpha",),
            id="node-nested-option",
        ),
        pytest.param(
            _state(nodes=(NODE_A,)),
            _state(nodes=(replace(NODE_A, description="Prose"),)),
            ("nodes.zeta.description",),
            id="node-description-add",
        ),
        pytest.param(
            _state(nodes=(replace(NODE_A, description="Prose"),)),
            _state(nodes=(NODE_A,)),
            ("nodes.zeta.description",),
            id="node-description-remove",
        ),
        pytest.param(
            _state(nodes=(NODE_A,)), _state(nodes=(replace(NODE_A, routes={"yes": "next"}),)), ("nodes.zeta.routes",), id="node-routes-add"
        ),
        pytest.param(EMPTY, _state(edges=(EDGE,)), ("edges.zeta", "edges_order"), id="edge-add"),
        pytest.param(_state(edges=(EDGE,)), EMPTY, ("edges.zeta", "edges_order"), id="edge-remove"),
        pytest.param(_state(edges=(EDGE,)), _state(edges=(replace(EDGE, label="yes"),)), ("edges.zeta.label",), id="edge-label"),
        pytest.param(EMPTY, _state(outputs=(OUTPUT_A,)), ("outputs.zeta", "outputs_order"), id="output-add"),
        pytest.param(_state(outputs=(OUTPUT_A,)), EMPTY, ("outputs.zeta", "outputs_order"), id="output-remove"),
        pytest.param(_state(outputs=(OUTPUT_A, OUTPUT_B)), _state(outputs=(OUTPUT_B, OUTPUT_A)), ("outputs_order",), id="output-reorder"),
        pytest.param(
            _state(outputs=(OUTPUT_A,)),
            _state(outputs=(replace(OUTPUT_A, options={"path": "next.csv"}),)),
            ("outputs.zeta.options.path",),
            id="output-option",
        ),
        pytest.param(
            _state(sources={"zeta": SOURCE, "alpha": SOURCE}),
            _state(sources={"zeta": replace(SOURCE, plugin="json"), "alpha": replace(SOURCE, plugin="json")}),
            ("sources.alpha.plugin", "sources.zeta.plugin"),
            id="sorted-source-keys",
        ),
        pytest.param(
            _state(nodes=(NODE_A,), edges=(EDGE,), outputs=(OUTPUT_A,), sources={"zeta": SOURCE}),
            _state(
                metadata=PipelineMetadata(name="Renamed"),
                nodes=(replace(NODE_A, description="Prose"), NODE_B),
                edges=(replace(EDGE, label="yes"),),
                outputs=(replace(OUTPUT_A, options={"path": "next.csv"}),),
                sources={"zeta": replace(SOURCE, plugin="json")},
            ),
            (
                "edges.zeta.label",
                "metadata.name",
                "nodes.alpha",
                "nodes.zeta.description",
                "nodes_order",
                "outputs.zeta.options.path",
                "sources.zeta.plugin",
            ),
            id="cross-section-order",
        ),
    ],
)
def test_changed_fields_paths_and_order(before: CompositionState, after: CompositionState, expected: tuple[str, ...]) -> None:
    assert _changed_fields(before, after) == expected
