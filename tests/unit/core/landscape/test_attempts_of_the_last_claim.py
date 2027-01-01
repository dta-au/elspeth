"""Replay and verify match a row against the last claim that worked on it.

A claim that takes a row up again, after a kill, a stop of the run's host, a
lost lease or the end of its worker, begins above every recorded attempt. A
retry goes on inside its claim. Only the attempts of the last claim at a node
decided the row there, so the other run repeats exactly those.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy.exc import IntegrityError

from elspeth.contracts import CallStatus, CallType, NodeStateStatus, NodeType, RunMode
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, NodeAttempt, OperationType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import calls_table, node_states_table, operations_table, token_work_items_table, tokens_table
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run, register_test_node

_OPEN, _FAILED, _COMPLETED = NodeStateStatus.OPEN, NodeStateStatus.FAILED, NodeStateStatus.COMPLETED

# Rows pass from "first" to "second" and "third". Some of them wait at the batch in between.
_STEPS = {"first": 1, "batch": 2, "second": 3, "third": 4}

# The attempt, the first attempt of its claim, and how it was left.
type Visit = tuple[int, int, NodeStateStatus]


def _runs(db: LandscapeDB | None = None) -> RecorderFactory:
    factory = make_recorder_with_run(run_id="source", source_node_id="source-node", db=db).factory
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="current")
    register_test_node(factory.data_flow, "current", "source-node", plugin_name="source")
    for run_id in ("source", "current"):
        for node_id in _STEPS:
            node_type = NodeType.AGGREGATION if node_id == "batch" else NodeType.TRANSFORM
            register_test_node(factory.data_flow, run_id, node_id, node_type=node_type, plugin_name="transform")
    return factory


def _row(factory: RecorderFactory, run_id: str, *, index: int = 0) -> str:
    _row_record, token = factory.data_flow.create_row_with_token(
        "source-node",
        index,
        {"value": index},
        source_row_index=index,
        ingest_sequence=index,
        coordination_token=leader_coordination_token(factory, run_id),
    )
    _work_begins_at(factory, token.token_id, "first")
    return str(token.token_id)


def _work_begins_at(factory: RecorderFactory, token_id: str, node_id: str) -> None:
    """Record a piece of work for the row: the source hands it to the first node, a batch to the node behind it."""
    now = datetime.now(UTC)
    with factory._db.write_connection() as conn:
        row_id, run_id = conn.execute(select(tokens_table.c.row_id, tokens_table.c.run_id).where(tokens_table.c.token_id == token_id)).one()
        conn.execute(
            insert(token_work_items_table).values(
                work_item_id=f"work-of-{token_id[:8]}-{node_id}",
                run_id=run_id,
                token_id=token_id,
                row_id=row_id,
                node_id=node_id,
                step_index=_STEPS[node_id],
                ingest_sequence=0,
                row_payload_json="{}",
                lineage_path_json="[]",
                status="terminal",
                attempt=1,
                available_at=now,
                created_at=now,
                updated_at=now,
            )
        )


def _visit(factory: RecorderFactory, run_id: str, token_id: str, node_id: str, visit: Visit, *, call: bool = True) -> str:
    """Record one attempt with one call, and name both after the attempt."""
    number, claim_first, status = visit
    state_id = f"{run_id}-{token_id[:8]}-{node_id}-{number}"
    factory.execution.begin_node_state(
        token_id,
        node_id,
        _STEPS[node_id],
        {"value": 1},
        state_id=state_id,
        attempt=NodeAttempt(number=number, claim_first=claim_first),
        member_token=leader_coordination_token(factory, run_id).membership,
    )
    with factory._db.write_connection() as conn:
        if status is not _OPEN:
            conn.execute(
                update(node_states_table)
                .where(node_states_table.c.state_id == state_id)
                .values(
                    status=status.value,
                    completed_at=datetime.now(UTC),
                    duration_ms=1.0,
                    output_hash="0" * 64 if status is _COMPLETED else None,
                )
            )
    if call:
        _call(factory, state_id)
    return state_id


def _call(factory: RecorderFactory, state_id: str) -> None:
    with factory._db.write_connection() as conn:
        conn.execute(
            insert(calls_table).values(
                effect_class="reads",
                settled_at=datetime.now(UTC),
                call_id=f"call-of-{state_id}",
                state_id=state_id,
                call_index=0,
                call_type=CallType.HTTP.value,
                status=CallStatus.SUCCESS.value,
                request_hash="1" * 64,
                created_at=datetime.now(UTC),
            )
        )


def _matches(factory: RecorderFactory, state_id: str) -> tuple[str, list[str]]:
    matched = factory.execution.source_state_id_for_current_state(source_run_id="source", current_state_id=state_id)
    calls = factory.execution.list_source_calls_for_current_parent(
        source_run_id="source", call_type=CallType.HTTP, current_state_id=state_id, current_operation_id=None
    )
    return matched, [call.call_id for call in calls]


@pytest.mark.parametrize(
    ("visits", "counting"),
    [
        pytest.param([(0, 0, _COMPLETED)], [0], id="one-attempt"),
        pytest.param([(0, 0, _FAILED), (1, 0, _COMPLETED)], [0, 1], id="retried"),
        pytest.param([(0, 0, _OPEN), (1, 1, _COMPLETED)], [1], id="killed-in-the-attempt"),
        pytest.param([(0, 0, _FAILED), (1, 1, _COMPLETED)], [1], id="handed-back-or-killed-before-the-retry"),
        pytest.param([(0, 0, _COMPLETED), (1, 1, _COMPLETED)], [1], id="lease-lost-after-the-attempt"),
        pytest.param([(0, 0, _FAILED), (1, 0, _OPEN), (2, 2, _COMPLETED)], [2], id="killed-in-the-retry"),
        pytest.param([(0, 0, _OPEN), (1, 1, _FAILED), (2, 1, _COMPLETED)], [1, 2], id="retried-after-the-kill"),
        pytest.param([(0, 0, _OPEN), (1, 1, _OPEN), (2, 2, _COMPLETED)], [2], id="killed-twice"),
        pytest.param([(0, 0, _OPEN), (1, 1, _FAILED), (2, 1, _FAILED)], [1, 2], id="failed-after-the-kill"),
        pytest.param([(3, 3, _COMPLETED)], [3], id="first-visit-of-a-later-claim"),
    ],
)
def test_only_the_attempts_of_the_last_claim_are_repeated(visits: Sequence[Visit], counting: Sequence[int]) -> None:
    factory = _runs()
    source, current = _row(factory, "source"), _row(factory, "current")
    states = {visit[0]: _visit(factory, "source", source, "first", visit) for visit in visits}

    for position, number in enumerate(counting):
        repeated = _visit(factory, "current", current, "first", (position, 0, _FAILED), call=False)
        assert _matches(factory, repeated) == (states[number], [f"call-of-{states[number]}"])

    lost = {f"call-of-{state_id}" for number, state_id in states.items() if number not in counting}
    assert factory.execution.superseded_call_ids(run_id="source") == lost
    assert factory.execution.superseded_call_ids(run_id="current") == frozenset()

    one_more = _visit(factory, "current", current, "first", (len(counting), 0, _OPEN), call=False)
    with pytest.raises(
        AuditIntegrityError,
        match=rf"started attempt {len(counting) + 1} of row 0 at node first; .* recorded only: {', '.join(str(n + 1) for n in range(len(counting)))}$",
    ):
        factory.execution.source_state_id_for_current_state(source_run_id="source", current_state_id=one_more)
    assert (
        factory.execution.list_source_calls_for_current_parent(
            source_run_id="source", call_type=CallType.HTTP, current_state_id=one_more, current_operation_id=None
        )
        == []
    )


def test_a_claim_of_the_repeating_run_may_begin_above_the_first_attempt() -> None:
    """The place of an attempt within its claim counts in both runs, never its number alone."""
    factory = _runs()
    source, current = _row(factory, "source"), _row(factory, "current")
    first, second = (_visit(factory, "source", source, "first", (number, 0, _FAILED)) for number in (0, 1))
    for number, matched in ((3, first), (4, second)):
        repeated = _visit(factory, "current", current, "first", (number, 3, _FAILED), call=False)
        assert _matches(factory, repeated) == (matched, [f"call-of-{matched}"])


def test_a_missing_attempt_between_two_others_is_named() -> None:
    factory = _runs()
    source, current = _row(factory, "source"), _row(factory, "current")
    for number in (0, 2):
        _visit(factory, "source", source, "first", (number, 0, _FAILED))
    repeated = _visit(factory, "current", current, "first", (1, 0, _OPEN), call=False)
    with pytest.raises(AuditIntegrityError, match=r"started attempt 2 of row 0 at node first; the audited run recorded only: 1, 3$"):
        factory.execution.source_state_id_for_current_state(source_run_id="source", current_state_id=repeated)


def test_an_attempt_of_an_earlier_claim_after_a_later_one_is_refused() -> None:
    """No writer leaves this order behind: a claim that has lost the row makes no further attempt."""
    factory = _runs()
    source, current = _row(factory, "source"), _row(factory, "current")
    for visit in ((0, 0, _FAILED), (1, 1, _FAILED), (2, 0, _COMPLETED)):
        _visit(factory, "source", source, "first", visit)
    repeated = _visit(factory, "current", current, "first", (0, 0, _OPEN), call=False)
    with pytest.raises(AuditIntegrityError, match="Attempt 3 of row 0 at node first belongs to an earlier claim than the one before it"):
        _matches(factory, repeated)


def test_each_node_and_each_row_has_its_own_last_claim() -> None:
    """The cut fell at the second node: the first was done again, and the next row was never cut."""
    scenario_each_node_and_each_row_has_its_own_last_claim(_runs())


def scenario_each_node_and_each_row_has_its_own_last_claim(factory: RecorderFactory) -> None:
    cut, whole = _row(factory, "source"), _row(factory, "source", index=1)
    lost = [
        _visit(factory, "source", cut, "first", (0, 0, _COMPLETED)),
        _visit(factory, "source", cut, "second", (0, 0, _FAILED)),
        _visit(factory, "source", cut, "second", (1, 0, _OPEN)),
    ]
    expected = {
        (0, "first"): _visit(factory, "source", cut, "first", (2, 2, _COMPLETED)),
        (0, "second"): _visit(factory, "source", cut, "second", (2, 2, _COMPLETED)),
        (1, "first"): _visit(factory, "source", whole, "first", (0, 0, _COMPLETED)),
        (1, "second"): _visit(factory, "source", whole, "second", (0, 0, _COMPLETED)),
    }

    rows = [_row(factory, "current", index=index) for index in (0, 1)]
    for (index, node_id), state_id in expected.items():
        repeated = _visit(factory, "current", rows[index], node_id, (0, 0, _COMPLETED), call=False)
        assert _matches(factory, repeated)[0] == state_id
    assert factory.execution.superseded_call_ids(run_id="source") == {f"call-of-{state_id}" for state_id in lost}


def test_a_later_claim_supersedes_what_lies_behind_its_start_and_nothing_before() -> None:
    factory = _runs()
    ended, went_on = _row(factory, "source"), _row(factory, "source", index=1)
    lost = [
        _visit(factory, "source", ended, "first", (0, 0, _COMPLETED)),
        _visit(factory, "source", ended, "second", (0, 0, _OPEN)),
    ]
    _visit(factory, "source", ended, "first", (1, 1, _FAILED))
    _visit(factory, "source", went_on, "first", (0, 0, _COMPLETED))
    # New work of another row at the node of the lost call keeps nothing of the row that ended.
    _work_begins_at(factory, went_on, "second")
    _visit(factory, "source", went_on, "second", (1, 1, _COMPLETED))
    assert factory.execution.superseded_call_ids(run_id="source") == {f"call-of-{state_id}" for state_id in lost}


def test_a_first_claim_behind_a_batch_is_not_superseded() -> None:
    """The row was taken up again before the batch. The batch begins at attempt 0, the work behind it above all attempts."""
    scenario_a_first_claim_behind_a_batch_is_not_superseded(_runs())


def scenario_a_first_claim_behind_a_batch_is_not_superseded(factory: RecorderFactory) -> None:
    source, current = _row(factory, "source"), _row(factory, "current")
    lost = _visit(factory, "source", source, "first", (0, 0, _OPEN))
    counting = [
        _visit(factory, "source", source, "first", (1, 1, _COMPLETED)),
        _visit(factory, "source", source, "batch", (0, 0, _COMPLETED)),
    ]
    _work_begins_at(factory, source, "second")
    counting += [_visit(factory, "source", source, node_id, (2, 2, _COMPLETED)) for node_id in ("second", "third")]
    assert factory.execution.superseded_call_ids(run_id="source") == {f"call-of-{lost}"}
    for node_id, state_id in zip(_STEPS, counting, strict=True):
        assert _matches(factory, _visit(factory, "current", current, node_id, (0, 0, _COMPLETED), call=False))[0] == state_id


def test_each_piece_of_work_has_its_own_lost_claims() -> None:
    """The work before the batch, the batch itself and the work behind it were each cut off once."""
    factory = _runs()
    source = _row(factory, "source")
    lost = [_visit(factory, "source", source, "first", (0, 0, _OPEN))]
    _visit(factory, "source", source, "first", (1, 1, _COMPLETED))
    lost.append(_visit(factory, "source", source, "batch", (0, 0, _OPEN)))
    _visit(factory, "source", source, "batch", (2, 2, _COMPLETED))
    _work_begins_at(factory, source, "second")
    lost += [_visit(factory, "source", source, "second", (3, 3, _COMPLETED)), _visit(factory, "source", source, "third", (3, 3, _OPEN))]
    # The claim that took the row up again ended it, so it never came to the third node.
    _visit(factory, "source", source, "second", (4, 4, _FAILED))
    assert factory.execution.superseded_call_ids(run_id="source") == {f"call-of-{state_id}" for state_id in lost}


def test_a_piece_of_work_that_begins_later_does_not_keep_a_lost_node() -> None:
    """The lost claim came to the second node. The later one took another way, and the row went on at the third."""
    factory = _runs()
    source = _row(factory, "source")
    lost = [_visit(factory, "source", source, "first", (0, 0, _COMPLETED)), _visit(factory, "source", source, "second", (0, 0, _OPEN))]
    _visit(factory, "source", source, "first", (1, 1, _COMPLETED))
    _work_begins_at(factory, source, "third")
    _visit(factory, "source", source, "third", (2, 2, _COMPLETED))
    assert factory.execution.superseded_call_ids(run_id="source") == {f"call-of-{state_id}" for state_id in lost}


def test_a_lost_claim_on_another_route_is_superseded_by_the_work_behind_the_batch() -> None:
    """The lost claim went directly to the third node. The later one went through the batch, and new work came there."""
    factory = _runs()
    source, current = _row(factory, "source"), _row(factory, "current")
    lost = [_visit(factory, "source", source, "first", (0, 0, _COMPLETED)), _visit(factory, "source", source, "third", (0, 0, _OPEN))]
    _visit(factory, "source", source, "first", (1, 1, _COMPLETED))
    _visit(factory, "source", source, "batch", (0, 0, _COMPLETED))
    _work_begins_at(factory, source, "second")
    _visit(factory, "source", source, "second", (2, 2, _COMPLETED))
    decided = _visit(factory, "source", source, "third", (2, 2, _COMPLETED))
    assert factory.execution.superseded_call_ids(run_id="source") == {f"call-of-{state_id}" for state_id in lost}
    repeated = _visit(factory, "current", current, "third", (0, 0, _COMPLETED), call=False)
    assert _matches(factory, repeated) == (decided, [f"call-of-{decided}"])


def test_work_behind_a_batch_that_was_made_again_may_begin_at_the_first_attempt() -> None:
    """No claim was lost: the run was cut while the row waited. Another process then did the work behind the batch."""
    factory = _runs()
    source = _row(factory, "source")
    _visit(factory, "source", source, "first", (0, 0, _COMPLETED))
    lost = _visit(factory, "source", source, "batch", (0, 0, _OPEN))
    _visit(factory, "source", source, "batch", (1, 1, _COMPLETED))
    _work_begins_at(factory, source, "second")
    for node_id in ("second", "third"):
        _visit(factory, "source", source, node_id, (0, 0, _COMPLETED))
    assert factory.execution.superseded_call_ids(run_id="source") == {f"call-of-{lost}"}


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize(
    ("lost", "again"),
    [
        pytest.param(("first", _OPEN), ("first", _COMPLETED), id="same-node"),
        pytest.param(("first", _FAILED), ("first", _COMPLETED), id="handed-back"),
        pytest.param(("second", _OPEN), ("first", _FAILED), id="row-ended-before-the-node"),
        pytest.param(None, ("first", _COMPLETED), id="no-earlier-claim"),
    ],
)
def test_only_the_archives_of_the_claim_that_decided_the_row_are_needed(
    mode: RunMode, lost: tuple[str, NodeStateStatus] | None, again: tuple[str, NodeStateStatus]
) -> None:
    """Each call here has its hashes and no archive, like that of a worker that was killed while it recorded the call."""
    factory = _runs()
    source = _row(factory, "source")
    if lost is not None:
        _visit(factory, "source", source, lost[0], (0, 0, lost[1]))
    number = 0 if lost is None else 1

    def session() -> AuditedCallModeSession:
        token = leader_coordination_token(factory, "current")
        return AuditedCallModeSession(factory, current_run_id="current", source_run_id="source", mode=mode, coordination_token=token)

    decided = _visit(factory, "source", source, again[0], (number, number, again[1]), call=False)
    session()
    _call(factory, decided)
    with pytest.raises(AuditIntegrityError, match=f"Source call call-of-{decided} has no complete request archive"):
        session()


def _check(
    factory: RecorderFactory,
    run_id: str,
    node_id: str,
    status: str = "completed",
    *,
    plugin: str = "llm",
    operation_type: OperationType = "runtime_preflight",
) -> tuple[str, str]:
    """A start of the run checks the service of a node: the operation and its one call."""
    operation_id = factory.execution.begin_operation(
        node_id, operation_type, input_data={"transform_plugin": plugin}, coordination_token=leader_coordination_token(factory, run_id)
    ).operation_id
    call_id = f"check-{operation_id}"
    with factory._db.write_connection() as conn:
        if status != "open":
            ended = {
                "status": status,
                "completed_at": datetime.now(UTC),
                "duration_ms": 1.0,
                "error_message": "refused" if status == "failed" else None,
            }
            conn.execute(update(operations_table).where(operations_table.c.operation_id == operation_id).values(ended))
        conn.execute(
            insert(calls_table).values(
                effect_class="reads",
                settled_at=datetime.now(UTC),
                call_id=call_id,
                operation_id=operation_id,
                call_index=0,
                call_type=CallType.HTTP.value,
                status=CallStatus.SUCCESS.value,
                request_hash="1" * 64,
                created_at=datetime.now(UTC),
            )
        )
    return operation_id, call_id


def _matching_checks(factory: RecorderFactory, node_id: str) -> list[str]:
    operation_id, _call_id = _check(factory, "current", node_id)
    matched = factory.execution.list_source_calls_for_current_parent(
        source_run_id="source", call_type=CallType.HTTP, current_state_id=None, current_operation_id=operation_id
    )
    return [call.call_id for call in matched]


@pytest.mark.parametrize(
    "starts",
    [
        pytest.param(["completed"], id="one-start"),
        pytest.param(["completed", "completed"], id="resumed"),
        pytest.param(["completed", "completed", "completed"], id="resumed-twice"),
        pytest.param(["failed", "completed"], id="check-failed-then-resumed"),
        pytest.param(["completed", "open", "completed"], id="killed-in-the-check-then-resumed"),
    ],
)
def test_only_the_last_starts_check_of_a_service_is_repeated(starts: Sequence[str]) -> None:
    """Each start of a run, the resumes included, checks the services of its nodes. The repeating run starts once."""
    scenario_only_the_last_starts_check_of_a_service_is_repeated(_runs(), starts)


def scenario_only_the_last_starts_check_of_a_service_is_repeated(factory: RecorderFactory, starts: Sequence[str]) -> None:
    recorded = {node_id: [_check(factory, "source", node_id, status)[1] for status in starts] for node_id in ("first", "second")}
    for node_id, call_ids in recorded.items():
        assert _matching_checks(factory, node_id) == call_ids[-1:]
    earlier = {call_id for call_ids in recorded.values() for call_id in call_ids[:-1]}
    assert factory.execution.superseded_call_ids(run_id="source") == earlier


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize("later", ["none", "other-node", "other-check", "failed", "open", "other-run", "other-operation"])
def test_a_check_that_no_later_start_completed_again_is_needed(mode: RunMode, later: str) -> None:
    """The call has no archive here, so a run that needs it refuses to start and names it."""
    factory = _runs()
    _operation_id, call_id = _check(factory, "source", "first")
    if later == "other-node":
        # The occurrences count for each node, so only the second check there has a higher number.
        _check(factory, "source", "second", plugin="another")
        _check(factory, "source", "second")
    elif later == "other-check":
        _check(factory, "source", "first", plugin="another")
    elif later in ("failed", "open"):
        _check(factory, "source", "first", later)
    elif later == "other-run":
        _check(factory, "current", "first")
        _check(factory, "current", "first")
    elif later == "other-operation":
        _check(factory, "source", "first", operation_type="sink_write")
        _check(factory, "source", "first", operation_type="sink_write")
    assert factory.execution.superseded_call_ids(run_id="source") == frozenset()
    with pytest.raises(AuditIntegrityError, match=r"Source call check-.* has no complete request archive"):
        AuditedCallModeSession(
            factory,
            current_run_id="current",
            source_run_id="source",
            mode=mode,
            coordination_token=leader_coordination_token(factory, "current"),
        )
    assert call_id in _matching_checks(factory, "first") or later == "other-check"


def test_a_repeating_run_that_took_its_own_row_up_again_starts_over() -> None:
    """Both sides count from the start of the claim, not from the number of the attempt."""
    factory = _runs()
    source, current = _row(factory, "source"), _row(factory, "current")
    state_id = _visit(factory, "source", source, "first", (0, 0, _COMPLETED))
    _visit(factory, "current", current, "first", (0, 0, _OPEN), call=False)
    again = _visit(factory, "current", current, "first", (1, 1, _OPEN), call=False)
    assert _matches(factory, again)[0] == state_id


def test_the_number_of_statements_does_not_grow_with_the_attempts() -> None:
    counts = []
    for retries in (0, 6):
        factory = _runs()
        source, current = _row(factory, "source"), _row(factory, "current")
        for number in range(retries + 1):
            _visit(factory, "source", source, "first", (number, 0, _FAILED))
        repeated = _visit(factory, "current", current, "first", (0, 0, _OPEN), call=False)
        sent: list[str] = []

        def count(_conn: object, _cursor: object, statement: str, *_rest: object, sent: list[str] = sent) -> None:
            if statement.startswith("SELECT"):
                sent.append(statement)

        event.listen(factory._db.engine, "before_cursor_execute", count)
        try:
            factory.execution.source_state_id_for_current_state(source_run_id="source", current_state_id=repeated)
            matched = len(sent)
            factory.execution.superseded_call_ids(run_id="source")
        finally:
            event.remove(factory._db.engine, "before_cursor_execute", count)
        counts.append((matched, len(sent) - matched))
    assert counts[0] == counts[1]
    assert counts[0][1] == 1


@pytest.mark.parametrize("claim_first", [-1, 2])
def test_the_store_refuses_a_claim_that_began_after_its_attempt(claim_first: int) -> None:
    scenario_the_store_refuses_a_claim_that_began_after_its_attempt(_runs(), claim_first)


def scenario_the_store_refuses_a_claim_that_began_after_its_attempt(factory: RecorderFactory, claim_first: int) -> None:
    state_id = _visit(factory, "source", _row(factory, "source", index=claim_first + 1), "first", (1, 0, _OPEN), call=False)
    with pytest.raises(IntegrityError, match="ck_node_states_claim_first_attempt"), factory._db.write_connection() as conn:
        conn.execute(update(node_states_table).where(node_states_table.c.state_id == state_id).values(claim_first_attempt=claim_first))


def test_the_store_refuses_an_attempt_without_its_claim() -> None:
    factory = _runs()
    token_id = _row(factory, "source")
    values = {
        "state_id": "unclaimed",
        "token_id": token_id,
        "run_id": "source",
        "node_id": "first",
        "step_index": 1,
        "attempt": 0,
        "status": _OPEN.value,
        "input_hash": "0" * 64,
        "started_at": datetime.now(UTC),
    }
    with pytest.raises(IntegrityError, match="claim_first_attempt"), factory._db.write_connection() as conn:
        conn.execute(insert(node_states_table).values(values))


def test_an_attempt_names_the_start_of_its_claim() -> None:
    assert NodeAttempt.begins_claim(2) == NodeAttempt(number=2, claim_first=2)
    assert NodeAttempt(number=3, claim_first=2).raised_by(4) == NodeAttempt(number=7, claim_first=6)
    assert NodeAttempt.begins_claim(0) == FIRST_NODE_ATTEMPT
    for number, claim_first in ((0, 1), (0, -1), (-1, -1)):
        with pytest.raises(ValueError):
            NodeAttempt(number=number, claim_first=claim_first)
    not_integers: list[tuple[Any, Any]] = [(True, 0), (1, False), ("1", 0)]
    for number, claim_first in not_integers:
        with pytest.raises(TypeError):
            NodeAttempt(number=number, claim_first=claim_first)
