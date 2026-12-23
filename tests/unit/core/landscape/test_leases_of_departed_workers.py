"""A lease ends when its time runs out or when its holder has left the run.

The scenarios take a database so that
``tests/testcontainer/core/test_leases_of_departed_workers_postgres.py`` runs
them on PostgreSQL as well.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

import pytest
from sqlalchemy import delete, event, insert, select, update

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.audit import NodeAttempt, TokenRef
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipLost, WorkerMembershipToken, mint_worker_id
from elspeth.contracts.enums import NodeStateStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import RunLeadershipLostError, RunMembershipLostError
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import calls_table, run_workers_table, token_outcomes_table, token_work_items_table
from tests.fixtures.landscape import RecorderSetup, expire_leader_seat, expire_lease, expire_worker, make_recorder_with_run
from tests.helpers.claim_queue import claimer, seed_waiting_items
from tests.helpers.sqlite_steps import sqlite_steps
from tests.unit.core.landscape.test_claim_writes_after_lost_authority import _contents, _refusals
from tests.unit.engine.test_follower_result_events import _claim

_ROWS = 12
_LEFT = ("departed", "evicted")


def _leases(db: LandscapeDB) -> dict[str, tuple[str, str | None, int]]:
    items = token_work_items_table.c
    with db.connection() as conn:
        rows = conn.execute(select(items.token_id, items.status, items.lease_owner, items.attempt))
        return {token: (status, owner, attempt) for token, status, owner, attempt in rows}


def _take_over(setup: RecorderSetup) -> CoordinationToken:
    """Take the seat as a resume does, at the first moment a dead leader's seat allows it."""
    return setup.factory.run_coordination.acquire_run_leadership(
        run_id=setup.run_id, worker_id=mint_worker_id(setup.run_id), window_seconds=60.0, entry_point="resume"
    )


def _leave(setup: RecorderSetup, member: WorkerMembershipToken, how: str) -> None:
    """End a joined worker's membership, which leaves its lease with all of its time."""
    if how == "departed":
        setup.factory.run_coordination.depart_worker(member_token=member)
        return
    with setup.db.write_connection() as conn:
        workers = run_workers_table
        changed = conn.execute(
            update(workers).where(workers.c.worker_id == member.worker_id).values(status="evicted", evicted_at=workers.c.registered_at)
        )
        assert changed.rowcount == 1


def scenario_the_next_leader_takes_every_row(ended: str, *, db: LandscapeDB | None = None) -> None:
    """The former leader held some of the rows that wait for a sink, each with a lease that has time left."""
    setup = make_recorder_with_run(db=db)
    waiting = seed_waiting_items(setup, count=_ROWS, status=TokenWorkStatus.PENDING_SINK)
    first = setup.coordination_token
    claim = claimer(setup, TokenWorkStatus.PENDING_SINK)
    held = [claim() for _ in range(_ROWS - 3)]
    assert all(item is not None for item in held)
    # One of them ran out earlier than the others, which alone is no reason to take only that one.
    assert held[0] is not None
    expire_lease(setup.db.engine, held[0].work_item_id)
    if ended == "error":
        setup.factory.run_coordination.release_seat(token=first)
    else:
        expire_leader_seat(setup.db, setup.run_id)
    second = _take_over(setup)
    scheduler = setup.factory.scheduler
    # No write to an output was begun, so there is none whose rows a resume would have to wait for.
    assert scheduler.reads.seconds_until_open_write_rows_are_free(run_id=setup.run_id, caller_owner=second.worker_id) is None
    assert scheduler.recover_expired_leases(coordination_token=second) == len(held)
    assert set(_leases(setup.db).values()) == {("pending_sink", None, 1)}
    taken = []
    while (item := scheduler.claim_pending_sink(coordination_token=second, lease_owner=second.worker_id, lease_seconds=300)) is not None:
        taken.append(item.work_item_id)
    assert taken == waiting


def scenario_a_joined_workers_row(state: str, *, db: LandscapeDB | None = None) -> None:
    """Only a lease that ran out, or one whose holder is known to have left, is taken back."""
    setup, member, claim, _ = _claim(db=db)
    recover = setup.factory.scheduler.recover_expired_leases
    if state in _LEFT:
        _leave(setup, member, state)
        assert recover(coordination_token=setup.coordination_token) == 1
        assert _leases(setup.db) == {claim.token_id: ("ready", None, claim.attempt + 1)}
        return
    if state == "without a heartbeat":
        expire_worker(setup.db.engine, member.worker_id, seconds_ago=10_000)
    elif state == "without a registration":
        with setup.db.write_connection() as conn:
            conn.execute(delete(run_workers_table).where(run_workers_table.c.worker_id == member.worker_id))
    before = _leases(setup.db)
    assert recover(coordination_token=setup.coordination_token) == 0
    assert _leases(setup.db) == before == {claim.token_id: ("leased", member.worker_id, claim.attempt)}
    expire_lease(setup.db.engine, claim.work_item_id)
    assert recover(coordination_token=setup.coordination_token) == (state != "living")


def scenario_a_departure_in_another_run(*, db: LandscapeDB | None = None) -> None:
    """The worker left another run. Its lease in this one stays until its time runs out."""
    setup, member, claim, _ = _claim(db=db)
    other = make_recorder_with_run(db=setup.db)
    with setup.db.write_connection() as conn:
        workers = run_workers_table
        conn.execute(
            update(workers)
            .where(workers.c.worker_id == member.worker_id)
            .values(run_id=other.run_id, status="departed", departed_at=workers.c.registered_at)
        )
    assert setup.factory.scheduler.recover_expired_leases(coordination_token=setup.coordination_token) == 0
    assert _leases(setup.db)[claim.token_id] == ("leased", member.worker_id, claim.attempt)


def scenario_a_row_that_a_joined_worker_failed(state: str, *, db: LandscapeDB | None = None) -> None:
    """The end of a run takes back a row without an outcome, once its worker is known to have left."""
    setup, member, claim, _ = _claim(db=db)
    scheduler, seat = setup.factory.scheduler, setup.coordination_token
    if state == "decided":
        setup.data_flow.record_token_outcome(
            TokenRef(token_id=claim.token_id, run_id=setup.run_id),
            TerminalOutcome.FAILURE,
            TerminalPath.UNROUTED,
            member_token=member,
            work_item=claim,
            error_hash="0123456789abcdef",
        )
    scheduler.mark_failed(member_token=member, work_item_id=claim.work_item_id, expected_lease_owner=member.worker_id)
    if state in _LEFT or state == "decided":
        _leave(setup, member, state if state in _LEFT else "departed")
    left = {} if state == "decided" else {member.worker_id: state in _LEFT}
    assert scheduler.reads.peers_that_left_failed_work(run_id=setup.run_id, caller_owner=seat.worker_id) == left
    # A resume that starts now accepts the row in each of these states.
    assert scheduler.leases.verify_resume_coverage(coordination_token=seat) is None
    before = _leases(setup.db)
    taken = scheduler.leases.requeue_undecided_failed_work(coordination_token=seat, of_departed_workers=True)
    assert taken == (state in _LEFT)
    after = {claim.token_id: ("ready", None, claim.attempt + 1)} if state in _LEFT else before
    assert _leases(setup.db) == after
    assert before == {claim.token_id: ("failed", None, claim.attempt)}
    assert scheduler.reads.peers_that_left_failed_work(run_id=setup.run_id, caller_owner=seat.worker_id) == ({} if taken else left)


@pytest.mark.parametrize("state", [*_LEFT, "living", "decided"])
def test_a_row_that_a_joined_worker_failed_is_taken_back_only_when_it_has_left(state: str) -> None:
    scenario_a_row_that_a_joined_worker_failed(state)


def test_a_run_without_joined_workers_does_not_read_its_failed_rows() -> None:
    steps = []
    for count in (20, 200):
        setup = make_recorder_with_run()
        seed_waiting_items(setup, count=count, status=TokenWorkStatus.READY)
        claim, scheduler, seat = claimer(setup, TokenWorkStatus.READY), setup.factory.scheduler, setup.coordination_token
        for _ in range(count):
            item = claim()
            assert item is not None
            scheduler.mark_failed(member_token=seat.membership, work_item_id=item.work_item_id, expected_lease_owner=seat.worker_id)
        read = scheduler.reads.peers_that_left_failed_work
        steps.append(sqlite_steps(setup.db.engine, lambda read=read, setup=setup: read(run_id=setup.run_id, caller_owner="another worker")))
    assert steps[0] == steps[1], steps


def test_the_search_for_failed_rows_does_not_read_the_events_of_other_rows() -> None:
    """A joined worker failed one row. The rows of the leader leave events, and they add no work."""
    steps = []
    for count in (20, 200):
        setup = make_recorder_with_run()
        seed_waiting_items(setup, count=count, status=TokenWorkStatus.READY)
        scheduler, seat = setup.factory.scheduler, setup.coordination_token
        run = setup.run_lifecycle.get_run(setup.run_id)
        assert run is not None
        member = setup.factory.run_coordination.admit_follower(
            run_id=setup.run_id, worker_id="peer", config_hash=run.config_hash, window_seconds=80
        )
        failed = scheduler.claim_ready(member_token=member, lease_owner="peer", lease_seconds=300)
        assert failed is not None
        scheduler.mark_failed(member_token=member, work_item_id=failed.work_item_id, expected_lease_owner="peer")
        claim = claimer(setup, TokenWorkStatus.READY)
        assert all(claim() is not None for _ in range(count - 1))
        read, found = partial(scheduler.reads.peers_that_left_failed_work, run_id=setup.run_id, caller_owner=seat.worker_id), []
        steps.append(sqlite_steps(setup.db.engine, lambda read=read, found=found: found.append(read())))
        assert found == [{"peer": False}]
    assert steps[0] == steps[1], steps


@pytest.mark.parametrize("ended", ["error", "kill"])
def test_the_next_leader_takes_every_row_of_the_former_one(ended: str) -> None:
    scenario_the_next_leader_takes_every_row(ended)


@pytest.mark.parametrize("state", [*_LEFT, "living", "without a heartbeat", "without a registration"])
def test_a_joined_workers_row_is_taken_back_only_when_its_lease_has_ended(state: str) -> None:
    scenario_a_joined_workers_row(state)


def test_a_departure_in_another_run_ends_no_lease_here() -> None:
    scenario_a_departure_in_another_run()


@dataclass(frozen=True)
class _Writer:
    setup: RecorderSetup
    member: WorkerMembershipToken
    claim: TokenWorkItem
    state_id: str

    @property
    def scheduler(self) -> dict[str, str | WorkerMembershipToken]:
        return {"member_token": self.member, "work_item_id": self.claim.work_item_id, "expected_lease_owner": self.member.worker_id}


def _record_call(w: _Writer) -> object:
    return w.setup.execution.record_call(
        w.state_id,
        0,
        CallType.LLM,
        CallStatus.SUCCESS,
        RawCallPayload({"model": "m"}),
        RawCallPayload({"content": "y"}),
        latency_ms=1.0,
        member_token=w.member,
        work_item=w.claim,
    )


def _enqueue(w: _Writer) -> object:
    return w.setup.factory.scheduler.enqueue_ready(
        member_token=w.member,
        token_id=w.claim.token_id,
        row_id=w.claim.row_id,
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=w.claim.row_payload_json,
        attempt=9,
    )


# The writes that a worker makes for most rows, with its membership or its claim. Not every such write is here: blocked
# rows, claimed children, routing, forks, expansions, output contracts and readiness checks pass the same fence.
_WRITES: dict[str, Callable[[_Writer], object]] = {
    "take a row": lambda w: w.setup.factory.scheduler.claim_ready(member_token=w.member, lease_owner=w.member.worker_id, lease_seconds=30),
    "queue a row": _enqueue,
    "renew a lease": lambda w: w.setup.factory.scheduler.heartbeat_lease(
        member_token=w.member, work_item_id=w.claim.work_item_id, lease_owner=w.member.worker_id, lease_seconds=30
    ),
    "finish a row": lambda w: w.setup.factory.scheduler.mark_terminal(**w.scheduler),
    "fail a row": lambda w: w.setup.factory.scheduler.mark_failed(**w.scheduler),
    "hand a row to a sink": lambda w: w.setup.factory.scheduler.mark_pending_sink(
        **w.scheduler,
        row_payload_json=w.claim.row_payload_json,
        sink_name="out",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
    ),
    "terminal outcome": lambda w: w.setup.data_flow.record_token_outcome(
        TokenRef(token_id=w.claim.token_id, run_id=w.setup.run_id),
        TerminalOutcome.FAILURE,
        TerminalPath.UNROUTED,
        member_token=w.member,
        work_item=w.claim,
        error_hash="0123456789abcdef",
    ),
    "node state begun": lambda w: w.setup.execution.begin_node_state(
        w.claim.token_id, "normalize", 1, {"id": 1}, member_token=w.member, attempt=NodeAttempt(number=1, claim_first=0)
    ),
    "node state completed": lambda w: w.setup.execution.complete_node_state(
        w.state_id,
        NodeStateStatus.COMPLETED,
        member_token=w.member,
        output_data={"id": 1},
        duration_ms=1.0,
        success_reason={"action": "passthrough"},
    ),
    "call index": lambda w: w.setup.execution.allocate_call_index(w.state_id, member_token=w.member, work_item=w.claim),
    "call": _record_call,
    "transform error": lambda w: w.setup.data_flow.record_transform_error(
        TokenRef(token_id=w.claim.token_id, run_id=w.setup.run_id),
        "normalize",
        {"id": 1},
        {"reason": "deliberate_failure"},
        "discard",
        member_token=w.member,
        work_item=w.claim,
    ),
    "empty expansion": lambda w: w.setup.data_flow.record_empty_expansion(
        TokenRef(token_id=w.claim.token_id, run_id=w.setup.run_id), member_token=w.member
    ),
}


def _writer(*, leader: bool = False, db: LandscapeDB | None = None, worker_id: str = "peer") -> _Writer:
    setup, member, claim, _ = _claim(leader=leader, db=db, worker_id=worker_id)
    state = setup.execution.begin_node_state(claim.token_id, "normalize", 1, {"id": 1}, member_token=member)
    return _Writer(setup, member, claim, state.state_id)


@pytest.mark.parametrize("write", _WRITES)
def test_a_living_worker_can_make_each_of_the_writes(write: str) -> None:
    """The control for the refusals below: the same call is accepted from a worker of the run."""
    writer = _writer()
    if write == "take a row":
        assert _enqueue(writer)
    before, refusals = _contents(writer.setup.db), _refusals(writer.setup.db)
    result = _WRITES[write](writer)
    assert _refusals(writer.setup.db) == refusals
    if write == "call index":  # It reserves the number in memory and stores nothing.
        assert result == 0
    else:
        assert _contents(writer.setup.db) != before


@pytest.mark.parametrize("row", ["still leased", "taken back", "failed by the worker and taken back"])
@pytest.mark.parametrize("how", _LEFT)
@pytest.mark.parametrize("write", _WRITES)
def test_a_worker_that_left_can_make_none_of_them(write: str, how: str, row: str) -> None:
    writer = _writer()
    if write == "take a row":
        assert _enqueue(writer)
    scheduler, seat = writer.setup.factory.scheduler, writer.setup.coordination_token
    if row.startswith("failed"):
        scheduler.mark_failed(**writer.scheduler)
    _leave(writer.setup, writer.member, how)
    if row == "taken back":
        assert scheduler.recover_expired_leases(coordination_token=seat) == 1
    elif row.startswith("failed"):
        assert scheduler.leases.requeue_undecided_failed_work(coordination_token=seat, of_departed_workers=True) == 1
    before, refusals = _contents(writer.setup.db), _refusals(writer.setup.db)
    with pytest.raises(RunMembershipLostError):
        _WRITES[write](writer)
    assert _contents(writer.setup.db) == before
    assert _refusals(writer.setup.db) > refusals


@pytest.mark.parametrize("how", _LEFT)
def test_a_worker_that_left_cannot_renew_its_heartbeat(how: str) -> None:
    writer = _writer()
    _leave(writer.setup, writer.member, how)
    before = _contents(writer.setup.db)
    beat = writer.setup.factory.run_coordination.worker_heartbeat(member_token=writer.member, window_seconds=60.0)
    assert beat == WorkerMembershipLost(member_token=writer.member)
    assert _contents(writer.setup.db) == before


def test_a_leader_that_gave_its_seat_back_can_write_with_neither_of_its_tokens() -> None:
    writer = _writer(leader=True)
    seat, scheduler = writer.setup.coordination_token, writer.setup.factory.scheduler
    writer.setup.factory.run_coordination.release_seat(token=seat)
    before = _contents(writer.setup.db)
    for write in _WRITES.values():
        with pytest.raises(RunMembershipLostError):
            write(writer)
    with pytest.raises(RunLeadershipLostError):
        scheduler.claim_pending_sink(coordination_token=seat, lease_owner=seat.worker_id, lease_seconds=30)
    with pytest.raises(RunLeadershipLostError):
        scheduler.recover_expired_leases(coordination_token=seat)
    assert _contents(writer.setup.db) == before


def test_a_call_that_returns_after_the_stop_is_recorded_once_for_the_next_attempt() -> None:
    """A stop does not wait for a call in another thread. Its result comes when the row has a new claim."""
    writer = _writer(leader=True)
    setup, scheduler = writer.setup, writer.setup.factory.scheduler
    setup.factory.run_coordination.release_seat(token=setup.coordination_token)
    second = _take_over(setup)
    assert scheduler.recover_expired_leases(coordination_token=second) == 1
    claim = scheduler.claim_ready(member_token=second.membership, lease_owner=second.worker_id, lease_seconds=30)
    assert claim is not None and claim.attempt == writer.claim.attempt + 1
    state = setup.execution.begin_node_state(
        claim.token_id, "normalize", 1, {"id": 1}, member_token=second.membership, attempt=NodeAttempt.begins_claim(1)
    )
    successor = _Writer(setup, second.membership, claim, state.state_id)

    refusals = _refusals(setup.db)
    with pytest.raises(RunMembershipLostError):
        _record_call(writer)
    # The refused write, and the record of the call that was made and may have been charged.
    assert _refusals(setup.db) == refusals + 2
    _record_call(successor)
    _WRITES["terminal outcome"](successor)
    with pytest.raises(RunMembershipLostError):
        _WRITES["terminal outcome"](writer)
    with setup.db.connection() as conn:
        assert conn.execute(select(calls_table.c.state_id)).scalars().all() == [state.state_id]
        assert conn.execute(select(token_outcomes_table.c.token_id)).scalars().all() == [claim.token_id]


def _add_departed_workers(setup: RecorderSetup, count: int) -> None:
    with setup.db.write_connection() as conn:
        registered = conn.execute(select(run_workers_table.c.registered_at)).scalars().first()
        conn.execute(
            insert(run_workers_table),
            [
                {
                    "worker_id": f"worker-that-left-{number}",
                    "run_id": setup.run_id,
                    "role": "follower",
                    "status": "departed",
                    "registered_at": registered,
                    "heartbeat_expires_at": registered,
                    "departed_at": registered,
                }
                for number in range(count)
            ],
        )


def test_a_sweep_costs_the_same_however_many_rows_the_leader_holds() -> None:
    """A sweep runs before every claim of a waiting row, so it must not read the rows claimed before it."""
    steps = []
    for count in (40, 400):
        setup = make_recorder_with_run()
        seed_waiting_items(setup, count=count, status=TokenWorkStatus.PENDING_SINK)
        _add_departed_workers(setup, 3)
        claim = claimer(setup, TokenWorkStatus.PENDING_SINK)
        for _ in range(count):
            assert claim() is not None
        recover = setup.factory.scheduler.recover_expired_leases
        steps.append(sqlite_steps(setup.db.engine, lambda recover=recover, seat=setup.coordination_token: recover(coordination_token=seat)))
    assert steps[1] <= steps[0] * 1.1, steps


def holder_plan(setup: RecorderSetup, explain: str) -> str:
    """The plan of the statement with which a sweep finds the holders that left."""
    sent: list[tuple[str, object]] = []

    def capture(_conn: object, _cursor: object, statement: str, parameters: object, _context: object, _many: bool) -> None:
        if "EXISTS" in statement and "ORDER BY run_workers.worker_id" in statement:
            sent.append((statement, parameters))

    event.listen(setup.db.engine, "before_cursor_execute", capture)
    try:
        setup.factory.scheduler.recover_expired_leases(coordination_token=setup.coordination_token)
    finally:
        event.remove(setup.db.engine, "before_cursor_execute", capture)
    statement, parameters = sent[-1]
    with setup.db.engine.connect() as conn:
        return "\n".join(" ".join(map(str, row)) for row in conn.exec_driver_sql(f"{explain} {statement}", parameters))


def test_the_holders_that_left_are_found_through_the_indexes() -> None:
    setup = make_recorder_with_run()
    seed_waiting_items(setup, count=40, status=TokenWorkStatus.PENDING_SINK)
    plan = holder_plan(setup, "EXPLAIN QUERY PLAN")
    assert "ix_run_workers_liveness (run_id=? AND status=?)" in plan, plan
    assert "ix_token_work_items_recovery (run_id=? AND status=? AND lease_owner=?)" in plan, plan
    assert "SCAN" not in plan, plan
