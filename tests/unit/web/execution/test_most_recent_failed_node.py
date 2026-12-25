"""Which node a failed run's message and event name: the newest failure that still stands."""

import pytest

from elspeth.contracts import ExecutionError, NodeStateStatus, NodeType
from elspeth.contracts.audit import NodeAttempt
from elspeth.core.landscape.database import LandscapeDB
from elspeth.web.execution.service import _load_most_recent_failed_node_id
from tests.fixtures.landscape import RecorderSetup, make_recorder_with_run, register_test_node


def attempt_at(setup: RecorderSetup, token_id: str, node_id: str, attempt: int, status: NodeStateStatus, *, step: int = 1) -> None:
    member = setup.coordination_token.membership
    state = setup.execution.begin_node_state(
        token_id, node_id, step, {"x": 0}, member_token=member, attempt=NodeAttempt.begins_claim(attempt)
    )
    if status is NodeStateStatus.COMPLETED:
        setup.execution.complete_node_state(
            state.state_id, NodeStateStatus.COMPLETED, output_data={"x": 0}, duration_ms=1.0, member_token=member
        )
    else:
        setup.execution.complete_node_state(
            state.state_id,
            NodeStateStatus.FAILED,
            member_token=member,
            duration_ms=1.0,
            error=ExecutionError(exception="the step failed", exception_type="RuntimeError"),
        )


def run_with_two_rows(run_id: str, *, db: LandscapeDB | None = None) -> tuple[RecorderSetup, list[str]]:
    setup = make_recorder_with_run(run_id=run_id, source_node_id="source-0", db=db)
    for node_id in ("early", "late"):
        register_test_node(setup.data_flow, setup.run_id, node_id, node_type=NodeType.TRANSFORM, plugin_name="passthrough")
    tokens = []
    for index in range(2):
        _row, token = setup.data_flow.create_row_with_token(
            coordination_token=setup.coordination_token,
            source_node_id=setup.source_node_id,
            row_index=index,
            data={"x": index},
            source_row_index=index,
            ingest_sequence=index,
        )
        tokens.append(token.token_id)
    return setup, tokens


def test_a_failed_attempt_that_a_later_attempt_replaced_is_not_named() -> None:
    """A row was processed again at the step and passed: that step did not fail the run."""
    setup, (first, second) = run_with_two_rows("failed-node-replaced-run")
    attempt_at(setup, first, "early", 0, NodeStateStatus.FAILED)
    attempt_at(setup, second, "late", 0, NodeStateStatus.FAILED)
    attempt_at(setup, second, "late", 1, NodeStateStatus.COMPLETED)

    assert _load_most_recent_failed_node_id(setup.db, run_id=setup.run_id) == "early"


def test_no_node_is_named_when_every_failed_attempt_was_replaced() -> None:
    setup, (first, _second) = run_with_two_rows("failed-node-none-run")
    attempt_at(setup, first, "late", 0, NodeStateStatus.FAILED)
    attempt_at(setup, first, "late", 1, NodeStateStatus.COMPLETED)

    assert _load_most_recent_failed_node_id(setup.db, run_id=setup.run_id) is None


def test_the_newest_failure_that_stands_is_named() -> None:
    """Control: a failed last attempt is named, also when an earlier attempt at the step had failed too."""
    setup, (first, second) = run_with_two_rows("failed-node-stands-run")
    attempt_at(setup, first, "early", 0, NodeStateStatus.FAILED)
    attempt_at(setup, second, "late", 0, NodeStateStatus.FAILED)
    attempt_at(setup, second, "late", 1, NodeStateStatus.FAILED)

    assert _load_most_recent_failed_node_id(setup.db, run_id=setup.run_id) == "late"


@pytest.mark.parametrize("between, named", [(NodeType.GATE, "early"), (NodeType.AGGREGATION, "late")])
def test_a_failure_on_a_route_the_later_attempt_did_not_take_is_not_named(between: NodeType, named: str) -> None:
    """The row was taken up again at the gate and went another way: its old failure is no part of its path.

    Behind a node that numbers its attempts for itself, a failure at attempt 0 is no older one, and stands.
    """
    setup, (first, second) = run_with_two_rows(f"failed-node-other-route-{between.value}")
    register_test_node(setup.data_flow, setup.run_id, "gate", node_type=NodeType.GATE, plugin_name="gate")
    register_test_node(setup.data_flow, setup.run_id, "between", node_type=between, plugin_name="between")
    attempt_at(setup, first, "early", 0, NodeStateStatus.FAILED)
    attempt_at(setup, second, "gate", 0, NodeStateStatus.COMPLETED)
    attempt_at(setup, second, "between", 0, NodeStateStatus.COMPLETED, step=2)
    attempt_at(setup, second, "late", 0, NodeStateStatus.FAILED, step=3)
    attempt_at(setup, second, "gate", 1, NodeStateStatus.COMPLETED)

    assert _load_most_recent_failed_node_id(setup.db, run_id=setup.run_id) == named
