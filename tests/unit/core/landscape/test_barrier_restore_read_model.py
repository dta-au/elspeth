from __future__ import annotations

from datetime import UTC, datetime
from functools import partial

from sqlalchemy import insert, select

from elspeth.contracts import NodeStateStatus, NodeType
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, NodeAttempt, TokenRef
from elspeth.contracts.enums import CollectorGroupFailureReason, FrameKind, TerminalPath
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.scheduler import GroupLossSpec
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.landscape.data_flow.tokens import _committed_release_ids
from elspeth.core.landscape.database import begin_write
from elspeth.core.landscape.scheduler_repository import record_group_loss
from elspeth.core.landscape.schema import collector_group_failures_table, group_records_table
from tests.fixtures.landscape import RecorderSetup, make_recorder_with_run, register_test_node
from tests.helpers.sqlite_steps import sqlite_steps

# Minimal contract for tests that only care about token/group lifecycle, not
# contract content (mirrors test_token_recording.py's _MINIMAL_CONTRACT).
_MINIMAL_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)


def test_barrier_restore_read_model_reports_duplicate_live_buffered_acceptances() -> None:
    setup = make_recorder_with_run(run_id="run-restore-read")
    agg_node_id = register_test_node(
        setup.factory.data_flow,
        setup.run_id,
        "agg-node-1",
        node_type=NodeType.TRANSFORM,
        plugin_name="batch_stats",
    )
    batch = setup.factory.execution.create_batch(agg_node_id, coordination_token=setup.coordination_token)
    row, token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"id": 1}, source_row_index=0, ingest_sequence=0, coordination_token=setup.coordination_token
    )
    ref = TokenRef(token_id=token.token_id, run_id=setup.run_id)
    work_item = setup.factory.scheduler.enqueue_ready_claimed(
        member_token=setup.coordination_token.membership,
        token_id=token.token_id,
        row_id=row.row_id,
        node_id=agg_node_id,
        step_index=1,
        ingest_sequence=0,
        row_payload_json='{"id":1}',
        lease_owner=setup.coordination_token.worker_id,
        lease_seconds=60,
    )

    setup.factory.data_flow.record_token_outcome(
        ref, None, TerminalPath.BUFFERED, batch_id=batch.batch_id, member_token=setup.coordination_token.membership, work_item=work_item
    )
    setup.factory.data_flow.record_token_outcome(
        ref, None, TerminalPath.BUFFERED, batch_id=batch.batch_id, member_token=setup.coordination_token.membership, work_item=work_item
    )

    duplicate_acceptances = setup.factory.barrier_restore.find_duplicate_live_buffered_acceptances(setup.run_id)

    assert duplicate_acceptances == [(token.token_id, 2)]


def test_barrier_restore_read_model_reports_max_node_state_attempts() -> None:
    setup = make_recorder_with_run(run_id="run-restore-attempts")
    node_id = register_test_node(setup.factory.data_flow, setup.run_id, "sink-node")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"id": 1}, source_row_index=0, ingest_sequence=0, coordination_token=setup.coordination_token
    )
    token = setup.factory.data_flow.create_token(row_id=row.row_id, token_id="token-attempt", coordination_token=setup.coordination_token)
    setup.factory.execution.begin_node_state(
        token.token_id, node_id, 1, {"id": 1}, attempt=FIRST_NODE_ATTEMPT, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.begin_node_state(
        token.token_id,
        node_id,
        2,
        {"id": 1},
        attempt=NodeAttempt(number=3, claim_first=0),
        member_token=setup.coordination_token.membership,
    )

    assert setup.factory.barrier_restore.get_max_node_state_attempts(setup.run_id, [token.token_id]) == {token.token_id: 3}
    assert setup.factory.barrier_restore.get_max_node_state_attempts(
        setup.run_id,
        [token.token_id],
        step_index=1,
    ) == {token.token_id: 0}


def test_barrier_restore_read_model_reports_open_coalesce_hold_state_ids() -> None:
    setup = make_recorder_with_run(run_id="run-restore-open-holds")
    node_id = register_test_node(setup.factory.data_flow, setup.run_id, "coalesce-node")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"id": 1}, source_row_index=0, ingest_sequence=0, coordination_token=setup.coordination_token
    )
    token = setup.factory.data_flow.create_token(row_id=row.row_id, token_id="token-held", coordination_token=setup.coordination_token)
    setup.factory.execution.begin_node_state(
        token.token_id,
        node_id,
        1,
        {"id": 1},
        state_id="state-low",
        attempt=FIRST_NODE_ATTEMPT,
        member_token=setup.coordination_token.membership,
    )
    setup.factory.execution.begin_node_state(
        token.token_id,
        node_id,
        1,
        {"id": 1},
        state_id="state-high",
        attempt=NodeAttempt(number=2, claim_first=0),
        member_token=setup.coordination_token.membership,
    )

    assert setup.factory.barrier_restore.get_open_node_state_ids(
        setup.run_id,
        node_ids=[node_id],
        token_ids=[token.token_id],
    ) == {token.token_id: "state-high"}


def test_collector_adoption_history_reads_scoped_state_and_close_evidence() -> None:
    from sqlalchemy import insert

    from elspeth.core.landscape.schema import collector_group_failures_table, group_records_table

    setup = make_recorder_with_run(run_id="run-collector-adoption-history")
    collector = register_test_node(setup.factory.data_flow, setup.run_id, "collector", node_type=NodeType.COLLECTOR)
    other = register_test_node(setup.factory.data_flow, setup.run_id, "other-collector", node_type=NodeType.COLLECTOR)
    row, opener = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"id": 1}, source_row_index=0, ingest_sequence=0, coordination_token=setup.coordination_token
    )
    member = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="member",
        lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id="group-a", member_key="member"),),
        coordination_token=setup.coordination_token,
    )
    release_opener = setup.factory.data_flow.create_token(
        row_id=row.row_id, token_id="release-opener", coordination_token=setup.coordination_token
    )
    failed_opener = setup.factory.data_flow.create_token(
        row_id=row.row_id, token_id="failed-opener", coordination_token=setup.coordination_token
    )
    now = datetime(2026, 7, 30, tzinfo=UTC)
    with begin_write(setup.db.engine) as conn:
        conn.execute(
            insert(group_records_table),
            [
                {
                    "run_id": setup.run_id,
                    "group_id": "group-a",
                    "kind": "expand",
                    "opener_token_id": opener.token_id,
                    "member_count": 1,
                    "created_at": now,
                    "closes_group_id": None,
                },
                {
                    "run_id": setup.run_id,
                    "group_id": "release",
                    "kind": "expand",
                    "opener_token_id": release_opener.token_id,
                    "member_count": 1,
                    "created_at": now,
                    "closes_group_id": "group-a",
                },
                {
                    "run_id": setup.run_id,
                    "group_id": "group-failed",
                    "kind": "expand",
                    "opener_token_id": failed_opener.token_id,
                    "member_count": 1,
                    "created_at": now,
                    "closes_group_id": None,
                },
            ],
        )
        conn.execute(
            insert(collector_group_failures_table).values(
                run_id=setup.run_id,
                group_id="group-failed",
                collector_node_id=collector,
                failure_reason="collector_missing_members",
                recorded_at=now,
            )
        )
    state = setup.factory.execution.begin_node_state(
        member.token_id, collector, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.complete_node_state(
        state.state_id, NodeStateStatus.COMPLETED, output_data={"id": 1}, duration_ms=1.0, member_token=setup.coordination_token.membership
    )
    history = setup.factory.barrier_restore.get_collector_adoption_history(
        run_id=setup.run_id,
        node_ids=frozenset({collector}),
        collector_names=frozenset({"stitch"}),
        token_ids=(member.token_id, "never-arrived"),
        group_ids=frozenset({"group-a", "group-failed", "group-open"}),
    )
    assert history.state_token_ids == frozenset({member.token_id})
    assert history.settled_groups == frozenset({(collector, "group-a")})
    assert history.released_group_ids == frozenset({"group-a"})
    assert history.failed_groups == frozenset({(collector, "group-failed")})
    assert history.terminal_token_ids == frozenset()
    assert history.adopted_loss_groups == frozenset()
    wrong_node = setup.factory.barrier_restore.get_collector_adoption_history(
        run_id=setup.run_id,
        node_ids=frozenset({other}),
        collector_names=frozenset({"stitch"}),
        token_ids=(member.token_id,),
        group_ids=frozenset({"group-a", "group-failed"}),
    )
    assert wrong_node.state_token_ids == frozenset()
    assert wrong_node.settled_groups == frozenset()
    assert wrong_node.failed_groups == frozenset()
    both_nodes = setup.factory.barrier_restore.get_collector_adoption_history(
        run_id=setup.run_id,
        node_ids=frozenset({collector, other}),
        collector_names=frozenset({"stitch"}),
        token_ids=(member.token_id,),
        group_ids=frozenset({"group-a", "group-failed"}),
    )
    # Reading over every configured collector still reports each fact at the node it was recorded at.
    assert both_nodes.settled_groups == frozenset({(collector, "group-a")})
    assert both_nodes.failed_groups == frozenset({(collector, "group-failed")})


def test_collector_adoption_history_keys_nested_completion_by_its_own_collector() -> None:
    """An inner collector's completion carries the outer group's frame but settles it only at the inner node.

    Persisted nested rows: the inner members' lineage is outer group G then
    inner group g, and their holds complete at the inner collector. The outer
    collector has recorded nothing for G, so G must not read as settled there.
    A terminal outcome for an arrival token is also reported.
    """
    from elspeth.contracts.enums import TerminalOutcome

    setup = make_recorder_with_run(run_id="run-collector-adoption-nested")
    outer = register_test_node(setup.factory.data_flow, setup.run_id, "outer-collector", node_type=NodeType.COLLECTOR)
    inner = register_test_node(setup.factory.data_flow, setup.run_id, "inner-collector", node_type=NodeType.COLLECTOR)
    row, _opener = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"id": 1}, source_row_index=0, ingest_sequence=0, coordination_token=setup.coordination_token
    )
    outer_frame = LineageFrame(kind=FrameKind.EXPAND, group_id="group-outer", member_key="0")
    inner_members = [
        setup.factory.data_flow.create_token(
            row_id=row.row_id,
            token_id=f"inner-member-{index}",
            lineage_path=(outer_frame, LineageFrame(kind=FrameKind.EXPAND, group_id="group-inner", member_key=str(index))),
            coordination_token=setup.coordination_token,
        )
        for index in range(2)
    ]
    for member in inner_members:
        state = setup.factory.execution.begin_node_state(
            member.token_id, inner, 1, {"id": 1}, member_token=setup.coordination_token.membership
        )
        setup.factory.execution.complete_node_state(
            state.state_id,
            NodeStateStatus.COMPLETED,
            output_data={"id": 1},
            duration_ms=1.0,
            member_token=setup.coordination_token.membership,
        )
    arrival = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="outer-arrival",
        lineage_path=(outer_frame,),
        coordination_token=setup.coordination_token,
    )
    finished = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="outer-finished",
        lineage_path=(outer_frame,),
        coordination_token=setup.coordination_token,
    )
    setup.factory.data_flow.record_token_outcome_leader(
        coordination_token=setup.coordination_token,
        ref=TokenRef(token_id=finished.token_id, run_id=setup.run_id),
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.QUARANTINED_AT_SOURCE,
        error_hash="0" * 16,
    )

    history = setup.factory.barrier_restore.get_collector_adoption_history(
        run_id=setup.run_id,
        node_ids=frozenset({outer, inner}),
        collector_names=frozenset({"outer", "inner"}),
        token_ids=(arrival.token_id, finished.token_id),
        group_ids=frozenset({"group-outer"}),
    )

    assert history.settled_groups == frozenset({(inner, "group-outer")})
    assert (outer, "group-outer") not in history.settled_groups
    assert history.state_token_ids == frozenset()
    assert history.terminal_token_ids == frozenset({finished.token_id})
    assert history.released_group_ids == frozenset()
    assert history.failed_groups == frozenset()
    assert history.adopted_loss_groups == frozenset()


def _record_member_loss(setup: RecorderSetup, *, closer_name: str, group_id: str, token_id: str, adopt: bool) -> None:
    """One member loss in the ledger through the production writer; ``adopt`` then marks it with the run's leader epoch."""
    setup.factory.data_flow.create_token(
        row_id="row-losses",
        token_id=token_id,
        lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id=group_id, member_key=token_id),),
        coordination_token=setup.coordination_token,
    )
    with begin_write(setup.db.engine) as conn:
        record_group_loss(
            conn,
            run_id=setup.run_id,
            spec=GroupLossSpec(closer_name=closer_name, group_id=group_id, member_key=token_id, token_id=token_id, reason="quarantined"),
            recorded_by=setup.coordination_token.worker_id,
            now=datetime(2026, 7, 30, tzinfo=UTC),
        )
    if adopt:
        (loss,) = [loss for loss in setup.factory.scheduler.list_unadopted_group_losses(run_id=setup.run_id) if loss.token_id == token_id]
        assert setup.factory.scheduler.adopt_group_losses(loss_ids=[loss.loss_id], coordination_token=setup.coordination_token) == 1


def test_collector_adoption_history_reads_adopted_losses_per_collector_group() -> None:
    """Only ADOPTED losses count, keyed by the ledger's collector name and scoped to the names and groups asked for."""
    setup = make_recorder_with_run(run_id="run-collector-adoption-losses")
    setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        row_id="row-losses",
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=setup.coordination_token,
    )
    _record_member_loss(setup, closer_name="stitch", group_id="group-a", token_id="lost-adopted", adopt=True)
    _record_member_loss(setup, closer_name="stitch", group_id="group-b", token_id="lost-unadopted", adopt=False)
    _record_member_loss(setup, closer_name="other", group_id="group-c", token_id="lost-elsewhere", adopt=True)
    _record_member_loss(setup, closer_name="stitch", group_id="group-unasked", token_id="lost-unasked", adopt=True)
    reads = setup.factory.barrier_restore
    groups = frozenset({"group-a", "group-b", "group-c"})

    def adopted(collector_names: frozenset[str]) -> frozenset[tuple[str, str]]:
        return reads.get_collector_adoption_history(
            run_id=setup.run_id, node_ids=frozenset(), collector_names=collector_names, token_ids=(), group_ids=groups
        ).adopted_loss_groups

    assert adopted(frozenset({"stitch"})) == frozenset({("stitch", "group-a")})
    assert adopted(frozenset({"stitch", "other"})) == frozenset({("stitch", "group-a"), ("other", "group-c")})
    assert adopted(frozenset()) == frozenset()


def test_collector_adoption_history_ignores_another_runs_rows_for_the_same_groups() -> None:
    """A second run's settled, failed, release and adopted-loss rows for the same node and group ids do not count.

    The token-keyed facts (state, terminal) need no cross-run row: a token
    id is the ``tokens`` primary key, so another run cannot hold one.
    """
    from sqlalchemy import insert

    from elspeth.core.landscape.scheduler.restore_read_model import CollectorAdoptionHistory
    from elspeth.core.landscape.schema import collector_group_failures_table, group_records_table

    target = make_recorder_with_run(run_id="run-collector-adoption-target")
    register_test_node(target.factory.data_flow, target.run_id, "collector", node_type=NodeType.COLLECTOR)
    _target_row, arrival = target.factory.data_flow.create_row_with_token(
        target.source_node_id, 0, {"id": 1}, source_row_index=0, ingest_sequence=0, coordination_token=target.coordination_token
    )
    other = make_recorder_with_run(run_id="run-collector-adoption-other", db=target.db)
    collector = register_test_node(other.factory.data_flow, other.run_id, "collector", node_type=NodeType.COLLECTOR)
    _other_row, opener = other.factory.data_flow.create_row_with_token(
        other.source_node_id,
        0,
        {"id": 1},
        row_id="row-losses",
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=other.coordination_token,
    )
    member = other.factory.data_flow.create_token(
        row_id="row-losses",
        token_id="other-member",
        lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id="group-a", member_key="other-member"),),
        coordination_token=other.coordination_token,
    )
    release_opener = other.factory.data_flow.create_token(
        row_id="row-losses", token_id="other-release-opener", coordination_token=other.coordination_token
    )
    now = datetime(2026, 7, 30, tzinfo=UTC)
    group_row = {"run_id": other.run_id, "kind": "expand", "member_count": 1, "created_at": now}
    with begin_write(other.db.engine) as conn:
        conn.execute(
            insert(group_records_table),
            [
                {**group_row, "group_id": "group-a", "opener_token_id": opener.token_id, "closes_group_id": None},
                {**group_row, "group_id": "release", "opener_token_id": release_opener.token_id, "closes_group_id": "group-a"},
            ],
        )
        conn.execute(
            insert(collector_group_failures_table).values(
                run_id=other.run_id,
                group_id="group-a",
                collector_node_id=collector,
                failure_reason="collector_missing_members",
                recorded_at=now,
            )
        )
    state = other.factory.execution.begin_node_state(
        member.token_id, collector, 1, {"id": 1}, member_token=other.coordination_token.membership
    )
    other.factory.execution.complete_node_state(
        state.state_id, NodeStateStatus.COMPLETED, output_data={"id": 1}, duration_ms=1.0, member_token=other.coordination_token.membership
    )
    _record_member_loss(other, closer_name="stitch", group_id="group-a", token_id="other-lost", adopt=True)

    def history(setup: RecorderSetup, token_id: str) -> CollectorAdoptionHistory:
        return setup.factory.barrier_restore.get_collector_adoption_history(
            run_id=setup.run_id,
            node_ids=frozenset({collector}),
            collector_names=frozenset({"stitch"}),
            token_ids=(token_id,),
            group_ids=frozenset({"group-a"}),
        )

    # Control: the other run's own read sees every row this test wrote.
    seen = history(other, member.token_id)
    assert seen.settled_groups == frozenset({(collector, "group-a")})
    assert seen.failed_groups == frozenset({(collector, "group-a")})
    assert seen.released_group_ids == frozenset({"group-a"})
    assert seen.adopted_loss_groups == frozenset({("stitch", "group-a")})
    assert history(target, arrival.token_id) == CollectorAdoptionHistory(
        state_token_ids=frozenset(),
        settled_groups=frozenset(),
        released_group_ids=frozenset(),
        failed_groups=frozenset(),
        terminal_token_ids=frozenset(),
        adopted_loss_groups=frozenset(),
    )


def test_barrier_restore_read_model_finds_one_durable_group_loss_by_closer() -> None:
    setup = make_recorder_with_run(run_id="run-restore-branch-loss")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        row_id="row-lost",
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=setup.coordination_token,
    )
    setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-lost",
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="eg_1", member_key="treatment"),),
        coordination_token=setup.coordination_token,
    )
    with begin_write(setup.db.engine) as conn:
        record_group_loss(
            conn,
            run_id=setup.run_id,
            spec=GroupLossSpec(
                closer_name="variant_union",
                group_id="eg_1",
                member_key="treatment",
                token_id="token-lost",
                reason="error_routed",
            ),
            recorded_by="worker-1",
            now=datetime(2026, 7, 30, tzinfo=UTC),
        )

    reads = setup.factory.barrier_restore
    # WS4 Task 12 re-key: has_group_loss (retired has_branch_loss_for_group)
    # queries the unified group_losses ledger directly by group_id — no
    # tokens-table join needed, since the ledger row carries group_id itself
    # (spec §6.2 unification).
    assert reads.has_group_loss(
        run_id=setup.run_id,
        closer_name="variant_union",
        group_id="eg_1",
    )
    assert not reads.has_group_loss(
        run_id=setup.run_id,
        closer_name="variant_union",
        group_id="other-group",
    )
    assert not reads.has_group_loss(
        run_id=setup.run_id,
        closer_name="other-union",
        group_id="eg_1",
    )
    assert not reads.has_group_loss(
        run_id="other-run",
        closer_name="variant_union",
        group_id="eg_1",
    )
    # row_id_for_token is unrelated to the loss ledger — a separate, still
    # row-scoped accessor (e.g. for scope_row_id derivation) — untouched by
    # the re-key.
    assert reads.row_id_for_token(run_id=setup.run_id, token_id="token-lost") == "row-lost"
    assert reads.row_id_for_token(run_id=setup.run_id, token_id="no-such-token") is None


def test_group_member_reads_roster_from_frames_and_group_record() -> None:
    # Opener token expands into 2 members (ordinals 0, 1). WS1a's production
    # expand write mints group_records(member_count=2) and one
    # token_lineage_frames row per member (kind='expand', member_key=child
    # token_id) -- frames and group records are seeded through the real
    # writer, never raw INSERTs into the new tables.
    setup = make_recorder_with_run(run_id="run-restore-group-roster")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-roster",
        coordination_token=setup.coordination_token,
    )
    opener = setup.factory.data_flow.create_token(row_id=row.row_id, token_id="token-opener", coordination_token=setup.coordination_token)
    children, expand_group_id = setup.factory.data_flow.expand_token(
        parent_ref=TokenRef(token_id=opener.token_id, run_id=setup.run_id),
        row_id=row.row_id,
        child_payloads=[{"item": 0}, {"item": 1}],
        output_contract=_MINIMAL_CONTRACT,
        member_token=setup.coordination_token.membership,
    )
    reads = setup.factory.barrier_restore

    record = reads.get_group_record(run_id=setup.run_id, group_id=expand_group_id)
    assert record is not None
    assert record.kind == "expand"
    assert record.member_count == 2
    assert record.opener_token_id == opener.token_id

    keys = reads.get_group_member_keys(run_id=setup.run_id, group_id=expand_group_id)
    assert keys == frozenset(child.token_id for child in children)

    ordinals = reads.get_group_member_ordinals(run_id=setup.run_id, opener_token_id=opener.token_id)
    assert ordinals == {children[0].token_id: 0, children[1].token_id: 1}


def test_get_group_record_returns_none_for_unknown_group() -> None:
    setup = make_recorder_with_run(run_id="run-restore-group-unknown")
    assert setup.factory.barrier_restore.get_group_record(run_id=setup.run_id, group_id="no-such") is None


def test_has_completed_group_for_node_discriminates_sibling_groups_on_one_row() -> None:
    # THE collision this workstream exists for: two sibling fork groups share
    # row_id at one coalesce node; completing one must not mark the other.
    # create_token's lineage_path is the crafted-token seam (docstring:
    # "crafted-token seam for tests and recovery tooling") -- used here only
    # to stack a chosen FORK frame directly, not to bypass any strict-pop
    # invariant (no coalesce/collect release is exercised in this test).
    setup = make_recorder_with_run(run_id="run-restore-group-sibling")
    node_id = register_test_node(setup.factory.data_flow, setup.run_id, "merge_x")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-1",
        coordination_token=setup.coordination_token,
    )
    g1_token = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-g1-left",
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="g-fork-1", member_key="left"),),
        coordination_token=setup.coordination_token,
    )
    setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-g2-left",
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="g-fork-2", member_key="left"),),
        coordination_token=setup.coordination_token,
    )
    state = setup.factory.execution.begin_node_state(
        g1_token.token_id, node_id, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.complete_node_state(
        state.state_id, NodeStateStatus.COMPLETED, output_data={"id": 1}, duration_ms=1.0, member_token=setup.coordination_token.membership
    )

    reads = setup.factory.barrier_restore
    assert reads.has_completed_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-fork-1") is True
    assert reads.has_completed_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-fork-2") is False
    assert reads.has_released_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-fork-1") is True
    assert reads.has_released_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-fork-2") is False


def test_get_completed_group_ids_for_nodes_pairs() -> None:
    setup = make_recorder_with_run(run_id="run-restore-group-pairs")
    node_id = register_test_node(setup.factory.data_flow, setup.run_id, "merge_x")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-1",
        coordination_token=setup.coordination_token,
    )
    g1_token = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-g1-left",
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="g-fork-1", member_key="left"),),
        coordination_token=setup.coordination_token,
    )
    state = setup.factory.execution.begin_node_state(
        g1_token.token_id, node_id, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.complete_node_state(
        state.state_id, NodeStateStatus.COMPLETED, output_data={"id": 1}, duration_ms=1.0, member_token=setup.coordination_token.membership
    )

    pairs = setup.factory.barrier_restore.get_completed_group_ids_for_nodes(setup.run_id, frozenset({node_id}))
    assert pairs == {(node_id, "g-fork-1")}


def test_get_released_group_ids_for_nodes_pairs_and_discriminates_from_failed() -> None:
    # WS4 Task 12 / F-1 (elspeth-14660ce1c0): the group-keyed released sweep
    # the row_union crash-window holdless-reconcile needs. Both tokens share row_id -- the sibling-fork-group
    # collision this workstream exists for -- and only the COMPLETED one may
    # appear; a mutant deleting the ``status == COMPLETED`` predicate would
    # let the FAILED sibling's group through too (completed_at is set on a
    # FAILED state as well).
    from elspeth.contracts.errors import ExecutionError

    setup = make_recorder_with_run(run_id="run-restore-group-released-pairs")
    node_id = register_test_node(setup.factory.data_flow, setup.run_id, "row_union_x")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-1",
        coordination_token=setup.coordination_token,
    )
    released_token = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-released",
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="g-fork-released", member_key="left"),),
        coordination_token=setup.coordination_token,
    )
    released_state = setup.factory.execution.begin_node_state(
        released_token.token_id, node_id, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.complete_node_state(
        released_state.state_id,
        NodeStateStatus.COMPLETED,
        output_data={"id": 1},
        duration_ms=1.0,
        member_token=setup.coordination_token.membership,
    )

    failed_token = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-failed",
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="g-fork-failed", member_key="left"),),
        coordination_token=setup.coordination_token,
    )
    failed_state = setup.factory.execution.begin_node_state(
        failed_token.token_id, node_id, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    error = ExecutionError(exception="boom", exception_type="ValueError")
    setup.factory.execution.complete_node_state(
        failed_state.state_id, NodeStateStatus.FAILED, error=error, duration_ms=1.0, member_token=setup.coordination_token.membership
    )

    pairs = setup.factory.barrier_restore.get_released_group_ids_for_nodes(setup.run_id, frozenset({node_id}))
    assert pairs == {(node_id, "g-fork-released")}
    assert setup.factory.barrier_restore.get_completed_group_ids_for_nodes("other-run", frozenset({node_id})) == set()


def test_resolve_group_collector_node_agrees_with_the_real_closer() -> None:
    # META-22 happy path: the durable walk (resolve_group_collector_node)
    # must name the SAME node a real close completed at — empty before
    # completion (no durable evidence yet), a singleton set after.
    setup = make_recorder_with_run(run_id="run-restore-resolve-node-happy")
    node_id = register_test_node(setup.factory.data_flow, setup.run_id, "stitch")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-1",
        coordination_token=setup.coordination_token,
    )
    member = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-member",
        lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id="g-expand-1", member_key="m-1"),),
        coordination_token=setup.coordination_token,
    )
    assert setup.factory.barrier_restore.resolve_group_collector_node(run_id=setup.run_id, group_id="g-expand-1") == frozenset()

    state = setup.factory.execution.begin_node_state(
        member.token_id, node_id, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.complete_node_state(
        state.state_id, NodeStateStatus.COMPLETED, output_data={"id": 1}, duration_ms=1.0, member_token=setup.coordination_token.membership
    )

    assert setup.factory.barrier_restore.resolve_group_collector_node(run_id=setup.run_id, group_id="g-expand-1") == frozenset({node_id})


def test_resolve_group_collector_node_returns_every_node_for_a_nested_group() -> None:
    # META-22 "forced apart" case, corrected after review: the mechanism a
    # genuine durable-vs-config divergence would trip is NOT "raise on two
    # distinct nodes" — that shape is the ordinary, HEALTHY signature of a
    # nested EXPAND scope (I-6's depth-agnostic join means an outer group's
    # frame is carried by every descendant, so a token completing under an
    # INNER collector legitimately shows the OUTER group_id as completed
    # there too, alongside the outer group's own closer node). Pin that
    # directly: two distinct completion nodes for the SAME group_id must
    # come back as a two-element SET, not raise.
    setup = make_recorder_with_run(run_id="run-restore-resolve-node-forced-apart")
    node_a = register_test_node(setup.factory.data_flow, setup.run_id, "stitch-a")
    node_b = register_test_node(setup.factory.data_flow, setup.run_id, "stitch-b")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-1",
        coordination_token=setup.coordination_token,
    )
    member_a = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-member-a",
        lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id="g-expand-split", member_key="m-a"),),
        coordination_token=setup.coordination_token,
    )
    member_b = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-member-b",
        lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id="g-expand-split", member_key="m-b"),),
        coordination_token=setup.coordination_token,
    )
    state_a = setup.factory.execution.begin_node_state(
        member_a.token_id, node_a, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.complete_node_state(
        state_a.state_id,
        NodeStateStatus.COMPLETED,
        output_data={"id": 1},
        duration_ms=1.0,
        member_token=setup.coordination_token.membership,
    )
    state_b = setup.factory.execution.begin_node_state(
        member_b.token_id, node_b, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.complete_node_state(
        state_b.state_id,
        NodeStateStatus.COMPLETED,
        output_data={"id": 1},
        duration_ms=1.0,
        member_token=setup.coordination_token.membership,
    )

    assert setup.factory.barrier_restore.resolve_group_collector_node(run_id=setup.run_id, group_id="g-expand-split") == frozenset(
        {node_a, node_b}
    )


def test_group_completion_joins_match_any_frame_depth_not_only_innermost() -> None:
    """I-6: the three group_id-keyed joins (has_completed_group_for_node,
    has_released_group_for_node, get_completed_group_ids_for_nodes) match a
    frame at ANY depth on the token's lineage path, not only its innermost
    frame -- this is intentional (an enclosing group's membership includes
    every descendant token, at any depth) but was previously undocumented
    and untested. Pin it: a token whose path carries TWO group_ids (an
    outer FORK wrapping an inner EXPAND) reports BOTH as completed/released
    once the token completes at the node, and get_completed_group_ids_for_nodes
    emits one pair PER depth."""
    setup = make_recorder_with_run(run_id="run-restore-group-nested-depth")
    node_id = register_test_node(setup.factory.data_flow, setup.run_id, "merge_x")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-1",
        coordination_token=setup.coordination_token,
    )
    nested_token = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-nested",
        lineage_path=(
            LineageFrame(kind=FrameKind.FORK, group_id="g-outer-fork", member_key="left"),
            LineageFrame(kind=FrameKind.EXPAND, group_id="g-inner-expand", member_key="token-nested"),
        ),
        coordination_token=setup.coordination_token,
    )
    state = setup.factory.execution.begin_node_state(
        nested_token.token_id, node_id, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    setup.factory.execution.complete_node_state(
        state.state_id, NodeStateStatus.COMPLETED, output_data={"id": 1}, duration_ms=1.0, member_token=setup.coordination_token.membership
    )

    reads = setup.factory.barrier_restore
    assert reads.has_completed_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-outer-fork") is True
    assert reads.has_completed_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-inner-expand") is True
    assert reads.has_released_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-outer-fork") is True
    assert reads.has_released_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-inner-expand") is True

    pairs = reads.get_completed_group_ids_for_nodes(setup.run_id, frozenset({node_id}))
    assert pairs == {(node_id, "g-outer-fork"), (node_id, "g-inner-expand")}


def test_has_released_group_for_node_discriminates_completed_from_failed() -> None:
    """M-2: the only prior test for has_released_group_for_node used a
    COMPLETED state throughout, so a mutant deleting the ``status ==
    COMPLETED`` predicate would survive (has_completed_group_for_node's
    weaker completed_at-only check gives the same answer). Pin the
    discrimination with a FAILED state, which sets completed_at but is not
    COMPLETED."""
    from elspeth.contracts.errors import ExecutionError

    setup = make_recorder_with_run(run_id="run-restore-group-failed-vs-completed")
    node_id = register_test_node(setup.factory.data_flow, setup.run_id, "merge_x")
    row, _initial_token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-1",
        coordination_token=setup.coordination_token,
    )
    failed_token = setup.factory.data_flow.create_token(
        row_id=row.row_id,
        token_id="token-failed",
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="g-fork-failed", member_key="left"),),
        coordination_token=setup.coordination_token,
    )
    state = setup.factory.execution.begin_node_state(
        failed_token.token_id, node_id, 1, {"id": 1}, member_token=setup.coordination_token.membership
    )
    error = ExecutionError(exception="boom", exception_type="ValueError")
    setup.factory.execution.complete_node_state(
        state.state_id, NodeStateStatus.FAILED, error=error, duration_ms=1.0, member_token=setup.coordination_token.membership
    )

    reads = setup.factory.barrier_restore
    # completed_at IS set on a FAILED state -- the weaker check reports True.
    assert reads.has_completed_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-fork-failed") is True
    # status != COMPLETED -- the release check must NOT.
    assert reads.has_released_group_for_node(run_id=setup.run_id, node_id=node_id, group_id="g-fork-failed") is False


def _run_with_empty_groups(*, other_states: int) -> tuple[RecorderSetup, str, str]:
    """Two groups without members, one of them already failed, and tokens that opened no group."""
    setup = make_recorder_with_run(run_id="run-empty-groups")
    opener = register_test_node(setup.factory.data_flow, setup.run_id, "opener")
    leader = setup.coordination_token
    groups = []
    for index in range(other_states + 2):
        _row, token = setup.factory.data_flow.create_row_with_token(
            setup.source_node_id, index, {"id": index}, source_row_index=index, ingest_sequence=index, coordination_token=leader
        )
        setup.factory.execution.begin_node_state(token.token_id, opener, 1, {"id": index}, member_token=leader.membership)
        if index < 2:
            ref = TokenRef(token_id=token.token_id, run_id=setup.run_id)
            groups.append(setup.factory.data_flow.record_empty_expansion(ref, member_token=leader.membership))
    waiting, failed = groups
    with setup.db.engine.begin() as conn:
        conn.execute(
            insert(collector_group_failures_table).values(
                run_id=setup.run_id,
                group_id=failed,
                collector_node_id=opener,
                failure_reason=CollectorGroupFailureReason.EMPTY_EXPANSION.value,
                recorded_at=datetime.now(UTC),
            )
        )
    return setup, opener, waiting


def test_only_an_empty_group_without_a_verdict_is_owed_one() -> None:
    setup, opener, waiting = _run_with_empty_groups(other_states=3)
    owed = setup.factory.barrier_restore.pending_empty_expansion_groups

    assert owed(run_id=setup.run_id, opener_node_ids=[opener]) == ((waiting, opener),)
    assert owed(run_id=setup.run_id, opener_node_ids=["another-opener"]) == ()
    assert owed(run_id="another-run", opener_node_ids=[opener]) == ()


def _add_groups_with_members(setup: RecorderSetup, count: int) -> list[str]:
    """Add groups with one member each, whose openers hold no node state; return the openers."""
    leader, now = setup.coordination_token, datetime.now(UTC)
    groups = []
    for index in range(1000, 1000 + count):
        _row, token = setup.factory.data_flow.create_row_with_token(
            setup.source_node_id, index, {"id": index}, source_row_index=index, ingest_sequence=index, coordination_token=leader
        )
        group = {"group_id": f"group-{index}", "opener_token_id": token.token_id, "closes_group_id": f"closed-{index}"}
        groups.append(group | {"run_id": setup.run_id, "kind": FrameKind.EXPAND.value, "member_count": 1, "created_at": now})
    with setup.db.engine.begin() as conn:
        conn.execute(insert(group_records_table), groups)
    return [str(group["opener_token_id"]) for group in groups]


def test_finding_empty_groups_does_not_visit_the_rest_of_the_run() -> None:
    """Every intake pass asks this, so its work must not grow with the node states or the groups of the run."""
    steps = []
    for others in (10, 200):
        setup, opener, _waiting = _run_with_empty_groups(other_states=others)
        _add_groups_with_members(setup, others)
        find = partial(setup.factory.barrier_restore.pending_empty_expansion_groups, run_id=setup.run_id, opener_node_ids=[opener])
        steps.append(sqlite_steps(setup.db.engine, find))
    few, many = steps
    # SQLite saves one step when the opener's token is the last key of the index. The ids are random.
    assert abs(many - few) <= 1


def _release_ids(setup: RecorderSetup, opener: str, closed: str) -> set[str]:
    with setup.db.engine.connect() as conn:
        groups = group_records_table.c
        found = _committed_release_ids(run_id=setup.run_id, representative_token_id=opener, closed_group_id=closed)
        query = select(groups.group_id).where(groups.run_id == setup.run_id, groups.group_id.in_(found))
        return {row.group_id for row in conn.execute(query)}


def test_finding_the_releases_of_a_group_does_not_visit_the_other_groups() -> None:
    steps = []
    for others in (10, 200):
        setup = make_recorder_with_run(run_id="run-releases")
        openers = _add_groups_with_members(setup, others)
        assert _release_ids(setup, openers[3], "closed-1007") == {"group-1003", "group-1007"}
        assert _release_ids(setup, openers[3], "closed-1003") == {"group-1003"}
        steps.append(sqlite_steps(setup.db.engine, partial(_release_ids, setup, openers[3], "closed-1007")))
    few, many = steps
    assert few < many * 1.1 and many < few * 1.1
