"""Follower facts travel atomically with the owned disposition event."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import and_, select

from elspeth.contracts import RowResult, TokenInfo
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError, SchedulerLeaseLostError
from elspeth.contracts.scheduler import FINISHED_IN_CLAIM_PAIRS, BarrierEmission, FollowerResultFact, TokenWorkItem
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import group_losses_table, scheduler_events_table, token_outcomes_table, token_work_items_table
from elspeth.engine.scheduler_drain import follower_result_fact
from tests.fixtures.landscape import RecorderSetup, expire_lease, leader_coordination_token, make_recorder_with_run, register_test_node
from tests.unit.core.landscape.test_scheduler_repository_group_losses import _capture_sqlite_reads, _replay_sqlite_read


def _claim(
    *, leader: bool = False, db: LandscapeDB | None = None, worker_id: str = "peer"
) -> tuple[RecorderSetup, WorkerMembershipToken, TokenWorkItem, TokenInfo]:
    setup = make_recorder_with_run(db=db)
    register_test_node(setup.data_flow, setup.run_id, "normalize")
    run = setup.run_lifecycle.get_run(setup.run_id)
    assert run is not None
    seat = leader_coordination_token(setup.factory, setup.run_id)
    member = (
        seat.membership
        if leader
        else setup.factory.run_coordination.admit_follower(
            run_id=setup.run_id, worker_id=worker_id, config_hash=run.config_hash, window_seconds=80
        )
    )
    row, token = setup.data_flow.create_row_with_token(
        coordination_token=seat, source_node_id=setup.source_node_id, row_index=0, source_row_index=0, ingest_sequence=0, data={"id": 1}
    )
    data = PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    scheduler = setup.factory.scheduler
    scheduler.enqueue_ready(
        member_token=seat.membership,
        token_id=token.token_id,
        row_id=row.row_id,
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=scheduler.serialize_row_payload(data),
    )
    claimed = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=30)
    assert claimed is not None
    return setup, member, claimed, TokenInfo(row_id=row.row_id, token_id=token.token_id, row_data=data)


def _events(setup: RecorderSetup) -> list[tuple[str, str, dict[str, str]]]:
    e = scheduler_events_table.c
    with setup.db.connection() as conn:
        rows = conn.execute(select(e.work_item_id, e.event_type, e.context_json).order_by(e.seq))
        return [(item, kind, json.loads(raw)) for item, kind, raw in rows]


@pytest.mark.parametrize(
    ("outcome", "path"),
    [
        (TerminalOutcome.SUCCESS, TerminalPath.GATE_DISCARDED),
        (TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED),
        (TerminalOutcome.FAILURE, TerminalPath.UNROUTED),
        (TerminalOutcome.FAILURE, TerminalPath.GATE_ERROR_DISCARDED),
        (TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE),
        (TerminalOutcome.TRANSIENT, TerminalPath.FORK_PARENT),
        (TerminalOutcome.TRANSIENT, TerminalPath.EXPAND_PARENT),
    ],
)
def test_follower_fact_records_only_the_returned_pair(outcome: TerminalOutcome, path: TerminalPath) -> None:
    setup, member, claimed, token = _claim()
    result = RowResult(token=token, final_data=token.row_data, outcome=outcome, path=path)
    fact = follower_result_fact(result, claimed)
    assert fact == FollowerResultFact(outcome, path)
    scheduler = setup.factory.scheduler
    failed = outcome is TerminalOutcome.FAILURE
    write = scheduler.mark_failed if failed else scheduler.mark_terminal
    write(member_token=member, work_item_id=claimed.work_item_id, expected_lease_owner=member.worker_id, follower_result=fact)
    assert _events(setup)[-1] == (
        claimed.work_item_id,
        "mark_failed" if failed else "mark_terminal",
        {"follower_outcome": outcome.value, "follower_path": path.value},
    )


def _child_emission(setup: RecorderSetup, claimed: TokenWorkItem) -> BarrierEmission:
    row, token = setup.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        source_node_id=setup.source_node_id,
        row_index=1,
        source_row_index=1,
        ingest_sequence=1,
        data={"id": 2},
    )
    return BarrierEmission(
        token_id=token.token_id,
        row_id=row.row_id,
        node_id="normalize",
        step_index=1,
        ingest_sequence=1,
        row_payload_json=claimed.row_payload_json,
    )


@pytest.mark.parametrize("failed", [True, False])
def test_parent_fact_does_not_propagate_to_ready_children(failed: bool) -> None:
    setup, member, claimed, _ = _claim()
    scheduler = setup.factory.scheduler
    emission = _child_emission(setup, claimed)
    write = scheduler.mark_failed_with_ready_children if failed else scheduler.mark_terminal_with_ready_children
    fact = (
        FollowerResultFact(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)
        if failed
        else FollowerResultFact(TerminalOutcome.TRANSIENT, TerminalPath.FORK_PARENT)
    )
    _, children = write(
        member_token=member,
        work_item_id=claimed.work_item_id,
        expected_lease_owner=member.worker_id,
        emitted_ready=(emission,),
        follower_result=fact,
    )
    assert _events(setup)[-2:] == [
        (children[0].work_item_id, "enqueue", {}),
        (claimed.work_item_id, "mark_failed" if failed else "mark_terminal", fact.event_context()),
    ]


def test_rejected_parent_fact_rolls_back_child_work_and_events() -> None:
    setup, member, claimed, _ = _claim(leader=True)
    before = _events(setup)
    emission = _child_emission(setup, claimed)
    with pytest.raises(AuditIntegrityError, match="affected 0 rows"):
        setup.factory.scheduler.mark_terminal_with_ready_children(
            member_token=member,
            work_item_id=claimed.work_item_id,
            expected_lease_owner=member.worker_id,
            emitted_ready=(emission,),
            follower_result=FollowerResultFact(TerminalOutcome.TRANSIENT, TerminalPath.FORK_PARENT),
        )
    assert _events(setup) == before
    work = token_work_items_table.c
    with setup.db.connection() as conn:
        assert conn.execute(select(work.work_item_id, work.status)).one() == (claimed.work_item_id, "leased")


@pytest.mark.parametrize("leader", [True, False])
def test_no_live_fact_for_processing_exception_or_leader(leader: bool) -> None:
    setup, member, claimed, _ = _claim(leader=leader)
    setup.factory.scheduler.mark_failed(member_token=member, work_item_id=claimed.work_item_id, expected_lease_owner=member.worker_id)
    assert _events(setup)[-1] == (claimed.work_item_id, "mark_failed", {})
    assert tuple(setup.factory.scheduler.reads.follower_results(run_id=setup.run_id)) == ()


def test_follower_proof_does_not_rescan_the_rest_of_a_token_for_each_retry() -> None:
    def measure(count: int) -> int:
        setup, member, claim, token = _claim()
        scheduler = setup.factory.scheduler
        seat = leader_coordination_token(setup.factory, setup.run_id)
        for _ in range(count):
            scheduler.mark_failed(member_token=member, work_item_id=claim.work_item_id, expected_lease_owner=member.worker_id)
            assert scheduler.leases.requeue_undecided_failed_work(coordination_token=seat) == 1
            retry = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=30)
            assert retry is not None and retry.attempt == claim.attempt + 1
            claim = retry

        fact = FollowerResultFact(TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED)
        setup.data_flow.record_token_outcome(
            TokenRef(token_id=token.token_id, run_id=setup.run_id), fact.outcome, fact.path, member_token=member, work_item=claim
        )
        scheduler.mark_terminal(
            member_token=member, work_item_id=claim.work_item_id, expected_lease_owner=member.worker_id, follower_result=fact
        )
        with _capture_sqlite_reads(setup.db) as reads:
            assert tuple(scheduler.reads.follower_results(run_id=setup.run_id)) == (fact,)
        with setup.db.connection() as conn:
            [proof] = reads
            driver = conn.connection.driver_connection
            assert isinstance(driver, sqlite3.Connection)
            rows, steps = _replay_sqlite_read(driver, proof)
        assert len(rows) == count + 1
        return steps

    small, large = measure(8), measure(64)
    assert large <= 2 * 8 * small, (small, large)


@pytest.mark.parametrize("defect", [None, "missing", "predecessor", "successor", "attempt", "owner", "duplicate"])
def test_follower_exception_superseded_only_by_proven_resume_requeue(defect: str | None) -> None:
    setup, member, claimed, token = _claim()
    scheduler = setup.factory.scheduler
    scheduler.mark_failed(member_token=member, work_item_id=claimed.work_item_id, expected_lease_owner=member.worker_id)
    seat = leader_coordination_token(setup.factory, setup.run_id)
    assert scheduler.leases.requeue_undecided_failed_work(coordination_token=seat) == 1
    retry = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=30)
    assert retry is not None and retry.attempt == claimed.attempt + 1
    fact = FollowerResultFact(TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED)
    setup.data_flow.record_token_outcome(
        TokenRef(token_id=token.token_id, run_id=setup.run_id), fact.outcome, fact.path, member_token=member, work_item=retry
    )
    scheduler.mark_terminal(
        member_token=member, work_item_id=retry.work_item_id, expected_lease_owner=member.worker_id, follower_result=fact
    )
    if defect is None:
        assert tuple(scheduler.reads.follower_results(run_id=setup.run_id)) == (fact,)
        return
    events = scheduler_events_table
    rotation = events.c.event_type == "resume_requeue_failed"
    with setup.db.write_connection() as conn:
        if defect == "missing":
            assert conn.execute(events.delete().where(rotation)).rowcount == 1
        elif defect == "duplicate":
            image = dict(conn.execute(select(events).where(rotation)).mappings().one())
            del image["seq"]
            conn.execute(events.insert().values(**image))
        else:
            mutations: dict[str, dict[str, object]] = {
                "predecessor": {"context_json": '{"previous_work_item_id":"other"}'},
                "successor": {"work_item_id": "other"},
                "attempt": {"to_attempt": claimed.attempt},
                "owner": {"caller_owner": member.worker_id},
            }
            assert conn.execute(events.update().where(rotation).values(**mutations[defect])).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="follower"):
        tuple(scheduler.reads.follower_results(run_id=setup.run_id))


@pytest.mark.parametrize("leader", [False, True])
def test_live_follower_results_only_count_owned_dispositions(leader: bool) -> None:
    setup, member, claimed, token = _claim(leader=leader)
    fact = FollowerResultFact(TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED)
    setup.data_flow.record_token_outcome(
        TokenRef(token_id=token.token_id, run_id=setup.run_id), fact.outcome, fact.path, member_token=member, work_item=claimed
    )
    scheduler = setup.factory.scheduler
    scheduler.mark_terminal(
        member_token=member,
        work_item_id=claimed.work_item_id,
        expected_lease_owner=member.worker_id,
        follower_result=None if leader else fact,
    )
    assert tuple(scheduler.reads.follower_results(run_id=setup.run_id)) == (() if leader else (fact,))
    assert tuple(scheduler.reads.follower_results(run_id="other")) == ()


@pytest.mark.parametrize(
    "defect", ["missing", "extra", "malformed", "wrong_path", "foreign", "attempt", "duplicate", "claim", "claim_token", "decision"]
)
def test_follower_results_refuse_inconsistent_disposition_evidence(defect: str) -> None:
    setup, member, claimed, token = _claim()
    fact = FollowerResultFact(TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED)
    if defect != "decision":
        setup.data_flow.record_token_outcome(
            TokenRef(token_id=token.token_id, run_id=setup.run_id), fact.outcome, fact.path, member_token=member, work_item=claimed
        )
    scheduler = setup.factory.scheduler
    scheduler.mark_terminal(
        member_token=member, work_item_id=claimed.work_item_id, expected_lease_owner=member.worker_id, follower_result=fact
    )
    events = scheduler_events_table
    disposition = events.c.event_type == "mark_terminal"
    if defect == "claim_token":
        _, other = setup.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(setup.factory, setup.run_id),
            source_node_id=setup.source_node_id,
            row_index=1,
            source_row_index=1,
            ingest_sequence=1,
            data={"id": 2},
        )
        with setup.db.write_connection() as conn:
            assert conn.execute(events.update().where(events.c.event_type == "claim_ready").values(token_id=other.token_id)).rowcount == 1
    elif defect != "decision":
        with setup.db.write_connection() as conn:
            if defect == "duplicate":
                image = dict(conn.execute(select(events).where(disposition)).mappings().one())
                del image["seq"]
                conn.execute(events.insert().values(**image))
            elif defect == "claim":
                assert conn.execute(events.delete().where(events.c.event_type == "claim_ready")).rowcount == 1
            else:
                mutations: dict[str, dict[str, object]] = {
                    "missing": {"context_json": "{}"},
                    "extra": {"context_json": json.dumps({**fact.event_context(), "extra": True})},
                    "malformed": {"context_json": "[]"},
                    "wrong_path": {"context_json": '{"follower_outcome":"success","follower_path":"gate_discarded"}'},
                    "foreign": {"caller_owner": "unknown"},
                    "attempt": {"to_attempt": claimed.attempt + 1},
                }
                assert conn.execute(events.update().where(disposition).values(**mutations[defect])).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="follower"):
        tuple(scheduler.reads.follower_results(run_id=setup.run_id))


_DROPPED = FollowerResultFact(TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED)


def _finish(setup: RecorderSetup, member: WorkerMembershipToken, claim: TokenWorkItem, fact: FollowerResultFact = _DROPPED) -> None:
    setup.data_flow.record_token_outcome(
        TokenRef(token_id=claim.token_id, run_id=setup.run_id),
        fact.outcome,
        fact.path,
        member_token=member,
        work_item=claim,
        error_hash="0123456789abcdef" if fact.outcome is TerminalOutcome.FAILURE else None,
    )


def _fail(setup: RecorderSetup, member: WorkerMembershipToken, claim: TokenWorkItem) -> None:
    """Close a claim as the drain does after an exception: the disposition names no result."""
    setup.factory.scheduler.mark_failed(member_token=member, work_item_id=claim.work_item_id, expected_lease_owner=member.worker_id)


def _claim_again(setup: RecorderSetup, member: WorkerMembershipToken) -> TokenWorkItem:
    claim = setup.factory.scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=30)
    assert claim is not None
    return claim


def _enqueue_elsewhere(setup: RecorderSetup, claim: TokenWorkItem, *, ingest_sequence: int = 0) -> None:
    """Give the claimed token a second work item, at another node."""
    register_test_node(setup.data_flow, setup.run_id, "later")
    setup.factory.scheduler.enqueue_ready(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership,
        token_id=claim.token_id,
        row_id=claim.row_id,
        node_id="later",
        step_index=2,
        ingest_sequence=ingest_sequence,
        row_payload_json=claim.row_payload_json,
    )


def _read(setup: RecorderSetup) -> tuple[FollowerResultFact, ...]:
    return tuple(setup.factory.scheduler.reads.follower_results(run_id=setup.run_id))


@pytest.mark.parametrize(("outcome", "path"), sorted(FINISHED_IN_CLAIM_PAIRS))
@pytest.mark.parametrize("before", ["nothing", "requeue", "barrier-hold"])
def test_an_error_after_the_claim_finished_its_row_counts_the_recorded_outcome(
    before: str, outcome: TerminalOutcome, path: TerminalPath
) -> None:
    """The row is decided although its disposition names no result: the follower stopped in between.

    An earlier claim does not matter if an event shows that the token was still undecided after it.
    """
    setup, member, claim, _ = _claim()
    scheduler = setup.factory.scheduler
    if before == "requeue":
        _fail(setup, member, claim)
        assert (
            scheduler.leases.requeue_undecided_failed_work(coordination_token=leader_coordination_token(setup.factory, setup.run_id)) == 1
        )
        claim = _claim_again(setup, member)
    elif before == "barrier-hold":
        scheduler.mark_blocked(
            member_token=member,
            work_item_id=claim.work_item_id,
            queue_key=None,
            barrier_key="hold",
            row_payload_json=claim.row_payload_json,
            expected_lease_owner=member.worker_id,
        )
        _enqueue_elsewhere(setup, claim)
        claim = _claim_again(setup, member)
    fact = FollowerResultFact(outcome, path)
    _finish(setup, member, claim, fact)
    _fail(setup, member, claim)
    assert _events(setup)[-1] == (claim.work_item_id, "mark_failed", {})
    assert _read(setup) == (fact,)


@pytest.mark.parametrize("later", [False, True], ids=["earlier-claim", "later-claim"])
@pytest.mark.parametrize("leader", [False, True], ids=["another-follower", "leader"])
def test_an_outcome_from_another_work_item_of_the_token_is_refused(later: bool, leader: bool) -> None:
    setup, member, claim, _ = _claim()
    _enqueue_elsewhere(setup, claim)
    if leader:
        other = leader_coordination_token(setup.factory, setup.run_id).membership
    else:
        run = setup.run_lifecycle.get_run(setup.run_id)
        assert run is not None
        other = setup.factory.run_coordination.admit_follower(
            run_id=setup.run_id, worker_id="other", config_hash=run.config_hash, window_seconds=80
        )
    if later:
        _fail(setup, member, claim)
    decided = _claim_again(setup, other)
    assert decided.token_id == claim.token_id and decided.work_item_id != claim.work_item_id
    _finish(setup, other, decided)
    if not later:
        _fail(setup, member, claim)
    with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
        _read(setup)


def test_a_hold_after_the_failed_claim_does_not_prove_that_the_claim_wrote_the_outcome() -> None:
    setup, member, claim, _ = _claim()
    _fail(setup, member, claim)
    _enqueue_elsewhere(setup, claim)
    decided = _claim_again(setup, member)
    _finish(setup, member, decided)
    setup.factory.scheduler.mark_blocked(
        member_token=member,
        work_item_id=decided.work_item_id,
        queue_key=None,
        barrier_key="hold",
        row_payload_json=decided.row_payload_json,
        expected_lease_owner=member.worker_id,
    )
    with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
        _read(setup)


def _reclaim(setup: RecorderSetup, member: WorkerMembershipToken, claim: TokenWorkItem) -> TokenWorkItem:
    """Recover the expired lease of ``claim`` and claim the same item again."""
    expire_lease(setup.db.engine, claim.work_item_id, seconds_ago=10_000)
    seat = leader_coordination_token(setup.factory, setup.run_id)
    assert setup.factory.scheduler.recover_expired_leases(coordination_token=seat, stall_budget_seconds=0) == 1
    again = _claim_again(setup, member)
    assert (again.token_id, again.node_id, again.attempt) == (claim.token_id, claim.node_id, claim.attempt + 1)
    return again


@pytest.mark.parametrize(("recoveries", "written_by"), [(1, 1), (1, 2), (2, 1), (2, 2), (2, 3)])
def test_an_error_on_a_reclaimed_item_counts_its_outcome_once(recoveries: int, written_by: int) -> None:
    """Whichever claim of the item recorded the outcome, the item's last claim is its one disposition."""
    setup, member, claim, _ = _claim()
    for attempt in range(1, recoveries + 2):
        if attempt > 1:
            claim = _reclaim(setup, member, claim)
        if attempt == written_by:
            _finish(setup, member, claim)
    _fail(setup, member, claim)
    assert _read(setup) == (_DROPPED,)


def _add_row(setup: RecorderSetup, index: int, row_payload_json: str) -> str:
    """Queue another row of the run and return its token."""
    seat = leader_coordination_token(setup.factory, setup.run_id)
    row, token = setup.data_flow.create_row_with_token(
        coordination_token=seat,
        source_node_id=setup.source_node_id,
        row_index=index,
        source_row_index=index,
        ingest_sequence=index,
        data={"id": index},
    )
    setup.factory.scheduler.enqueue_ready(
        member_token=seat.membership,
        token_id=token.token_id,
        row_id=row.row_id,
        node_id="normalize",
        step_index=1,
        ingest_sequence=index,
        row_payload_json=row_payload_json,
    )
    return token.token_id


def _hold(setup: RecorderSetup, member: WorkerMembershipToken, claim: TokenWorkItem) -> None:
    setup.factory.scheduler.mark_blocked(
        member_token=member,
        work_item_id=claim.work_item_id,
        queue_key=None,
        barrier_key="hold",
        row_payload_json=claim.row_payload_json,
        expected_lease_owner=member.worker_id,
    )


_NEIGHBOUR_EVENTS = ("hold", "requeue", "recovery")
_NEIGHBOUR_TIMES = ("before-the-claims", "between-the-claims", "after-the-claims")
# What the two claims of the token are, and whether the first one's outcome counts for the second.
_TWO_CLAIMS = {
    "reclaimed-item": True,
    "reclaimed-item-with-an-altered-recovery": False,
    "another-item": False,
}


def scenario_events_of_another_token_prove_nothing(claims: str, event: str, time: str, *, db: LandscapeDB | None = None) -> None:
    """One claim records the outcome and a later claim of the token fails, while another token's events come between.

    Only the token's own events decide whether the outcome counts. Also driven by the PostgreSQL suite.
    """
    setup, member, parked, _ = _claim(db=db)
    scheduler = setup.factory.scheduler
    seat = leader_coordination_token(setup.factory, setup.run_id)
    # The neighbour comes later in the queue than the token, so that its own turn never takes the token's.
    token_id = _add_row(setup, 1, parked.row_payload_json)
    neighbour_id = _add_row(setup, 2, parked.row_payload_json)

    def claim_next(expected: str) -> TokenWorkItem:
        claim = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=3_000)
        assert claim is not None and claim.token_id == expected
        return claim

    def recover(claim: TokenWorkItem) -> None:
        expire_lease(setup.db.engine, claim.work_item_id, seconds_ago=10_000)
        assert scheduler.recover_expired_leases(coordination_token=seat, stall_budget_seconds=0) == 1

    def neighbour_acts(neighbour: TokenWorkItem) -> None:
        if event == "hold":
            _hold(setup, member, neighbour)
        elif event == "requeue":
            _fail(setup, member, neighbour)
            assert scheduler.leases.requeue_undecided_failed_work(coordination_token=seat) == 1
        else:
            recover(neighbour)
            claim_next(neighbour_id)

    first = claim_next(token_id)
    if time == "before-the-claims":
        # Let the token's first claim follow the neighbour's event: give it back undecided and claim it again.
        neighbour = claim_next(neighbour_id)
        neighbour_acts(neighbour)
        _fail(setup, member, first)
        assert scheduler.leases.requeue_undecided_failed_work(coordination_token=seat) == 1
        first = claim_next(token_id)
    else:
        neighbour = claim_next(neighbour_id)
    _finish(setup, member, first)
    if time == "between-the-claims" and event != "recovery":
        neighbour_acts(neighbour)
    if claims == "another-item":
        if time == "between-the-claims" and event == "recovery":
            neighbour_acts(neighbour)
        _enqueue_elsewhere(setup, first, ingest_sequence=1)
    else:
        recover(first)
        if time == "between-the-claims" and event == "recovery":
            expire_lease(setup.db.engine, neighbour.work_item_id, seconds_ago=10_000)
            assert scheduler.recover_expired_leases(coordination_token=seat, stall_budget_seconds=0) == 1
    last = claim_next(token_id)
    if time == "between-the-claims" and event == "recovery" and claims != "another-item":
        claim_next(neighbour_id)
    if time == "after-the-claims":
        neighbour_acts(neighbour)
    _fail(setup, member, last)
    if claims == "reclaimed-item-with-an-altered-recovery":
        e = scheduler_events_table.c
        with setup.db.write_connection() as conn:
            altered = conn.execute(
                scheduler_events_table.update()
                .where(e.token_id == token_id, e.event_type == "recover_expired_lease")
                .values(from_lease_owner="someone-else")
            )
            assert altered.rowcount == 1
    if _TWO_CLAIMS[claims]:
        assert _read(setup) == (_DROPPED,)
    else:
        with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
            _read(setup)


@pytest.mark.parametrize("time", _NEIGHBOUR_TIMES)
@pytest.mark.parametrize("event", _NEIGHBOUR_EVENTS)
@pytest.mark.parametrize("claims", _TWO_CLAIMS)
def test_events_of_another_token_prove_nothing(claims: str, event: str, time: str) -> None:
    scenario_events_of_another_token_prove_nothing(claims, event, time)


def test_the_proof_of_one_item_does_not_read_the_rest_of_the_run() -> None:
    def steps(count: int) -> int:
        setup, member, first, _ = _claim()
        for index in range(1, 2 * count):
            _add_row(setup, index, first.row_payload_json)
        claims = [first, *(_claim_again(setup, member) for _ in range(1, 2 * count))]
        for held in claims[1::2]:
            _hold(setup, member, held)
        for claim in claims[0::2]:
            _finish(setup, member, claim)
            _fail(setup, member, claim)
        with _capture_sqlite_reads(setup.db) as reads:
            assert _read(setup) == (_DROPPED,) * count
        with setup.db.connection() as conn:
            [proof] = reads
            driver = conn.connection.driver_connection
            assert isinstance(driver, sqlite3.Connection)
            rows, measured = _replay_sqlite_read(driver, proof)
        assert len(rows) == count
        return measured

    small, large = steps(10), steps(80)
    assert large <= 8 * small * 1.25, (small, large)


def scenario_many_items_end_on_an_error(count: int, *, db: LandscapeDB | None = None) -> None:
    """Three kinds of failed item, in turn. Also driven by the PostgreSQL suite.

    An item failed after its outcome, or its lease was recovered after the outcome and the new claim failed,
    or it failed undecided, was requeued, and failed again after the outcome.
    """
    setup, member, first, _ = _claim(db=db)
    scheduler = setup.factory.scheduler
    seat = leader_coordination_token(setup.factory, setup.run_id)
    for index in range(1, count):
        _add_row(setup, index, first.row_payload_json)

    def claim_next() -> TokenWorkItem:
        claim = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=3_000)
        assert claim is not None
        return claim

    claims = [first, *(claim_next() for _ in range(1, count))]
    finished, reclaimed, requeued = claims[0::3], claims[1::3], claims[2::3]
    assert min(len(finished), len(reclaimed), len(requeued)) >= 1
    for claim in finished:
        _finish(setup, member, claim)
        _fail(setup, member, claim)
    for claim in requeued:
        _fail(setup, member, claim)
    for claim in reclaimed:
        _finish(setup, member, claim)
        expire_lease(setup.db.engine, claim.work_item_id, seconds_ago=10_000)
    assert scheduler.recover_expired_leases(coordination_token=seat, stall_budget_seconds=0) == len(reclaimed)
    assert scheduler.leases.requeue_undecided_failed_work(coordination_token=seat) == len(requeued)
    undecided = {claim.token_id for claim in requeued}
    for _ in range(len(reclaimed) + len(requeued)):
        claim = claim_next()
        if claim.token_id in undecided:
            _finish(setup, member, claim)
        _fail(setup, member, claim)
    assert _read(setup) == (_DROPPED,) * count


@pytest.mark.parametrize("count", [6, 780], ids=["two-of-each", "more-than-one-read-of-each"])
def test_many_items_that_end_on_an_error_count_once_each(count: int) -> None:
    scenario_many_items_end_on_an_error(count)


def test_a_claim_cannot_record_an_outcome_after_its_lease_was_recovered() -> None:
    """The reader accepts the outcome of a reclaimed item because only one claim at a time can write it."""
    setup, member, lost, _ = _claim()
    current = _reclaim(setup, member, lost)
    with pytest.raises(SchedulerLeaseLostError):
        _finish(setup, member, lost)
    with setup.db.connection() as conn:
        assert conn.execute(select(token_outcomes_table)).all() == []
    _finish(setup, member, current)


_RECOVERY_DAMAGE: dict[str, dict[str, object]] = {
    "previous-item": {"context_json": '{"previous_work_item_id":"other"}'},
    "next-item": {"work_item_id": "other"},
    "from-attempt": {"from_attempt": 7},
    "to-attempt": {"to_attempt": 7},
    "lost-owner": {"from_lease_owner": "unknown"},
    "new-owner": {"to_lease_owner": "peer"},
    "deadline": {"to_lease_expires_at": datetime(2026, 1, 1, tzinfo=UTC)},
    "recovered-by-a-follower": {"caller_owner": "peer"},
    "from-status": {"from_status": "blocked"},
    "to-status": {"to_status": "blocked"},
    "node": {"node_id": None},
    "event": {"event_type": "lease_lost"},
}
_CLAIM_DAMAGE: dict[str, dict[str, object]] = {
    "middle-claim-item": {"work_item_id": "other"},
    "middle-claim-attempt": {"from_attempt": 7, "to_attempt": 7},
    "middle-claim-from-attempt": {"from_attempt": 7},
    "middle-claim-node": {"node_id": None},
}


@pytest.mark.parametrize("link", [0, 1], ids=["first-recovery", "second-recovery"])
@pytest.mark.parametrize("defect", ["missing", "doubled", *_RECOVERY_DAMAGE])
def test_a_reclaimed_item_with_a_damaged_recovery_is_refused(defect: str, link: int) -> None:
    setup, member, claim, _ = _claim()
    _finish(setup, member, claim)
    for _ in range(2):
        claim = _reclaim(setup, member, claim)
    _fail(setup, member, claim)
    assert _read(setup) == (_DROPPED,)
    events = scheduler_events_table
    with setup.db.write_connection() as conn:
        seqs = (
            conn.execute(select(events.c.seq).where(events.c.event_type == "recover_expired_lease").order_by(events.c.seq)).scalars().all()
        )
        assert len(seqs) == 2
        chosen = events.c.seq == seqs[link]
        if defect == "missing":
            assert conn.execute(events.delete().where(chosen)).rowcount == 1
        elif defect == "doubled":
            image = dict(conn.execute(select(events).where(chosen)).mappings().one())
            del image["seq"]
            conn.execute(events.insert().values(**image))
        else:
            assert conn.execute(events.update().where(chosen).values(**_RECOVERY_DAMAGE[defect])).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
        _read(setup)


@pytest.mark.parametrize("defect", ["missing", *_CLAIM_DAMAGE])
def test_a_reclaimed_item_whose_recovery_no_claim_followed_is_refused(defect: str) -> None:
    setup, member, claim, _ = _claim()
    _finish(setup, member, claim)
    middle = claim = _reclaim(setup, member, claim)
    claim = _reclaim(setup, member, claim)
    _fail(setup, member, claim)
    assert _read(setup) == (_DROPPED,)
    events = scheduler_events_table
    chosen = and_(events.c.event_type == "claim_ready", events.c.work_item_id == middle.work_item_id)
    with setup.db.write_connection() as conn:
        change = events.delete() if defect == "missing" else events.update().values(**_CLAIM_DAMAGE[defect])
        assert conn.execute(change.where(chosen)).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
        _read(setup)


@pytest.mark.parametrize(
    "damage",
    [
        "first-claim-at-another-node",
        "recovery-and-claim-at-another-node",
        "recovery-of-another-kind",
        "recovery-before-its-claim",
        "claim-before-its-recovery",
        "attempts-renumbered",
        "next-claim-changes-its-attempt",
        "next-claim-of-another-token",
        "next-claim-of-another-kind",
    ],
)
def test_a_reclaimed_item_whose_damaged_events_agree_with_each_other_is_refused(damage: str) -> None:
    """Two changed events can hide each other from a count or from one comparison."""
    setup, member, claim, _ = _claim()
    _finish(setup, member, claim)
    for _ in range(2):
        claim = _reclaim(setup, member, claim)
    _fail(setup, member, claim)
    assert _read(setup) == (_DROPPED,)
    _, other = setup.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        source_node_id=setup.source_node_id,
        row_index=1,
        source_row_index=1,
        ingest_sequence=1,
        data={"id": 2},
    )
    events = scheduler_events_table
    with setup.db.write_connection() as conn:
        order = conn.execute(select(events.c.seq, events.c.event_type).order_by(events.c.seq)).tuples().all()
        enqueued, first, recovered, middle, recovered_again, last, failed = [seq for seq, _kind in order]
        assert [kind for _seq, kind in order] == [
            "enqueue",
            "claim_ready",
            "recover_expired_lease",
            "claim_ready",
            "recover_expired_lease",
            "claim_ready",
            "mark_failed",
        ]

        def change(at: int, **values: object) -> None:
            assert conn.execute(events.update().where(events.c.seq == at).values(**values)).rowcount == 1

        def double(seq: int) -> None:
            image = dict(conn.execute(select(events).where(events.c.seq == seq)).mappings().one())
            del image["seq"]
            conn.execute(events.insert().values(**image))

        def swap(one: int, two: int) -> None:
            change(one, seq=1_000)
            change(two, seq=one)
            change(1_000, seq=two)

        if damage == "first-claim-at-another-node":
            change(first, node_id=None)
        elif damage == "recovery-and-claim-at-another-node":
            change(middle, node_id=None)
            change(recovered_again, node_id=None)
        elif damage == "recovery-of-another-kind":
            change(recovered, event_type="lease_lost")
            double(recovered_again)
        elif damage == "recovery-before-its-claim":
            swap(enqueued, recovered)
        elif damage == "claim-before-its-recovery":
            swap(recovered, middle)
        elif damage == "attempts-renumbered":
            change(recovered, to_attempt=7)
            change(middle, from_attempt=7, to_attempt=7)
            change(recovered_again, from_attempt=7)
        elif damage == "next-claim-changes-its-attempt":
            change(middle, to_attempt=7)
            change(recovered_again, from_attempt=7, to_attempt=8)
            for seq in (last, failed):
                change(seq, from_attempt=8, to_attempt=8)
        else:
            # The middle claim leaves the count together with its own recovery.
            for seq in (middle, recovered_again):
                change(seq, **({"token_id": other.token_id} if damage == "next-claim-of-another-token" else {"event_type": "lease_lost"}))
    with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
        _read(setup)


def test_an_outcome_from_another_work_item_is_refused_after_a_recovery_too() -> None:
    setup, member, claim, _ = _claim()
    _enqueue_elsewhere(setup, claim)
    decided = _claim_again(setup, member)
    _finish(setup, member, decided)
    claim = _reclaim(setup, member, claim)
    _fail(setup, member, claim)
    with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
        _read(setup)


def test_a_failure_without_an_outcome_counts_nothing_and_a_recorded_loss_stops_the_requeue() -> None:
    setup, member, claim, _ = _claim()
    _fail(setup, member, claim)
    assert _read(setup) == ()
    with setup.db.write_connection() as conn:
        conn.execute(
            group_losses_table.insert().values(
                loss_id="loss",
                run_id=setup.run_id,
                closer_name="merge",
                group_id="group",
                member_key="a",
                token_id=claim.token_id,
                reason="quarantined",
                recorded_by=member.worker_id,
                recorded_at=datetime.now(UTC),
            )
        )
    assert _read(setup) == ()
    with pytest.raises(AuditIntegrityError, match="a group-loss record already names them"):
        setup.factory.scheduler.leases.requeue_undecided_failed_work(
            coordination_token=leader_coordination_token(setup.factory, setup.run_id)
        )


@pytest.mark.parametrize(
    "defect", ["context", "owner", "attempt", "status", "no-claim", "claim-owner", "two-dispositions", "pair", "two-outcomes"]
)
def test_a_failure_after_the_outcome_with_damaged_evidence_is_refused(defect: str) -> None:
    setup, member, claim, _ = _claim()
    _finish(setup, member, claim)
    _fail(setup, member, claim)
    assert _read(setup) == (_DROPPED,)
    events, outcomes = scheduler_events_table, token_outcomes_table
    disposition, claimed = events.c.event_type == "mark_failed", events.c.event_type == "claim_ready"
    with setup.db.write_connection() as conn:
        if defect == "no-claim":
            assert conn.execute(events.delete().where(claimed)).rowcount == 1
        elif defect == "claim-owner":
            assert conn.execute(events.update().where(claimed).values(to_lease_owner="unknown")).rowcount == 1
        elif defect == "two-dispositions":
            image = dict(conn.execute(select(events).where(disposition)).mappings().one())
            del image["seq"]
            conn.execute(events.insert().values(**image))
        elif defect == "pair":
            assert conn.execute(outcomes.update().values(path=TerminalPath.DEFAULT_FLOW.value)).rowcount == 1
        elif defect == "two-outcomes":
            conn.exec_driver_sql("DROP INDEX ix_token_outcomes_terminal_unique")
            image = dict(conn.execute(select(outcomes)).mappings().one())
            conn.execute(outcomes.insert().values(**{**image, "outcome_id": "second"}))
        else:
            mutations: dict[str, dict[str, object]] = {
                "context": {"context_json": '{"follower_outcome":"success"}'},
                "owner": {"caller_owner": "unknown"},
                "attempt": {"to_attempt": claim.attempt + 1},
                "status": {"to_status": "terminal"},
            }
            assert conn.execute(events.update().where(disposition).values(**mutations[defect])).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="follower"):
        _read(setup)


@pytest.mark.parametrize("leader", [True, False])
def test_refuse_leader_fact_or_status_mismatch(leader: bool) -> None:
    setup, member, claimed, _ = _claim(leader=leader)
    scheduler = setup.factory.scheduler
    before = _events(setup)
    fact = FollowerResultFact(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)
    write = scheduler.mark_failed if leader else scheduler.mark_terminal
    with pytest.raises(AuditIntegrityError):
        write(member_token=member, work_item_id=claimed.work_item_id, expected_lease_owner=member.worker_id, follower_result=fact)
    assert _events(setup) == before


def test_follower_refuses_missing_duplicate_foreign_or_unsupported_results() -> None:
    _, _, claimed, token = _claim()
    result = RowResult(token=token, final_data=token.row_data, outcome=TerminalOutcome.FAILURE, path=TerminalPath.UNROUTED)
    sink = replace(result, outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW, sink_name="out")
    assert follower_result_fact(sink, claimed) is None
    assert follower_result_fact((result,), claimed) == FollowerResultFact(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)
    for invalid in (
        None,
        (),
        (result, result),
        (sink, result),
        replace(result, token=replace(token, token_id="other")),
        replace(result, token=replace(token, row_id="other")),
        replace(result, counts_failed_barrier=True),
        replace(result, sink_name="out"),
        replace(result, outcome=TerminalOutcome.TRANSIENT, path=TerminalPath.BATCH_CONSUMED),
    ):
        with pytest.raises(OrchestrationInvariantError):
            follower_result_fact(invalid, claimed)


def test_fact_rejects_untyped_or_unsupported_axes() -> None:
    outcome: Any = "failure"
    path: Any = "unrouted"
    with pytest.raises(TypeError):
        FollowerResultFact(outcome, TerminalPath.UNROUTED)
    with pytest.raises(TypeError):
        FollowerResultFact(TerminalOutcome.FAILURE, path)
    with pytest.raises(ValueError):
        FollowerResultFact(TerminalOutcome.SUCCESS, TerminalPath.UNROUTED)
    with pytest.raises(ValueError):
        FollowerResultFact(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW)
