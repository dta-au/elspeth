"""Guard the ADR-030 relinquishment decision against a real scheduler journal.

After an empty claim, every pending item needs evidence of its own peer
handoff. A peer may still hold the lease, have finished the item, or have
failed it. A row that a peer failed without an outcome stays FAILED in the
journal until the leader takes it back. Missing work and a leader's own strays
and failures must stay loud.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import insert, update

from elspeth.contracts import RowResult, TokenInfo
from elspeth.contracts.audit import _TERMINAL_PAIR_FIELD_CONSTRAINTS, TokenRef
from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.enums import _LEGAL_TERMINAL_PAIRS, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import BarrierEmission, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.types import NodeID
from elspeth.core.dag.group_bindings import GroupBindingRegistry
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import scheduler_events_table, token_outcomes_table, token_work_items_table
from elspeth.engine.clock import MockClock
from elspeth.engine.processor import DAGTraversalContext, RowProcessor
from elspeth.engine.spans import SpanFactory
from elspeth.engine.work_items import WorkItem
from tests.fixtures.audit_hashing import fake_error_hash
from tests.fixtures.landscape import (
    RecorderSetup,
    expire_leader_seat,
    expire_lease,
    landscape_database_now,
    leader_coordination_token,
    make_recorder_with_run,
    member_token_for,
    register_test_node,
    reschedule_work_item,
)

NODE_ID = "normalize"
LEADER_OWNER = "leader-a"
PEER_OWNER = "follower-b"

_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)
_PAYLOAD = TokenSchedulerRepository.serialize_row_payload(PipelineRow({"id": 1}, _CONTRACT))


def _build_processor(*, scheduler_lease_owner: str | None) -> tuple[RowProcessor, TokenSchedulerRepository, RecorderSetup, MockClock]:
    """Real RowProcessor + real scheduler DB, with a deterministic MockClock.

    ``scheduler_lease_owner=None`` exercises owner derivation from the actual
    registered leader token.
    """
    setup = make_recorder_with_run(
        run_id="run-loosen-guard",
        source_node_id="source-1",
        leader_worker_id=scheduler_lease_owner,
    )
    register_test_node(setup.data_flow, setup.run_id, NODE_ID)
    run = setup.run_lifecycle.get_run(setup.run_id)
    assert run is not None
    setup.factory.run_coordination.admit_follower(run_id=setup.run_id, worker_id=PEER_OWNER, config_hash=run.config_hash, window_seconds=80)
    clock = MockClock(start=1_750_000_000.0)
    processor = RowProcessor(
        execution=setup.execution,
        data_flow=setup.data_flow,
        span_factory=SpanFactory(),
        run_id=setup.run_id,
        source_node_id=NodeID(setup.source_node_id),
        source_on_success="default",
        group_bindings=GroupBindingRegistry(bindings=()),
        traversal=DAGTraversalContext(node_step_map={}, node_to_plugin={}, node_to_next={}, coalesce_node_map={}),
        scheduler=setup.factory.scheduler,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        scheduler_lease_owner=scheduler_lease_owner,
        clock=clock,
        check_coordination_latch=None,
        stop_cause=None,
    )
    return processor, setup.factory.scheduler, setup, clock


def _enqueue_ready(
    setup: RecorderSetup, scheduler: TokenSchedulerRepository, clock: MockClock, *, sequence: int, available_at_offset: float = 0.0
) -> tuple[str, TokenInfo]:
    """Enqueue a READY continuation; return (work_item_id, token).

    ``available_at_offset`` lets the row be READY-but-not-yet-claimable (a
    future available_at means claim_ready skips it, but it is still READY).
    """
    row, token = setup.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        source_node_id=setup.source_node_id,
        row_index=sequence,
        data={"id": sequence},
        source_row_index=sequence,
        ingest_sequence=sequence,
    )
    item = scheduler.enqueue_ready(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership,
        token_id=token.token_id,
        row_id=row.row_id,
        node_id=NODE_ID,
        step_index=1,
        ingest_sequence=sequence,
        row_payload_json=_PAYLOAD,
    )
    if available_at_offset:
        # Availability is decided on the Landscape database clock (ADR-047):
        # the enqueue stamped available_at from it, so the offset is applied
        # to it too (the MockClock instant is years in its past).
        reschedule_work_item(setup.db.engine, item.work_item_id, seconds_from_now=available_at_offset)
    token_info = TokenInfo(row_id=row.row_id, token_id=token.token_id, row_data=PipelineRow({"id": sequence}, _CONTRACT))
    return item.work_item_id, token_info


def _pending_work_item(work_item_id: str, token: TokenInfo) -> dict[str, WorkItem]:
    return {work_item_id: WorkItem(token=token, current_node_id=NodeID(NODE_ID))}


def _seed_peer_leased_row(setup: RecorderSetup, scheduler: TokenSchedulerRepository, clock: MockClock, *, sequence: int) -> None:
    """Create an unrelated row and claim it through the registered peer."""
    work_item_id, _token = _enqueue_ready(setup, scheduler, clock, sequence=sequence)
    claimed = scheduler.claim_ready(
        member_token=member_token_for(setup.db.engine, worker_id=PEER_OWNER, run_id=setup.run_id), lease_owner=PEER_OWNER, lease_seconds=300
    )
    assert claimed is not None and claimed.work_item_id == work_item_id


@pytest.mark.parametrize(
    "scenario", ["leader", "twice", "peer", "wrong_previous", "wrong_owner", "wrong_reaper", "wrong_attempt", "failed"]
)
def test_peer_reaped_while_child_is_pending(scenario: str) -> None:
    """A busy producer may still hold the original ID when its child is retried."""
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    leader = leader_coordination_token(setup.factory, setup.run_id)
    peer = member_token_for(setup.db.engine, worker_id=PEER_OWNER, run_id=setup.run_id)
    original, token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    pending = _pending_work_item(original, token)
    previous = original
    for step in range(2 if scenario == "twice" else 1):
        claimed = scheduler.claim_ready(member_token=peer, lease_owner=PEER_OWNER, lease_seconds=300)
        assert claimed is not None
        assert (claimed.work_item_id == previous) is (step == 0)
        previous = claimed.work_item_id
        expire_lease(setup.db.engine, previous, seconds_ago=900)
        assert scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=60) == 1
    owner = peer if scenario == "peer" else leader.membership
    retry = scheduler.claim_ready(member_token=owner, lease_owner=owner.worker_id, lease_seconds=300)
    assert retry is not None and retry.work_item_id not in {original, previous}
    if scenario == "failed":
        scheduler.mark_failed(member_token=owner, work_item_id=retry.work_item_id, expected_lease_owner=owner.worker_id)
    elif scenario != "peer":
        scheduler.mark_terminal(member_token=owner, work_item_id=retry.work_item_id, expected_lease_owner=owner.worker_id)
    mutations: dict[str, dict[str, str | int]] = {
        "wrong_previous": {"context_json": '{"previous_work_item_id":"unrelated"}'},
        "wrong_owner": {"from_lease_owner": LEADER_OWNER},
        "wrong_reaper": {"caller_owner": PEER_OWNER},
        "wrong_attempt": {"from_attempt": retry.attempt},
    }
    if scenario in mutations:
        events = scheduler_events_table.c
        with setup.db.engine.begin() as conn:
            changed = conn.execute(
                update(scheduler_events_table)
                .where(events.work_item_id == retry.work_item_id, events.event_type == "recover_expired_lease")
                .values(mutations[scenario])
            )
            assert changed.rowcount == 1
    ctx = PluginContext(run_id=setup.run_id, config={}, landscape=None, coordination_token=leader)
    if scenario in {"leader", "twice", "peer"}:
        assert processor._drain_scheduler_claims(ctx=ctx, pending_items=pending, recover_pending_sinks=False) == []
        assert not pending
    else:
        with pytest.raises(OrchestrationInvariantError, match="Stranded"):
            processor._drain_scheduler_claims(ctx=ctx, pending_items=pending, recover_pending_sinks=False)
        assert original in pending


_LOST_CLAIM_PAIRS = sorted(
    pair
    for pair in _LEGAL_TERMINAL_PAIRS - {(TerminalOutcome.TRANSIENT, TerminalPath.EXPAND_PARENT)}
    if "batch_id" not in _TERMINAL_PAIR_FIELD_CONSTRAINTS[pair].required
)


@pytest.mark.parametrize("recoveries", [1, 2])
@pytest.mark.parametrize(("outcome", "path"), _LOST_CLAIM_PAIRS)
def test_a_reclaimed_item_takes_a_lost_claims_outcome_alike_at_its_close_and_after_an_error(
    outcome: TerminalOutcome, path: TerminalPath, recoveries: int
) -> None:
    """The re-claim that closes an item and the reader of one that ended on an error accept the same outcomes.

    They differ in two ways. The re-claim holds the item, so its fence proves the chain; the reader has only
    the events and checks each link. The reader also takes what the failed claim recorded itself, which a
    claim that is still running returns on its own. An expansion's parent is left out: the re-claim finishes
    it with its children, and the reader counts nothing until then. So is a batch's member, which its barrier
    decides and not a claim.
    """
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    leader = leader_coordination_token(setup.factory, setup.run_id)
    peer = member_token_for(setup.db.engine, worker_id=PEER_OWNER, run_id=setup.run_id)
    _original, token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    claim = scheduler.claim_ready(member_token=peer, lease_owner=PEER_OWNER, lease_seconds=300)
    assert claim is not None
    constraints = _TERMINAL_PAIR_FIELD_CONSTRAINTS[(outcome, path)]
    fields = {"error_hash": fake_error_hash("lost"), "sink_name": "out"}
    # Written directly: some pairs need a sink's record as their witness, which neither side reads.
    with setup.db.engine.begin() as conn:
        conn.execute(
            token_outcomes_table.insert().values(
                outcome_id="lost",
                run_id=setup.run_id,
                token_id=token.token_id,
                outcome=outcome.value,
                path=path.value,
                completed=1,
                recorded_at=datetime.now(UTC),
                **{**{field: fields[field] for field in constraints.required}, **constraints.exact},
            )
        )
    for _ in range(recoveries):
        expire_lease(setup.db.engine, claim.work_item_id, seconds_ago=900)
        assert scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=60) == 1
        claim = scheduler.claim_ready(member_token=peer, lease_owner=PEER_OWNER, lease_seconds=300)
        assert claim is not None

    ctx = PluginContext(run_id=setup.run_id, config={}, landscape=None, member_token=peer, work_item=claim)
    closing = processor._result_recorded_by_lost_claim(token, ctx, coalesce_name=None, row_union_name=None)
    at_the_close = []
    if closing is not None:
        result, children = closing
        assert isinstance(result, RowResult) and children == []
        at_the_close = [(result.outcome, result.path)]

    scheduler.mark_failed(member_token=peer, work_item_id=claim.work_item_id, expected_lease_owner=PEER_OWNER)
    try:
        after_an_error = [(fact.outcome, fact.path) for fact in scheduler.reads.follower_results(run_id=setup.run_id)]
    except AuditIntegrityError as exc:
        assert "Unproven follower retry" in str(exc)
        after_an_error = []

    assert after_an_error == at_the_close


def test_n1_stranded_ready_still_raises() -> None:
    """A READY item with a future availability time must stay visible."""
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    # READY but available_at in the future → claim_ready returns None, row stays READY.
    work_item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=0, available_at_offset=3600.0)
    pending = _pending_work_item(work_item_id, token)

    assert scheduler.count_ready_in_set(run_id=setup.run_id, work_item_ids=[work_item_id]) == 1
    with pytest.raises(OrchestrationInvariantError, match="no READY work item could be claimed"):
        processor._drain_scheduler_claims(
            ctx=PluginContext(
                run_id=setup.run_id, config={}, landscape=None, coordination_token=leader_coordination_token(setup.factory, setup.run_id)
            ),
            pending_items=pending,
            recover_pending_sinks=False,
        )


def test_n1_self_failed_still_raises() -> None:
    """The leader cannot clear an undecided failure it owns."""
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    work_item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    # Claim under the leader, then mark FAILED under the leader's OWN owner.
    claimed = scheduler.claim_ready(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership, lease_owner=LEADER_OWNER, lease_seconds=300
    )
    assert claimed is not None and claimed.work_item_id == work_item_id
    scheduler.mark_failed(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership,
        work_item_id=work_item_id,
        expected_lease_owner=LEADER_OWNER,
    )

    pending = _pending_work_item(work_item_id, token)
    assert scheduler.count_ready_in_set(run_id=setup.run_id, work_item_ids=[work_item_id]) == 0
    assert scheduler.count_failed_in_set(run_id=setup.run_id, work_item_ids=[work_item_id]) == 1
    assert scheduler.has_peer_owned_work(run_id=setup.run_id, caller_owner=LEADER_OWNER) is False

    with pytest.raises(OrchestrationInvariantError, match="no READY work item could be claimed"):
        processor._drain_scheduler_claims(
            ctx=PluginContext(
                run_id=setup.run_id, config={}, landscape=None, coordination_token=leader_coordination_token(setup.factory, setup.run_id)
            ),
            pending_items=pending,
            recover_pending_sinks=False,
        )


def test_n1_self_blocked_still_raises_and_backstop_counts_blocked() -> None:
    """The leader's own hold must raise and still count as unresolved work."""
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    work_item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    claimed = scheduler.claim_ready(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership, lease_owner=LEADER_OWNER, lease_seconds=300
    )
    assert claimed is not None and claimed.work_item_id == work_item_id
    scheduler.mark_blocked(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership,
        work_item_id=work_item_id,
        row_payload_json=claimed.row_payload_json,
        queue_key=None,
        barrier_key="barrier-1",
        expected_lease_owner=LEADER_OWNER,
    )

    pending = _pending_work_item(work_item_id, token)
    assert scheduler.count_ready_in_set(run_id=setup.run_id, work_item_ids=[work_item_id]) == 0
    # mark_blocked NULLs lease_owner, so the self-BLOCKED row is not peer-owned.
    assert scheduler.has_peer_owned_work(run_id=setup.run_id, caller_owner=LEADER_OWNER) is False
    # The run-level backstop counts BLOCKED as unresolved (the safety net).
    assert processor.has_unresolved_scheduler_work() is True

    with pytest.raises(OrchestrationInvariantError, match="no READY work item could be claimed"):
        processor._drain_scheduler_claims(
            ctx=PluginContext(
                run_id=setup.run_id, config={}, landscape=None, coordination_token=leader_coordination_token(setup.factory, setup.run_id)
            ),
            pending_items=pending,
            recover_pending_sinks=False,
        )


def test_derived_registered_owner_still_refuses_failed_pending_item() -> None:
    """An omitted lease owner derives from the admitted leader. A failed
    pending continuation still refuses relinquishment even with a live peer."""
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=None)
    assert processor._scheduler_lease_owner == leader_coordination_token(setup.factory, setup.run_id).worker_id
    # A peer lease exists, but a failed pending item must still refuse.
    _seed_peer_leased_row(setup, scheduler, clock, sequence=1)
    work_item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    # Move it out of READY so claim_ready returns None for our pending item.
    with setup.db.engine.begin() as conn:
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == work_item_id)
            .values(status=TokenWorkStatus.FAILED.value, lease_owner=None, lease_expires_at=None)
        )
    pending = _pending_work_item(work_item_id, token)

    with pytest.raises(OrchestrationInvariantError, match="no READY work item could be claimed"):
        processor._drain_scheduler_claims(
            ctx=PluginContext(
                run_id=setup.run_id, config={}, landscape=None, coordination_token=leader_coordination_token(setup.factory, setup.run_id)
            ),
            pending_items=pending,
            recover_pending_sinks=False,
        )


def test_n2_peer_claim_handoff_clears_and_breaks_without_raising(caplog: pytest.LogCaptureFixture) -> None:
    """Test 4 (in-process arm): a registered leader whose pending item is no
    longer READY (a peer claimed it) AND a peer holds an active lease →
    clears+breaks WITHOUT raising. This is the loosening doing its job.

    Both continuations are claimed by the actual registered peer. Neither is
    READY or FAILED, and peer_active_leases() sees their unexpired leases.

    SCOPE: this pins only the LEADER's relinquish decision (clear+break without
    raising) and the observability log line at that decision. The full custody
    chain — the peer's LEASED row reaching TERMINAL with exactly one sink
    emission, and the leader NOT stealing it — is covered end-to-end by
    ``tests/e2e/recovery/test_multi_worker_leader_finalize.py::
    test_end_to_end_exactly_once_with_follower_attributed_work``.
    """
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    # Peer holds an active lease on an unrelated row.
    _seed_peer_leased_row(setup, scheduler, clock, sequence=1)
    # The leader's pending continuation is no longer READY (peer took it).
    work_item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    claimed = scheduler.claim_ready(
        member_token=member_token_for(setup.db.engine, worker_id=PEER_OWNER, run_id=setup.run_id), lease_owner=PEER_OWNER, lease_seconds=300
    )
    assert claimed is not None and claimed.work_item_id == work_item_id

    pending = _pending_work_item(work_item_id, token)

    assert scheduler.count_ready_in_set(run_id=setup.run_id, work_item_ids=[work_item_id]) == 0
    assert scheduler.count_failed_in_set(run_id=setup.run_id, work_item_ids=[work_item_id]) == 0
    assert scheduler.has_peer_owned_work(run_id=setup.run_id, caller_owner=LEADER_OWNER) is True

    # Must NOT raise; the drain clears the pending set and breaks.
    import logging

    # The relinquish decision (and its log line) lives in the scheduler-drain
    # subsystem since the elspeth-c49f33d6e4 component-3 extraction.
    with caplog.at_level(logging.INFO, logger="elspeth.engine.scheduler_drain"):
        results = processor._drain_scheduler_claims(
            ctx=PluginContext(
                run_id=setup.run_id, config={}, landscape=None, coordination_token=leader_coordination_token(setup.factory, setup.run_id)
            ),
            pending_items=pending,
            recover_pending_sinks=False,
        )
    assert results == [], "no rows processed by the leader; the peer owns the continuation"
    assert pending == {}, "the leader relinquished (cleared) its pending continuations to the peer"

    # The custody transfer is OBSERVABLE: a Relinquishing log line records the
    # run_id and the relinquished work_item_id (M1 spec).
    relinquish_records = [r for r in caplog.records if "Relinquishing" in r.getMessage()]
    assert relinquish_records, "the clear+break must emit a Relinquishing log line (custody-transfer observability)"
    msg = relinquish_records[0].getMessage()
    assert setup.run_id in msg
    assert work_item_id in msg


def test_mixed_self_failed_and_peer_still_raises() -> None:
    """A valid peer lease cannot excuse a leader's stray undecided failure."""
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)

    # Item A: a genuine peer-claimed continuation (LEASED under PEER_OWNER).
    peer_item_id, peer_token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    claimed = scheduler.claim_ready(
        member_token=member_token_for(setup.db.engine, worker_id=PEER_OWNER, run_id=setup.run_id), lease_owner=PEER_OWNER, lease_seconds=300
    )
    assert claimed is not None and claimed.work_item_id == peer_item_id

    # Item B: the leader's OWN self-FAILED stray (claimed by the leader, marked
    # FAILED under the leader's own owner — NO peer owns it).
    self_item_id, self_token = _enqueue_ready(setup, scheduler, clock, sequence=1)
    claimed = scheduler.claim_ready(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership, lease_owner=LEADER_OWNER, lease_seconds=300
    )
    assert claimed is not None and claimed.work_item_id == self_item_id
    scheduler.mark_failed(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership,
        work_item_id=self_item_id,
        expected_lease_owner=LEADER_OWNER,
    )

    pending = {
        peer_item_id: WorkItem(token=peer_token, current_node_id=NodeID(NODE_ID)),
        self_item_id: WorkItem(token=self_token, current_node_id=NodeID(NODE_ID)),
    }
    # The aggregate counts match a valid peer handoff with one decided failure.
    assert scheduler.count_ready_in_set(run_id=setup.run_id, work_item_ids=list(pending.keys())) == 0
    assert scheduler.count_failed_in_set(run_id=setup.run_id, work_item_ids=list(pending.keys())) == 1
    assert scheduler.has_peer_owned_work(run_id=setup.run_id, caller_owner=LEADER_OWNER) is True

    with pytest.raises(OrchestrationInvariantError, match="no READY work item could be claimed"):
        processor._drain_scheduler_claims(
            ctx=PluginContext(
                run_id=setup.run_id, config={}, landscape=None, coordination_token=leader_coordination_token(setup.factory, setup.run_id)
            ),
            pending_items=pending,
            recover_pending_sinks=False,
        )


@pytest.mark.parametrize(
    ("scenario", "release"),
    [
        ("peer_failed_decided", True),
        ("peer_failed_undecided", True),
        ("peer_failed_success", True),
        ("wrong_failing_owner", False),
        ("self_failed_decided", False),
        ("peer_blocked", True),
        ("peer_terminal", True),
        ("self_blocked", False),
        ("self_leased", False),
        ("self_terminal", False),
        ("missing", False),
        ("wrong_token", False),
        ("wrong_node", False),
        ("wrong_claim_owner", False),
        ("unregistered_owner", False),
        ("wrong_claim_attempt", False),
        ("wrong_disposition_owner", False),
    ],
)
def test_every_pending_item_needs_its_own_peer_handoff(scenario: str, release: bool) -> None:
    """Even a genuine peer lease must not vouch for a second continuation.

    A row that a peer failed is let go whether it has an outcome or not. With
    one it is finished. Without one it still owes work: it stays FAILED in the
    journal, no run completes over it, and the leader takes it back at the end
    of its input once the peer has left. To end the leader here instead would
    make another worker's error the error of a healthy run.
    """
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    leader = leader_coordination_token(setup.factory, setup.run_id)
    peer = member_token_for(setup.db.engine, worker_id=PEER_OWNER, run_id=setup.run_id)
    active_id, active = _enqueue_ready(setup, scheduler, clock, sequence=0)
    first = scheduler.claim_ready(member_token=peer, lease_owner=PEER_OWNER, lease_seconds=300)
    assert first is not None and first.work_item_id == active_id
    pending = _pending_work_item(active_id, active)

    item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=1)
    member = leader.membership if scenario.startswith("self_") else peer
    owner = member.worker_id
    claimed = scheduler.claim_ready(member_token=member, lease_owner=owner, lease_seconds=300)
    assert claimed is not None and claimed.work_item_id == item_id
    if "fail" in scenario:
        if scenario.endswith("_decided"):
            setup.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
                error_hash=fake_error_hash("quarantine"),
                member_token=member,
                work_item=claimed,
            )
        elif scenario.endswith("_success"):
            setup.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.FILTER_DROPPED,
                member_token=member,
                work_item=claimed,
            )
        scheduler.mark_failed(member_token=member, work_item_id=item_id, expected_lease_owner=owner)
    elif scenario.endswith("_blocked"):
        scheduler.mark_blocked(
            member_token=member,
            work_item_id=item_id,
            queue_key=None,
            barrier_key="barrier-1",
            row_payload_json=claimed.row_payload_json,
            expected_lease_owner=owner,
        )
    elif scenario.endswith("_terminal") or scenario == "wrong_disposition_owner":
        scheduler.mark_terminal(member_token=member, work_item_id=item_id, expected_lease_owner=owner)
    if scenario == "unregistered_owner":
        events = scheduler_events_table.c
        with setup.db.engine.begin() as conn:
            conn.execute(
                update(token_work_items_table).where(token_work_items_table.c.work_item_id == item_id).values(lease_owner="unknown")
            )
            conn.execute(
                update(scheduler_events_table)
                .where(events.work_item_id == item_id, events.event_type == "claim_ready")
                .values(to_lease_owner="unknown", caller_owner="unknown")
            )
    if scenario in {"wrong_claim_owner", "wrong_claim_attempt", "wrong_disposition_owner", "wrong_failing_owner"}:
        events = scheduler_events_table.c
        mutation = update(scheduler_events_table).where(events.work_item_id == item_id)
        if scenario == "wrong_disposition_owner":
            mutation = mutation.where(events.event_type == "mark_terminal").values(from_lease_owner=LEADER_OWNER)
        elif scenario == "wrong_failing_owner":
            mutation = mutation.where(events.event_type == "mark_failed").values(from_lease_owner=LEADER_OWNER, caller_owner=LEADER_OWNER)
        elif scenario == "wrong_claim_attempt":
            mutation = mutation.where(events.event_type == "claim_ready").values(to_attempt=claimed.attempt + 1)
        else:
            mutation = mutation.where(events.event_type == "claim_ready").values(caller_owner=LEADER_OWNER)
        with setup.db.engine.begin() as conn:
            assert conn.execute(mutation).rowcount == 1
    pending["missing" if scenario == "missing" else item_id] = WorkItem(
        token=active if scenario == "wrong_token" else token,
        current_node_id=NodeID("other" if scenario == "wrong_node" else NODE_ID),
    )
    ctx = PluginContext(run_id=setup.run_id, config={}, landscape=None, coordination_token=leader)
    if release:
        assert processor._drain_scheduler_claims(ctx=ctx, pending_items=pending, recover_pending_sinks=False) == []
        assert not pending
    else:
        with pytest.raises(OrchestrationInvariantError, match="Stranded"):
            processor._drain_scheduler_claims(ctx=ctx, pending_items=pending, recover_pending_sinks=False)
        assert len(pending) == 2


@pytest.mark.parametrize(
    "scenario",
    [
        "leader_waiting",
        "follower_waiting",
        "self",
        "missing_owner",
        "unknown_owner",
        "follower_park",
        "wrong_event_owner",
        "incomplete_bundle",
        "reclaimed",
        "reclaimed_by_follower",
        "wrong_reclaim_origin",
        "wrong_reclaim_actor",
        "delivered",
        "replacement_leader",
    ],
)
def test_peer_blocked_passthrough_before_empty_claim(scenario: str) -> None:
    """The leader can fire a passthrough barrier before either producer relinquishes its child."""
    processor, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    leader = leader_coordination_token(setup.factory, setup.run_id)
    peer = member_token_for(setup.db.engine, worker_id=PEER_OWNER, run_id=setup.run_id)
    item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    member = leader.membership if scenario == "self" else peer
    claimed = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=300)
    assert claimed is not None and claimed.work_item_id == item_id
    scheduler.mark_blocked(
        member_token=member,
        work_item_id=item_id,
        expected_lease_owner=member.worker_id,
        row_payload_json=claimed.row_payload_json,
        queue_key=None,
        barrier_key="aggregate",
    )
    owner: str | None = LEADER_OWNER
    if scenario == "missing_owner":
        owner = None
    elif scenario == "unknown_owner":
        owner = "absent"
    elif scenario == "follower_park":
        owner = PEER_OWNER
    scheduler.complete_barrier(
        coordination_token=leader,
        barrier_key="aggregate",
        consumed_token_ids=(),
        emitted_ready=(),
        emitted_pending_sink=(
            BarrierEmission(
                token_id=token.token_id,
                row_payload_json=claimed.row_payload_json,
                sink_name="out",
                outcome=TerminalOutcome.SUCCESS.value,
                path=TerminalPath.DEFAULT_FLOW.value,
            ),
        ),
        pending_sink_lease_owner=owner,
    )
    if scenario == "follower_waiting":
        run = setup.run_lifecycle.get_run(setup.run_id)
        assert run is not None
        other = setup.factory.run_coordination.admit_follower(
            run_id=setup.run_id, worker_id="follower-c", config_hash=run.config_hash, window_seconds=80
        )
        assert scheduler.reads.can_relinquish_pending(
            run_id=setup.run_id, caller_owner=other.worker_id, pending={item_id: (token.token_id, token.row_id, NODE_ID)}
        )
        return
    if scenario in {"delivered", "replacement_leader"}:
        if scenario == "replacement_leader":
            expire_leader_seat(setup.db, setup.run_id)
            leader = setup.factory.run_coordination.acquire_run_leadership(
                run_id=setup.run_id, worker_id=mint_worker_id(setup.run_id), window_seconds=80, entry_point="resume"
            )
            assert scheduler.claim_pending_sink(coordination_token=leader, lease_owner=leader.worker_id, lease_seconds=300) is not None
        now = landscape_database_now(setup.db.engine)
        with setup.db.engine.begin() as conn:
            conn.execute(
                insert(token_outcomes_table).values(
                    outcome_id="sink-decision",
                    run_id=setup.run_id,
                    token_id=token.token_id,
                    outcome="success",
                    path="default_flow",
                    completed=1,
                    recorded_at=now,
                    sink_name="out",
                )
            )
        assert (
            scheduler.mark_pending_sink_terminal(token_id=token.token_id, expected_lease_owner=leader.worker_id, coordination_token=leader)
            == 1
        )
        assert scheduler.reads.can_relinquish_pending(
            run_id=setup.run_id, caller_owner=leader.worker_id, pending={item_id: (token.token_id, token.row_id, NODE_ID)}
        )
        return
    if scenario in {"reclaimed", "reclaimed_by_follower", "wrong_reclaim_origin", "wrong_reclaim_actor"}:
        assert scheduler.claim_pending_sink(coordination_token=leader, lease_owner=LEADER_OWNER, lease_seconds=300) is not None
        events = scheduler_events_table.c
        reclaim = update(scheduler_events_table).where(events.work_item_id == item_id, events.event_type == "claim_pending_sink")
        with setup.db.engine.begin() as conn:
            if scenario == "wrong_reclaim_origin":
                assert conn.execute(reclaim.values(from_lease_owner=PEER_OWNER)).rowcount == 1
            if scenario == "wrong_reclaim_actor":
                assert conn.execute(reclaim.values(caller_owner=PEER_OWNER)).rowcount == 1
            if scenario == "reclaimed_by_follower":
                assert conn.execute(reclaim.values(to_lease_owner=PEER_OWNER, caller_owner=PEER_OWNER)).rowcount == 1
                assert (
                    conn.execute(
                        update(token_work_items_table)
                        .where(token_work_items_table.c.work_item_id == item_id)
                        .values(lease_owner=PEER_OWNER)
                    ).rowcount
                    == 1
                )
    if scenario in {"wrong_event_owner", "incomplete_bundle"}:
        events = scheduler_events_table.c
        if scenario == "wrong_event_owner":
            mutation = (
                update(scheduler_events_table)
                .where(events.work_item_id == item_id, events.event_type == "mark_pending_sink")
                .values(to_lease_owner=PEER_OWNER)
            )
        else:
            mutation = update(token_work_items_table).where(token_work_items_table.c.work_item_id == item_id).values(pending_sink_name="")
        with setup.db.engine.begin() as conn:
            assert conn.execute(mutation).rowcount == 1
    pending = _pending_work_item(item_id, token)
    ctx = PluginContext(run_id=setup.run_id, config={}, landscape=None, coordination_token=leader)
    if scenario in {"leader_waiting", "reclaimed"}:
        assert processor._drain_scheduler_claims(ctx=ctx, pending_items=pending, recover_pending_sinks=False) == []
        assert not pending
    else:
        with pytest.raises(OrchestrationInvariantError, match="Stranded"):
            processor._drain_scheduler_claims(ctx=ctx, pending_items=pending, recover_pending_sinks=False)
        assert item_id in pending


@pytest.mark.parametrize(
    ("damage", "release"),
    [
        (None, True),
        ("the caller fails the retry too", False),
        ({"event_type": "recover_expired_lease"}, False),
        ({"caller_owner": PEER_OWNER}, False),
        ({"to_attempt": 3}, False),
        ({"context_json": '{"previous_work_item_id":"other"}'}, False),
        ({"from_status": "leased"}, False),
        ("another worker recorded the failure", False),
    ],
    ids=["exact", "own-failure", "wrong-event", "wrong-actor", "wrong-attempt", "wrong-predecessor", "wrong-status", "wrong-failing-owner"],
)
def test_a_failed_row_that_the_leader_took_back_is_followed_to_its_retry(damage: dict[str, object] | str | None, release: bool) -> None:
    """A worker can still hold the ID under which another one failed the row, while the leader has long taken it back."""
    _, scheduler, setup, clock = _build_processor(scheduler_lease_owner=LEADER_OWNER)
    leader = leader_coordination_token(setup.factory, setup.run_id)
    peer = member_token_for(setup.db.engine, worker_id=PEER_OWNER, run_id=setup.run_id)
    item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=0)
    assert scheduler.claim_ready(member_token=peer, lease_owner=PEER_OWNER, lease_seconds=300) is not None
    scheduler.mark_failed(member_token=peer, work_item_id=item_id, expected_lease_owner=PEER_OWNER)
    setup.factory.run_coordination.depart_worker(member_token=peer)
    assert scheduler.leases.requeue_undecided_failed_work(coordination_token=leader, of_departed_workers=True) == 1
    retry = scheduler.claim_ready(member_token=leader.membership, lease_owner=LEADER_OWNER, lease_seconds=300)
    assert retry is not None and retry.work_item_id != item_id
    finish = scheduler.mark_failed if damage == "the caller fails the retry too" else scheduler.mark_terminal
    finish(member_token=leader.membership, work_item_id=retry.work_item_id, expected_lease_owner=LEADER_OWNER)
    events = scheduler_events_table.c
    with setup.db.engine.begin() as conn:
        if isinstance(damage, dict):
            requeue = update(scheduler_events_table).where(events.event_type == "resume_requeue_failed")
            assert conn.execute(requeue.values(damage)).rowcount == 1
        if damage == "another worker recorded the failure":
            failure = update(scheduler_events_table).where(events.event_type == "mark_failed")
            assert conn.execute(failure.values(from_lease_owner=LEADER_OWNER, caller_owner=LEADER_OWNER)).rowcount == 1
    pending = {item_id: (token.token_id, token.row_id, NODE_ID)}
    assert scheduler.reads.can_relinquish_pending(run_id=setup.run_id, caller_owner=LEADER_OWNER, pending=pending) is release
