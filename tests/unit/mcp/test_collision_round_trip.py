"""The collision reader admits every form the merge writes."""

from dataclasses import replace

import pytest

from elspeth.contracts import NodeStateStatus, NodeType
from elspeth.contracts.coalesce_enums import CoalescePolicy, MergeStrategy
from elspeth.contracts.coalesce_metadata import ArrivalOrderEntry, CoalesceMetadata
from elspeth.contracts.errors import CoalesceFailureReason
from elspeth.mcp.analyzers.queries import list_collisions
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run, register_test_node


def _merged(origins: dict[str, str], collisions: dict[str, list[str]] | None, *, lost: bool = False) -> CoalesceMetadata:
    base = CoalesceMetadata.for_merge(
        policy=CoalescePolicy.BEST_EFFORT,
        merge_strategy=MergeStrategy.UNION,
        expected_branches=("a", "b", "c"),
        branches_arrived=("b", "a"),
        branches_lost={"c": "quarantined"} if lost else {},
        lost_branch_expected_fields={"c": ("id",)} if lost else None,
        arrival_order=[ArrivalOrderEntry("b", 0.0), ArrivalOrderEntry("a", 5.0)],
        wait_duration_ms=5.0,
    )
    return CoalesceMetadata.with_union_result(base, field_origins=origins, collisions=collisions)


@pytest.mark.parametrize(
    ("written", "status", "winner"),
    [
        (_merged({"id": "b", "": "a"}, {"id": ["a", "b"]}), NodeStateStatus.COMPLETED, "b"),
        (_merged({"id": "a"}, {"id": ["a", "b"]}), NodeStateStatus.COMPLETED, "a"),
        (_merged({"id": "b"}, {"id": ["a", "b"]}, lost=True), NodeStateStatus.COMPLETED, "b"),
        (_merged({"id": "b"}, {"id": ["a", "b"]}), NodeStateStatus.FAILED, None),
    ],
    ids=["last wins", "first wins", "lost branch", "failed merge"],
)
def test_written_collisions_are_listed(written: CoalesceMetadata, status: NodeStateStatus, winner: str | None) -> None:
    (record,) = _stored_and_listed(written, status)
    assert record["collision_fields"] == [{"field": "id", "contributing_branches": ["a", "b"], "winner_branch": winner}]


@pytest.mark.parametrize(
    "written",
    [
        _merged({"union_field_collisions": "b"}, None),
        replace(_merged({}, None), merge_strategy=MergeStrategy.NESTED, union_field_origins=None),
    ],
    ids=["field named like the record", "nested"],
)
def test_a_merge_without_collisions_lists_nothing(written: CoalesceMetadata) -> None:
    assert _stored_and_listed(written, NodeStateStatus.COMPLETED) == []


def _stored_and_listed(written: CoalesceMetadata, status: NodeStateStatus) -> list[dict[str, object]]:
    setup = make_recorder_with_run(run_id="r")
    register_test_node(setup.data_flow, "r", "merge", node_type=NodeType.COALESCE, plugin_name="coalesce:m")
    seat = leader_coordination_token(setup.factory, "r")
    _, token = setup.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"x": 1}, source_row_index=0, ingest_sequence=0, coordination_token=seat
    )
    state = setup.execution.begin_node_state(token.token_id, "merge", 1, {"x": 1}, member_token=seat.membership)
    if status is NodeStateStatus.FAILED:
        reason = CoalesceFailureReason(
            failure_reason="union_field_collision", expected_branches=("a", "b"), branches_arrived=("a", "b"), merge_policy="union"
        )
        setup.execution.complete_node_state(
            state.state_id, NodeStateStatus.FAILED, duration_ms=1.0, error=reason, context_after=written, member_token=seat.membership
        )
    else:
        setup.execution.complete_node_state(
            state.state_id,
            NodeStateStatus.COMPLETED,
            output_data={"id": 1},
            duration_ms=1.0,
            context_after=written,
            member_token=seat.membership,
        )
    return [dict(record) for record in list_collisions(setup.db, setup.factory, "r")]
