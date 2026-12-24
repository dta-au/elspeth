"""Tests for lineage tree widget."""

import ast
import inspect
import textwrap
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast, get_type_hints

import pytest

from elspeth.contracts import Determinism, NodeType, RoutingMode
from elspeth.contracts.audit import Edge, Node
from elspeth.tui.types import LineageData, NodeInfo, SourceInfo, TokenDisplayInfo


def _node(node_id: str, plugin_name: str, node_type: NodeType, *, sequence: int) -> Node:
    return Node(
        node_id=node_id,
        run_id="run-1",
        plugin_name=plugin_name,
        node_type=node_type,
        plugin_version="1.0",
        determinism=Determinism.DETERMINISTIC,
        config_hash="cfg",
        config_json="{}",
        registered_at=datetime(2026, 1, 1, tzinfo=UTC),
        sequence_in_pipeline=sequence,
    )


def _edge(edge_id: str, from_node_id: str, to_node_id: str, label: str) -> Edge:
    return Edge(
        edge_id=edge_id,
        run_id="run-1",
        from_node_id=from_node_id,
        to_node_id=to_node_id,
        label=label,
        default_mode=RoutingMode.MOVE,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@dataclass(frozen=True, slots=True)
class _TokenLike:
    token_id: str
    row_id: str


@dataclass(frozen=True, slots=True)
class _NodeStateLike:
    node_id: str
    step_index: int
    claim_first_attempt: int = 0


@dataclass(frozen=True, slots=True)
class _LineageResultLikeStub:
    token: _TokenLike
    node_states: tuple[_NodeStateLike, ...]
    parent_tokens: tuple[_TokenLike, ...] = ()
    outcome: None = None


class TestLineageTreeWidget:
    """Tests for LineageTree widget."""

    def test_widget_accepts_lineage_data(self) -> None:
        """Widget can be initialized with lineage data."""
        from elspeth.tui.widgets.lineage_tree import LineageTree

        # Sample lineage structure
        lineage_data: LineageData = {
            "run_id": "run-001",
            "source": SourceInfo(name="csv_source", node_id="node-001"),
            "transforms": [
                NodeInfo(name="passthrough", node_id="node-002", node_type="transform"),
                NodeInfo(name="filter", node_id="node-003", node_type="transform"),
            ],
            "sinks": [
                NodeInfo(name="output", node_id="node-004", node_type="sink"),
            ],
            "tokens": [
                TokenDisplayInfo(
                    token_id="token-001",
                    row_id="row-001",
                    path=["node-001", "node-002", "node-003", "node-004"],
                ),
            ],
        }

        tree = LineageTree(lineage_data)
        assert tree is not None

    def test_widget_builds_tree_structure(self) -> None:
        """Widget builds correct tree structure from lineage."""
        from elspeth.tui.widgets.lineage_tree import LineageTree

        lineage_data: LineageData = {
            "run_id": "run-001",
            "source": SourceInfo(name="csv_source", node_id="node-001"),
            "transforms": [NodeInfo(name="filter", node_id="node-002", node_type="transform")],
            "sinks": [NodeInfo(name="output", node_id="node-003", node_type="sink")],
            "tokens": [
                TokenDisplayInfo(
                    token_id="token-001",
                    row_id="row-001",
                    path=["node-001", "node-002", "node-003"],
                ),
            ],
        }

        tree = LineageTree(lineage_data)
        nodes = tree.get_tree_nodes()

        # Should have root, source, transforms, sinks sections
        node_labels = [n["label"] for n in nodes]
        assert any("csv_source" in label for label in node_labels)
        assert any("filter" in label for label in node_labels)
        assert any("output" in label for label in node_labels)

    def test_widget_with_empty_transforms(self) -> None:
        """Widget handles pipeline with no transforms."""
        from elspeth.tui.widgets.lineage_tree import LineageTree

        lineage_data: LineageData = {
            "run_id": "run-001",
            "source": SourceInfo(name="csv_source", node_id="node-001"),
            "transforms": [],
            "sinks": [NodeInfo(name="output", node_id="node-002", node_type="sink")],
            "tokens": [],
        }

        tree = LineageTree(lineage_data)
        assert tree is not None

    def test_widget_with_forked_tokens(self) -> None:
        """Widget handles tokens that forked to multiple paths."""
        from elspeth.tui.widgets.lineage_tree import LineageTree

        lineage_data: LineageData = {
            "run_id": "run-001",
            "source": SourceInfo(name="csv_source", node_id="node-001"),
            "transforms": [NodeInfo(name="threshold_gate", node_id="node-002", node_type="gate")],
            "sinks": [
                NodeInfo(name="high", node_id="node-003", node_type="sink"),
                NodeInfo(name="low", node_id="node-004", node_type="sink"),
            ],
            "tokens": [
                TokenDisplayInfo(
                    token_id="token-001",
                    row_id="row-001",
                    path=["node-001", "node-002", "node-003"],
                ),
                TokenDisplayInfo(
                    token_id="token-002",
                    row_id="row-002",
                    path=["node-001", "node-002", "node-004"],
                ),
            ],
        }

        tree = LineageTree(lineage_data)
        nodes = tree.get_tree_nodes()

        # Should show both sink paths
        node_labels = [n["label"] for n in nodes]
        assert any("high" in label for label in node_labels)
        assert any("low" in label for label in node_labels)

    def test_get_node_by_id(self) -> None:
        """Can find nodes by their ID."""
        from elspeth.tui.widgets.lineage_tree import LineageTree

        lineage_data: LineageData = {
            "run_id": "run-001",
            "source": SourceInfo(name="csv_source", node_id="node-001"),
            "transforms": [NodeInfo(name="filter", node_id="node-002", node_type="transform")],
            "sinks": [NodeInfo(name="output", node_id="node-003", node_type="sink")],
            "tokens": [],
        }

        tree = LineageTree(lineage_data)

        node = tree.get_node_by_id("node-002")
        assert node is not None
        assert "filter" in node.label

        # Non-existent node
        missing = tree.get_node_by_id("nonexistent")
        assert missing is None

    def test_gate_aggregation_coalesce_labels(self) -> None:
        """Gate, aggregation, coalesce, and row-union nodes display with correct type labels."""
        from elspeth.tui.widgets.lineage_tree import LineageTree

        lineage_data: LineageData = {
            "run_id": "run-001",
            "source": SourceInfo(name="csv_source", node_id="node-001"),
            "transforms": [
                NodeInfo(name="field_mapper", node_id="node-002", node_type="transform"),
                NodeInfo(name="threshold_check", node_id="node-003", node_type="gate"),
                NodeInfo(name="batch_agg", node_id="node-004", node_type="aggregation"),
                NodeInfo(name="merge_results", node_id="node-005", node_type="coalesce"),
                NodeInfo(name="union_rows", node_id="node-007", node_type="row_union"),
            ],
            "sinks": [NodeInfo(name="output", node_id="node-006", node_type="sink")],
            "tokens": [],
        }

        tree = LineageTree(lineage_data)
        nodes = tree.get_tree_nodes()
        labels = [n["label"] for n in nodes]

        # Each node type should use its specific label prefix
        assert "Transform: field_mapper" in labels
        assert "Gate: threshold_check" in labels
        assert "Aggregation: batch_agg" in labels
        assert "Coalesce: merge_results" in labels
        assert "Row union: union_rows" in labels
        assert "Sink: output" in labels

        # Verify node_type is propagated to tree nodes
        node_types = {n["label"]: n["node_type"] for n in nodes}
        assert node_types["Gate: threshold_check"] == "gate"
        assert node_types["Aggregation: batch_agg"] == "aggregation"
        assert node_types["Coalesce: merge_results"] == "coalesce"
        assert node_types["Row union: union_rows"] == "row_union"

    def test_graph_view_renders_multiple_sources_without_dropping_second_source(self) -> None:
        """Graph-backed view preserves multi-source topology and branch labels."""
        from elspeth.tui.lineage_view import build_lineage_view_model
        from elspeth.tui.widgets.lineage_tree import LineageTree

        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src-a", "csv", NodeType.SOURCE, sequence=0),
                _node("src-b", "json", NodeType.SOURCE, sequence=1),
                _node("merge", "coalesce", NodeType.COALESCE, sequence=2),
                _node("sink", "json_sink", NodeType.SINK, sequence=3),
            ],
            edges=[
                _edge("edge-a", "src-a", "merge", "a"),
                _edge("edge-b", "src-b", "merge", "b"),
                _edge("edge-sink", "merge", "sink", "default"),
            ],
        )

        labels = [node["label"] for node in LineageTree(view).get_tree_nodes()]

        assert "Source: csv" in labels
        assert "Source: json" in labels
        assert "Coalesce: coalesce" in labels
        assert "Branch: a" in labels
        assert "Branch: b" in labels

    def test_graph_view_renders_row_union_node_label(self) -> None:
        """Graph-backed view labels row_union nodes instead of crashing."""
        from elspeth.tui.lineage_view import build_lineage_view_model
        from elspeth.tui.widgets.lineage_tree import LineageTree

        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src", "csv", NodeType.SOURCE, sequence=0),
                _node("union", "row_union", NodeType.ROW_UNION, sequence=1),
                _node("sink", "json_sink", NodeType.SINK, sequence=2),
            ],
            edges=[
                _edge("edge-src", "src", "union", "default"),
                _edge("edge-sink", "union", "sink", "default"),
            ],
        )

        labels = [node["label"] for node in LineageTree(view).get_tree_nodes()]

        assert "Row union: row_union" in labels

    def test_graph_view_orders_unsorted_edges_deterministically(self) -> None:
        """Graph renderer sorts outgoing edges by label then destination."""
        from elspeth.tui.lineage_view import build_lineage_view_model

        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src", "csv", NodeType.SOURCE, sequence=0),
                _node("branch-b", "b_mapper", NodeType.TRANSFORM, sequence=2),
                _node("branch-a", "a_mapper", NodeType.TRANSFORM, sequence=1),
            ],
            edges=[
                _edge("edge-b", "src", "branch-b", "b"),
                _edge("edge-a", "src", "branch-a", "a"),
            ],
        )

        labels = [item.label for item in view.items]

        assert labels.index("Branch: a") < labels.index("Branch: b")
        assert labels.index("Transform: a_mapper") < labels.index("Transform: b_mapper")

    def test_graph_view_diamond_join_terminates_with_repeated_marker(self) -> None:
        """Diamond DAG joins render once and then show a repeated-node marker."""
        from elspeth.tui.lineage_view import build_lineage_view_model

        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src", "csv", NodeType.SOURCE, sequence=0),
                _node("left", "left_map", NodeType.TRANSFORM, sequence=1),
                _node("right", "right_map", NodeType.TRANSFORM, sequence=2),
                _node("merge", "merge", NodeType.COALESCE, sequence=3),
                _node("sink", "json_sink", NodeType.SINK, sequence=4),
            ],
            edges=[
                _edge("edge-right", "src", "right", "right"),
                _edge("edge-left", "src", "left", "left"),
                _edge("edge-right-merge", "right", "merge", "continue"),
                _edge("edge-left-merge", "left", "merge", "continue"),
                _edge("edge-sink", "merge", "sink", "default"),
            ],
        )

        labels = [item.label for item in view.items]

        assert labels.count("Coalesce: merge") == 1
        assert labels.count("Sink: json_sink") == 1
        assert "Repeated: Coalesce: merge (already shown)" in labels
        assert len(labels) < 20

    def test_focused_token_uses_exact_diamond_branch_path(self) -> None:
        """Focused token rows attach to the actual traversed branch instance."""
        from elspeth.tui.lineage_view import build_lineage_view_model

        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src", "csv", NodeType.SOURCE, sequence=0),
                _node("left", "left_map", NodeType.TRANSFORM, sequence=1),
                _node("right", "right_map", NodeType.TRANSFORM, sequence=2),
                _node("merge", "merge", NodeType.COALESCE, sequence=3),
                _node("sink", "json_sink", NodeType.SINK, sequence=4),
            ],
            edges=[
                _edge("edge-left", "src", "left", "left"),
                _edge("edge-right", "src", "right", "right"),
                _edge("edge-left-merge", "left", "merge", "continue"),
                _edge("edge-right-merge", "right", "merge", "continue"),
                _edge("edge-sink", "merge", "sink", "default"),
            ],
            tokens=[
                TokenDisplayInfo(
                    token_id="token-right",
                    row_id="row-1",
                    path=["src", "right", "merge", "sink"],
                )
            ],
        )

        labels = [item.label for item in view.items]
        token_index = labels.index("Token: token-right (row: row-1)")

        assert labels.index("Branch: right") < token_index
        assert labels.index("Transform: right_map") < token_index
        assert labels.index("Branch: left") < labels.index("Transform: left_map") < labels.index("Branch: right")

    def test_focused_token_outcome_renders_artifact_selection(self) -> None:
        """Focused token outcome rows carry sink and artifact evidence."""
        from elspeth.tui.lineage_view import build_lineage_view_model

        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src", "csv", NodeType.SOURCE, sequence=0),
                _node("sink", "json_sink", NodeType.SINK, sequence=1),
            ],
            edges=[_edge("edge-sink", "src", "sink", "default")],
            tokens=[
                TokenDisplayInfo(
                    token_id="token-1",
                    row_id="row-1",
                    path=["src", "sink"],
                    outcome={
                        "outcome": "success",
                        "path": "default_flow",
                        "completed": True,
                        "sink": "json_sink",
                        "artifact": {
                            "artifact_id": "artifact-1",
                            "artifact_type": "json",
                            "path_or_uri": "/tmp/out.json",
                            "content_hash": "sha256:abc",
                            "size_bytes": 12,
                            "sink_node_id": "sink",
                            "producer_kind": "node_state",
                            "produced_by_state_id": "state-sink",
                            "sink_effect_id": None,
                            "publication_performed": True,
                            "publication_evidence_kind": "legacy_returned",
                        },
                    },
                )
            ],
        )

        outcome = next(item for item in view.items if item.node_type == "outcome")

        assert outcome.label == "Outcome: success / default_flow -> json_sink"
        assert outcome.selection == {
            "kind": "outcome",
            "run_id": "run-1",
            "token_id": "token-1",
            "row_id": "row-1",
            "outcome": "success",
            "outcome_path": "default_flow",
            "completed": True,
            "sink": "json_sink",
            "artifact_id": "artifact-1",
            "artifact_type": "json",
            "artifact_path_or_uri": "/tmp/out.json",
            "artifact_hash": "sha256:abc",
            "artifact_size_bytes": 12,
            "artifact_producer_kind": "node_state",
            "artifact_publication_performed": True,
            "artifact_publication_evidence_kind": "legacy_returned",
            "state_id": "state-sink",
        }

    def test_focused_token_matches_across_structural_queue_node(self) -> None:
        """Focused token evidence attaches when structural nodes are absent from state paths."""
        from elspeth.tui.lineage_view import build_lineage_view_model

        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src", "csv", NodeType.SOURCE, sequence=0),
                _node("queue", "work_queue", NodeType.QUEUE, sequence=1),
                _node("sink", "json_sink", NodeType.SINK, sequence=2),
            ],
            edges=[
                _edge("edge-queue", "src", "queue", "default"),
                _edge("edge-sink", "queue", "sink", "default"),
            ],
            tokens=[
                TokenDisplayInfo(
                    token_id="token-queued",
                    row_id="row-1",
                    path=["src", "sink"],
                    outcome={
                        "outcome": "success",
                        "path": "default_flow",
                        "completed": True,
                        "sink": "json_sink",
                    },
                )
            ],
        )

        labels = [item.label for item in view.items]

        assert "Queue: work_queue" in labels
        assert "Token: token-queued (row: row-1)" in labels
        assert "Outcome: success / default_flow -> json_sink" in labels
        assert labels.index("Queue: work_queue") < labels.index("Token: token-queued (row: row-1)")

    def test_focused_token_path_with_missing_traversal_node_crashes(self) -> None:
        """Traversal paths are built from node_by_id; a missing node is internal corruption."""
        from elspeth.tui.lineage_view import _token_comparable_path

        node_by_id = {
            "src": _node("src", "csv", NodeType.SOURCE, sequence=0),
            "sink": _node("sink", "json_sink", NodeType.SINK, sequence=1),
        }

        with pytest.raises(KeyError, match="missing"):
            _token_comparable_path(("src", "missing", "sink"), ("src", "sink"), node_by_id)

    def test_focused_token_path_with_unknown_node_crashes(self) -> None:
        """Recorded token paths must only reference recorded graph nodes."""
        from elspeth.tui.lineage_view import build_lineage_view_model

        with pytest.raises(KeyError, match="missing"):
            build_lineage_view_model(
                run_id="run-1",
                nodes=[
                    _node("src", "csv", NodeType.SOURCE, sequence=0),
                    _node("sink", "json_sink", NodeType.SINK, sequence=1),
                ],
                edges=[_edge("edge-sink", "src", "sink", "default")],
                tokens=[
                    TokenDisplayInfo(
                        token_id="token-1",
                        row_id="row-1",
                        path=["src", "missing", "sink"],
                    )
                ],
            )

    def test_outcome_label_uses_display_contract_not_runtime_type_guard(self) -> None:
        """Outcome labels consume TokenOutcomeDisplayInfo without revalidating shape."""
        from elspeth.tui.lineage_view import _outcome_label
        from elspeth.tui.types import TokenOutcomeDisplayInfo

        assert get_type_hints(_outcome_label)["outcome"] is TokenOutcomeDisplayInfo
        tree = ast.parse(textwrap.dedent(inspect.getsource(_outcome_label)))
        guard_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance"
        ]
        assert guard_calls == []

    def test_focused_token_parent_tokens_are_rendered_as_ancestry(self) -> None:
        """Fork/coalesce parent token evidence remains visible in the TUI model."""
        from elspeth.tui.lineage_view import build_lineage_view_model

        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src", "csv", NodeType.SOURCE, sequence=0),
                _node("merge", "join", NodeType.COALESCE, sequence=1),
            ],
            edges=[_edge("edge-merge", "src", "merge", "default")],
            tokens=[
                TokenDisplayInfo(
                    token_id="token-child",
                    row_id="row-child",
                    path=["src", "merge"],
                    parent_tokens=[
                        {"token_id": "token-parent-a", "row_id": "row-a"},
                        {"token_id": "token-parent-b", "row_id": "row-b"},
                    ],
                )
            ],
        )

        labels = [item.label for item in view.items]
        parent_a = next(item for item in view.items if item.label == "Parent token: token-parent-a (row: row-a)")
        parent_b = next(item for item in view.items if item.label == "Parent token: token-parent-b (row: row-b)")

        assert labels.index("Token: token-child (row: row-child)") < labels.index("Parent token: token-parent-a (row: row-a)")
        assert parent_a.depth == parent_b.depth
        assert parent_a.selection == {
            "kind": "token",
            "run_id": "run-1",
            "token_id": "token-parent-a",
            "row_id": "row-a",
        }

    def test_explain_screen_serializes_parent_tokens_for_focused_lineage(self) -> None:
        """The screen does not drop parent-token evidence before building the view."""
        from elspeth.tui.screens.explain_screen import ExplainScreen, _LineageResultLike

        lineage_result = cast(
            _LineageResultLike,
            _LineageResultLikeStub(
                token=_TokenLike(token_id="token-child", row_id="row-child"),
                node_states=(_NodeStateLike("src", 0), _NodeStateLike("merge", 1)),
                parent_tokens=(
                    _TokenLike(token_id="token-parent-a", row_id="row-a"),
                    _TokenLike(token_id="token-parent-b", row_id="row-b"),
                ),
            ),
        )

        token_info = ExplainScreen()._token_display_info(lineage_result, {}, {}, {"src": NodeType.SOURCE, "merge": NodeType.COALESCE})

        assert token_info["parent_tokens"] == [
            {"token_id": "token-parent-a", "row_id": "row-a"},
            {"token_id": "token-parent-b", "row_id": "row-b"},
        ]

    def test_explain_screen_places_a_token_once_at_a_node_it_was_processed_at_twice(self) -> None:
        """Every attempt is a state of its own; the path through the graph names a node once.

        The tree shows a token under the graph path that equals its own, so a
        path with a node twice matched no place and hid the token.
        """
        from elspeth.tui.lineage_view import build_lineage_view_model
        from elspeth.tui.screens.explain_screen import ExplainScreen, _LineageResultLike

        lineage_result = cast(
            _LineageResultLike,
            _LineageResultLikeStub(
                token=_TokenLike(token_id="token-again", row_id="row-again"),
                node_states=(
                    _NodeStateLike("src", 0),
                    _NodeStateLike("step", 1),
                    _NodeStateLike("step", 1),
                    _NodeStateLike("out", 2),
                ),
            ),
        )

        token_info = ExplainScreen()._token_display_info(
            lineage_result, {}, {}, {"src": NodeType.SOURCE, "step": NodeType.TRANSFORM, "out": NodeType.SINK}
        )

        assert token_info["path"] == ["src", "step", "out"]
        view = build_lineage_view_model(
            run_id="run-1",
            nodes=[
                _node("src", "csv", NodeType.SOURCE, sequence=0),
                _node("step", "passthrough", NodeType.TRANSFORM, sequence=1),
                _node("out", "json_sink", NodeType.SINK, sequence=2),
            ],
            edges=[_edge("edge-step", "src", "step", "continue"), _edge("edge-out", "step", "out", "continue")],
            tokens=[token_info],
        )
        assert [item.selection["token_id"] for item in view.items if item.selection["kind"] == "token"] == ["token-again"]


_KINDS = {
    "src": NodeType.SOURCE,
    "gate": NodeType.GATE,
    "left": NodeType.TRANSFORM,
    "right": NodeType.TRANSFORM,
    "batch": NodeType.AGGREGATION,
    "after": NodeType.TRANSFORM,
    "out": NodeType.SINK,
}


@pytest.mark.parametrize(
    ("states", "path"),
    [
        pytest.param(
            [("src", 0, 0), ("gate", 1, 0), ("left", 2, 0), ("gate", 1, 1), ("right", 3, 1), ("out", 4, 0)],
            ["src", "gate", "right", "out"],
            id="another-route",
        ),
        pytest.param([("src", 0, 0), ("left", 1, 0), ("right", 2, 0), ("left", 1, 1)], ["src", "left"], id="ended-earlier"),
        pytest.param(
            [("src", 0, 0), ("left", 1, 0), ("right", 2, 0), ("right", 2, 1), ("out", 3, 0)],
            ["src", "left", "right", "out"],
            id="taken-up-behind-finished-steps",
        ),
        pytest.param(
            [("src", 0, 0), ("left", 1, 0), ("left", 1, 1), ("batch", 2, 0), ("after", 3, 0), ("out", 4, 0)],
            ["src", "left", "batch", "after", "out"],
            id="work-behind-a-batch-counts-anew",
        ),
    ],
)
def test_the_path_of_a_row_that_was_taken_up_again_leaves_out_what_the_lost_attempt_did(
    states: list[tuple[str, int, int]], path: list[str]
) -> None:
    """Each state is (node, step, the first attempt of its claim), in the order in which they were recorded."""
    from elspeth.tui.screens.explain_screen import ExplainScreen, _LineageResultLike

    lineage_result = _LineageResultLikeStub(
        token=_TokenLike(token_id="token", row_id="row"), node_states=tuple(_NodeStateLike(*state) for state in states)
    )

    token_info = ExplainScreen()._token_display_info(cast(_LineageResultLike, lineage_result), {}, {}, _KINDS)

    assert token_info["path"] == path


class TestTreeNodeImmutability:
    """Tests for TreeNode frozen dataclass invariants."""

    def test_tree_node_is_frozen(self) -> None:
        """TreeNode attributes cannot be reassigned."""
        from dataclasses import FrozenInstanceError

        from elspeth.tui.widgets.lineage_tree import TreeNode

        node = TreeNode(label="test", node_type="test")
        with pytest.raises(FrozenInstanceError):
            node.label = "modified"  # type: ignore[misc]

    def test_tree_node_children_is_tuple(self) -> None:
        """TreeNode.children is immutable tuple, not list."""
        from elspeth.tui.widgets.lineage_tree import TreeNode

        child = TreeNode(label="child", node_type="token")
        parent = TreeNode(label="parent", node_type="sink", children=(child,))

        assert isinstance(parent.children, tuple)
        # Tuple doesn't have .append()
        assert not hasattr(parent.children, "append")

    def test_get_node_by_id_returns_immutable_node(self) -> None:
        """Nodes returned by get_node_by_id() cannot be mutated."""
        from dataclasses import FrozenInstanceError

        from elspeth.tui.widgets.lineage_tree import LineageTree

        lineage_data: LineageData = {
            "run_id": "run-001",
            "source": SourceInfo(name="csv_source", node_id="node-001"),
            "transforms": [NodeInfo(name="filter", node_id="node-002", node_type="transform")],
            "sinks": [NodeInfo(name="output", node_id="node-003", node_type="sink")],
            "tokens": [],
        }

        tree = LineageTree(lineage_data)
        node = tree.get_node_by_id("node-002")
        assert node is not None

        # Cannot mutate returned node
        with pytest.raises(FrozenInstanceError):
            node.expanded = False  # type: ignore[misc]

    def test_tree_node_normalizes_list_children_to_tuple(self) -> None:
        """TreeNode deep-freezes container fields in __post_init__, so a list
        of children (if the caller's type annotation was ignored) is normalised
        to a tuple rather than rejected.

        This is the correct behaviour per the freeze contract: deep_freeze
        converts list → tuple, preserving the deep-immutability invariant
        without requiring defensive isinstance guards on the container type.
        The per-element isinstance(child, TreeNode) check remains the
        relevant Tier 1 invariant.
        """
        from elspeth.tui.widgets.lineage_tree import TreeNode

        node = TreeNode(label="test", node_type="test", children=[])  # type: ignore[arg-type]
        assert node.children == ()
        assert isinstance(node.children, tuple)

    def test_tree_node_rejects_non_tree_node_children(self) -> None:
        """TreeNode raises TypeError for children that aren't TreeNodes."""
        from elspeth.tui.widgets.lineage_tree import TreeNode

        with pytest.raises(TypeError, match=r"children\[0\] must be TreeNode"):
            TreeNode(label="test", node_type="test", children=("not a node",))  # type: ignore[arg-type]

    def test_tree_node_rejects_non_string_label(self) -> None:
        """TreeNode raises TypeError for non-string label."""
        from elspeth.tui.widgets.lineage_tree import TreeNode

        with pytest.raises(TypeError, match="label must be str"):
            TreeNode(label=123, node_type="test")  # type: ignore[arg-type]
