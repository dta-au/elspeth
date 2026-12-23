"""The measure of the work a run still owes, read from the journal.

``tests/testcontainer/core/test_remaining_work_postgres.py`` runs the scenarios
on PostgreSQL as well.
"""

from __future__ import annotations

from sqlalchemy import event

from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.scheduler import RemainingWork, TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB
from tests.fixtures.landscape import expire_leader_seat, expire_lease, make_recorder_with_run
from tests.helpers.claim_queue import claimer, seed_waiting_items
from tests.unit.engine.test_follower_result_events import _claim


def scenario_the_work_of_a_run_is_measured_in_one_statement(*, db: LandscapeDB | None = None) -> None:
    """One statement sees one state, whatever a peer commits meanwhile."""
    setup = make_recorder_with_run(db=db)
    leader, scheduler = setup.coordination_token, setup.factory.scheduler
    sent: list[str] = []

    def measure(caller: str) -> RemainingWork:
        def capture(_conn: object, _cursor: object, statement: str, _parameters: object, _context: object, _many: bool) -> None:
            sent.append(statement)

        event.listen(setup.db.engine, "before_cursor_execute", capture)
        try:
            return scheduler.reads.remaining_work(run_id=setup.run_id, caller_owner=caller)
        finally:
            event.remove(setup.db.engine, "before_cursor_execute", capture)

    assert measure("a peer") == RemainingWork(rows_entered=0, by_position={}, sink_handoffs=0, peer_leases=0)
    assert len([statement for statement in sent if "token_work_items" in statement]) == 1

    seed_waiting_items(setup, count=16, status=TokenWorkStatus.READY)
    waiting = {(1, False): (8, 0), (2, False): (8, 0)}
    assert measure("a peer") == RemainingWork(rows_entered=2, by_position=waiting, sink_handoffs=0, peer_leases=0)

    claim = claimer(setup, TokenWorkStatus.READY)
    item = claim()
    assert item is not None
    assert measure("a peer") == RemainingWork(rows_entered=2, by_position=waiting, sink_handoffs=0, peer_leases=1)
    assert measure(leader.worker_id) == RemainingWork(rows_entered=2, by_position=waiting, sink_handoffs=0, peer_leases=0)

    while item is not None:
        scheduler.mark_terminal(work_item_id=item.work_item_id, expected_lease_owner=leader.worker_id, member_token=leader.membership)
        item = claim()
    assert measure("a peer") == RemainingWork(rows_entered=2, by_position={}, sink_handoffs=0, peer_leases=0)


def scenario_a_dead_peers_sink_leases_are_handoffs_until_they_are_taken_back(*, db: LandscapeDB | None = None) -> None:
    """Taking them back is progress by itself, and another run in the store counts for nothing."""
    setup = make_recorder_with_run(db=db)
    _claim(db=setup.db)
    seed_waiting_items(setup, count=8, status=TokenWorkStatus.PENDING_SINK)
    claim = claimer(setup, TokenWorkStatus.PENDING_SINK)
    for _ in range(3):
        held = claim()
        assert held is not None
        expire_lease(setup.db.engine, held.work_item_id)
    expire_leader_seat(setup.db, setup.run_id)
    seat = setup.factory.run_coordination.acquire_run_leadership(
        run_id=setup.run_id, worker_id=mint_worker_id(setup.run_id), window_seconds=60.0, entry_point="resume"
    )
    scheduler = setup.factory.scheduler

    def measure() -> RemainingWork:
        return scheduler.reads.remaining_work(run_id=setup.run_id, caller_owner=seat.worker_id)

    before = measure()
    assert before == RemainingWork(rows_entered=1, by_position={}, sink_handoffs=8, peer_leases=3)
    assert scheduler.recover_expired_leases(coordination_token=seat) == 3
    taken_back = measure()
    assert taken_back == RemainingWork(rows_entered=1, by_position={}, sink_handoffs=8, peer_leases=0)
    assert taken_back.advanced_since(before)
    assert scheduler.claim_pending_sink(coordination_token=seat, lease_owner=seat.worker_id, lease_seconds=300) is not None
    recovered = measure()
    assert recovered == RemainingWork(rows_entered=1, by_position={}, sink_handoffs=7, peer_leases=0)
    assert recovered.advanced_since(taken_back)


def test_a_dead_peers_sink_leases_are_handoffs_until_they_are_taken_back() -> None:
    scenario_a_dead_peers_sink_leases_are_handoffs_until_they_are_taken_back()


def test_the_work_of_a_run_is_measured_in_one_statement() -> None:
    scenario_the_work_of_a_run_is_measured_in_one_statement()
