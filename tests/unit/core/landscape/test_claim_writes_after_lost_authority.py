"""A worker that lost its authority writes nothing, and a worker that has it proves it first.

Covers the writes that carry group losses or give a failed item back: the
outcome with the losses that commit with it, the close of a claim that marks
those losses adopted, and the requeue at resume. The recorded statements show
the order; the contents of every table show that a refusal left nothing.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import event, select

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import WorkerMembershipToken, mint_worker_id
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError, RunMembershipLostError, SchedulerLeaseLostError
from elspeth.contracts.scheduler import GroupLossSpec, TokenWorkItem
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import group_losses_table, metadata, run_coordination_events_table
from tests.fixtures.landscape import RecorderSetup, expire_leader_seat, expire_lease, expire_worker, leader_coordination_token
from tests.unit.engine.test_follower_result_events import _claim, _claim_again, _fail, _reclaim

MEMBERSHIP = "UPDATE run_workers"
LEADERSHIP = "UPDATE run_coordination"
ITEM = "UPDATE token_work_items"
LOSSES_ADOPTED = "UPDATE group_losses"
LOSSES_ADDED = "INSERT group_losses"
OUTCOME = "INSERT token_outcomes"
EVENT = "INSERT scheduler_events"
REFUSAL = "INSERT run_coordination_events"

LOST = ("recovered", "claimed-again", "evicted", "seat-taken-over")
CLOSES = ("mark_failed", "mark_terminal")


@contextmanager
def _recorded_writes(db: LandscapeDB) -> Iterator[list[str]]:
    """The writes the database receives, in order, each as its verb and table."""
    writes: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, _parameters: Any, _context: Any, _many: bool) -> None:
        words = statement.split()
        verb = words[0].upper()
        if verb == "INSERT":
            writes.append(f"INSERT {words[2].strip('(')}")
        elif verb == "UPDATE":
            writes.append(f"UPDATE {words[1]}")
        elif verb not in {"SELECT", "WITH", "BEGIN", "PRAGMA", "SET"}:
            writes.append(statement)

    event.listen(db.engine, "before_cursor_execute", record)
    try:
        yield writes
    finally:
        event.remove(db.engine, "before_cursor_execute", record)


def _contents(db: LandscapeDB) -> dict[str, list[str]]:
    """Every table but the journal of refusals, which a refused write is meant to extend."""
    with db.connection() as conn:
        return {
            table.name: sorted(repr(tuple(row)) for row in conn.execute(select(table)))
            for table in metadata.tables.values()
            if table is not run_coordination_events_table
        }


def _refusals(db: LandscapeDB) -> int:
    events = run_coordination_events_table.c
    with db.connection() as conn:
        return len(conn.execute(select(events.seq).where(events.event_type == "fence_refusal")).all())


def _losses(claim: TokenWorkItem) -> tuple[GroupLossSpec, ...]:
    """Five losses of one token; the closers of the first two were told when the outcome was written."""
    return tuple(
        GroupLossSpec(
            closer_name="merge",
            group_id=f"group-{number}",
            member_key="a",
            token_id=claim.token_id,
            reason="unrouted",
            applied_in_memory_epoch=1 if number < 2 else None,
        )
        for number in range(5)
    )


def _write_outcome(setup: RecorderSetup, member: WorkerMembershipToken, claim: TokenWorkItem) -> None:
    setup.data_flow.record_token_outcome(
        TokenRef(token_id=claim.token_id, run_id=setup.run_id),
        TerminalOutcome.FAILURE,
        TerminalPath.UNROUTED,
        member_token=member,
        work_item=claim,
        error_hash="0123456789abcdef",
        group_losses=_losses(claim),
    )


def _losses_at_close(claim: TokenWorkItem) -> tuple[GroupLossSpec, ...]:
    """The five committed losses, all but the last told by now, and one that no outcome carried."""
    committed = tuple(
        replace(spec, committed_with_outcome=True, applied_in_memory_epoch=7 if number < 4 else None)
        for number, spec in enumerate(_losses(claim))
    )
    return (*committed, replace(committed[0], group_id="group-new", committed_with_outcome=False))


def _close(setup: RecorderSetup, member: WorkerMembershipToken, claim: TokenWorkItem, verb: str) -> None:
    scheduler = setup.factory.scheduler
    write = scheduler.mark_failed if verb == "mark_failed" else scheduler.mark_terminal
    write(
        member_token=member,
        work_item_id=claim.work_item_id,
        expected_lease_owner=member.worker_id,
        group_losses=_losses_at_close(claim),
    )


def _adopted(db: LandscapeDB) -> list[int | None]:
    ledger = group_losses_table.c
    with db.connection() as conn:
        return list(conn.execute(select(ledger.adopted_epoch).order_by(ledger.group_id)).scalars())


def _take_the_seat_over(setup: RecorderSetup) -> None:
    expire_leader_seat(setup.db, setup.run_id)
    setup.factory.run_coordination.acquire_run_leadership(
        run_id=setup.run_id, worker_id=mint_worker_id(setup.run_id), window_seconds=60.0, entry_point="resume"
    )


def _lose(setup: RecorderSetup, member: WorkerMembershipToken, claim: TokenWorkItem, how: str) -> None:
    seat = leader_coordination_token(setup.factory, setup.run_id)
    if how == "claimed-again":
        _reclaim(setup, member, claim)
    elif how == "recovered":
        expire_lease(setup.db.engine, claim.work_item_id, seconds_ago=10_000)
        assert setup.factory.scheduler.recover_expired_leases(coordination_token=seat, stall_budget_seconds=0) == 1
    elif how == "evicted":
        # The item still names this worker as its owner: only its membership is gone.
        expire_lease(setup.db.engine, claim.work_item_id, seconds_ago=10_000)
        expire_worker(setup.db.engine, member.worker_id, seconds_ago=10_000)
        assert setup.factory.run_coordination.evict_worker(
            token=seat, target_worker_id=member.worker_id, grace_seconds=0, window_seconds=60.0
        )
    else:
        _take_the_seat_over(setup)


def scenario_lost_claim_writes_nothing(write: str, how: str, *, db: LandscapeDB | None = None) -> None:
    setup, member, claim, _ = _claim(db=db, leader=how == "seat-taken-over")
    if write != "outcome":
        _write_outcome(setup, member, claim)
        assert _adopted(setup.db) == [1, 1, None, None, None]
    _lose(setup, member, claim, how)
    before, refusals = _contents(setup.db), _refusals(setup.db)
    lost_item = how in {"recovered", "claimed-again"}
    with _recorded_writes(setup.db) as writes, pytest.raises(SchedulerLeaseLostError if lost_item else RunMembershipLostError):
        if write == "outcome":
            _write_outcome(setup, member, claim)
        else:
            _close(setup, member, claim, write)
    assert writes == ([MEMBERSHIP, ITEM] if lost_item else [MEMBERSHIP, REFUSAL])
    assert _contents(setup.db) == before
    assert _refusals(setup.db) == refusals + (not lost_item)


def scenario_held_claim_is_proven_before_its_writes(write: str, *, leader: bool, db: LandscapeDB | None = None) -> None:
    setup, member, claim, _ = _claim(db=db, leader=leader)
    with _recorded_writes(setup.db) as writes:
        _write_outcome(setup, member, claim)
    assert writes == [MEMBERSHIP, ITEM, LOSSES_ADDED, OUTCOME]
    with _recorded_writes(setup.db) as writes:
        _close(setup, member, claim, write)
    assert writes == [MEMBERSHIP, ITEM, EVENT, LOSSES_ADOPTED, LOSSES_ADDED]
    # An earlier adoption stands, and a loss whose closer was not told stays open for replay.
    assert _adopted(setup.db) == [1, 1, 7, 7, None, 7]


def scenario_one_missing_loss_refuses_the_close(missing: int, *, db: LandscapeDB | None = None) -> None:
    """One statement marks all told losses, so its row count must show that a single one is absent."""
    setup, member, claim, _ = _claim(db=db)
    _write_outcome(setup, member, claim)
    ledger = group_losses_table
    with setup.db.write_connection() as conn:
        assert conn.execute(ledger.delete().where(ledger.c.group_id == f"group-{missing}")).rowcount == 1
    before = _contents(setup.db)
    told = tuple(replace(spec, committed_with_outcome=True, applied_in_memory_epoch=7) for spec in _losses(claim))
    with pytest.raises(AuditIntegrityError, match=r"the ledger does not hold it .*: 4 of 5 found"):
        setup.factory.scheduler.mark_failed(
            member_token=member, work_item_id=claim.work_item_id, expected_lease_owner=member.worker_id, group_losses=told
        )
    assert _contents(setup.db) == before


def scenario_requeue_needs_the_seat(taken_over: bool, *, db: LandscapeDB | None = None) -> None:
    setup, member, claim, _ = _claim(db=db)
    _fail(setup, member, claim)
    seat = leader_coordination_token(setup.factory, setup.run_id)
    leases = setup.factory.scheduler.leases
    if taken_over:
        _take_the_seat_over(setup)
        before, refusals = _contents(setup.db), _refusals(setup.db)
        with _recorded_writes(setup.db) as writes, pytest.raises(RunLeadershipLostError):
            leases.requeue_undecided_failed_work(coordination_token=seat)
        assert writes == [LEADERSHIP, REFUSAL]
        assert _contents(setup.db) == before
        assert _refusals(setup.db) == refusals + 1
        return
    with _recorded_writes(setup.db) as writes:
        assert leases.requeue_undecided_failed_work(coordination_token=seat) == 1
    assert writes[0] == LEADERSHIP
    assert set(writes[1:]) == {LEADERSHIP, ITEM, EVENT}
    assert _claim_again(setup, member).attempt == claim.attempt + 1


@pytest.mark.parametrize("how", LOST)
@pytest.mark.parametrize("write", ["outcome", *CLOSES])
def test_a_worker_that_lost_its_claim_writes_nothing(write: str, how: str) -> None:
    scenario_lost_claim_writes_nothing(write, how)


@pytest.mark.parametrize("leader", [False, True], ids=["follower", "leader"])
@pytest.mark.parametrize("write", CLOSES)
def test_a_claim_is_proven_before_its_outcome_and_losses_are_written(write: str, leader: bool) -> None:
    scenario_held_claim_is_proven_before_its_writes(write, leader=leader)


@pytest.mark.parametrize("missing", [0, 2, 4])
def test_a_close_is_refused_when_one_of_its_committed_losses_is_missing(missing: int) -> None:
    scenario_one_missing_loss_refuses_the_close(missing)


@pytest.mark.parametrize("taken_over", [False, True], ids=["seat-held", "seat-taken-over"])
def test_failed_work_is_given_back_only_by_the_worker_that_holds_the_seat(taken_over: bool) -> None:
    scenario_requeue_needs_the_seat(taken_over)
