"""Group failure readers validate every member's lineage before pruning a delivered failure."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import func, insert, select

from elspeth.contracts import RunStatus
from elspeth.contracts.enums import FrameKind, NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.group_binding_view import GroupBindingView
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import GroupLossSpec
from elspeth.contracts.types import NodeID
from elspeth.core.checkpoint.recovery import group_binding_view_from_bindings
from elspeth.core.dag.bound_regions import BoundRegion
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding, GroupBindingRegistry
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.group_settlement import FailedGroup, GroupSettlementReads
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler import GroupLossRepository, record_group_loss
from elspeth.core.landscape.schema import (
    collector_group_failures_table,
    group_losses_table,
    group_records_table,
    node_states_table,
    nodes_table,
    rows_table,
    runs_table,
    token_lineage_frames_table,
    token_parents_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import recorded_read_ordinal
from tests.helpers.run_coordination import register_run_leader

RUN_ID = "run-nested-fork"
WORKER = f"worker:{RUN_ID}:deadbeef"
NOW = datetime(2026, 6, 12, 12, 0, 0, tzinfo=UTC)
SOURCE_NODE_ID = "source-1"
NODE_ID = "transform-1"
INNER_GROUP = "inner-group"
OUTER_GROUP = "outer-group"
WITNESS = "z-left"
NON_WITNESS = "right"

_OUTER = GroupBinding(
    kind=FrameKind.FORK,
    opener_node_id=NodeID("gate::outer_fork"),
    opener_name="outer_fork",
    closer_node_id=NodeID("coalesce::outer"),
    closer_name="outer",
    closer_kind=CloserKind.COALESCE,
    policy="require_all",
    member_roster=("outer-left", "outer-right"),
)
_INNER = GroupBinding(
    kind=FrameKind.FORK,
    opener_node_id=NodeID("gate::inner_fork"),
    opener_name="inner_fork",
    closer_node_id=NodeID("coalesce::inner"),
    closer_name="inner",
    closer_kind=CloserKind.COALESCE,
    policy="require_all",
    member_roster=("left", "right"),
)
_REGIONS = (
    BoundRegion(binding=_OUTER, member_node_ids=frozenset({_INNER.opener_node_id, _INNER.closer_node_id, NodeID(NODE_ID)}), depth=0),
    BoundRegion(binding=_INNER, member_node_ids=frozenset({NodeID(NODE_ID)}), depth=1),
)
_READERS = (pytest.param(True, id="resume"), pytest.param(False, id="intake"))
_CARRIERS = (pytest.param(NON_WITNESS, id="non-witness"), pytest.param(WITNESS, id="witness"))


def _bindings() -> GroupBindingView:
    registry = GroupBindingRegistry(bindings=(_OUTER, _INNER))
    return group_binding_view_from_bindings(registry.bindings, regions=_REGIONS)


def _seed(db: LandscapeDB, *, delivered: bool) -> None:
    """Mint nested forks, lose both inner members, and optionally record delivery to the parent."""
    with db.engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=RUN_ID,
                started_at=NOW,
                config_hash=fake_sha256("cfg"),
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status=RunStatus.RUNNING.value,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        for node_id, node_type in ((SOURCE_NODE_ID, NodeType.SOURCE), (NODE_ID, NodeType.TRANSFORM)):
            conn.execute(
                insert(nodes_table).values(
                    run_id=RUN_ID,
                    node_id=node_id,
                    plugin_name="test",
                    node_type=node_type.value,
                    plugin_version="1.0",
                    determinism="deterministic",
                    config_hash=fake_sha256("cfg"),
                    config_json="{}",
                    registered_at=NOW,
                )
            )
        conn.execute(
            insert(rows_table).values(
                row_id="row",
                run_id=RUN_ID,
                source_node_id=SOURCE_NODE_ID,
                row_index=0,
                source_row_index=0,
                ingest_sequence=0,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256("hash-row"),
                created_at=NOW,
            )
        )
        conn.execute(insert(tokens_table).values(token_id="root", row_id="row", run_id=RUN_ID, created_at=NOW))

        def add_token(token_id: str, parent: str, lineage: tuple[tuple[str, str], ...], *, ordinal: int) -> None:
            conn.execute(insert(tokens_table).values(token_id=token_id, row_id="row", run_id=RUN_ID, created_at=NOW))
            conn.execute(insert(token_parents_table).values(token_id=token_id, parent_token_id=parent, run_id=RUN_ID, ordinal=ordinal))
            conn.execute(
                insert(token_lineage_frames_table),
                [
                    {
                        "token_id": token_id,
                        "run_id": RUN_ID,
                        "depth": depth,
                        "kind": FrameKind.FORK.value,
                        "group_id": group,
                        "member_key": member,
                    }
                    for depth, (group, member) in enumerate(lineage)
                ],
            )

        outer_left = (OUTER_GROUP, "outer-left")
        add_token("opener", "root", (outer_left,), ordinal=0)
        add_token("outer-right", "root", ((OUTER_GROUP, "outer-right"),), ordinal=1)
        add_token(WITNESS, "opener", (outer_left, (INNER_GROUP, "left")), ordinal=0)
        add_token(NON_WITNESS, "opener", (outer_left, (INNER_GROUP, "right")), ordinal=1)
        for group, opener in ((OUTER_GROUP, "root"), (INNER_GROUP, "opener")):
            conn.execute(
                insert(group_records_table).values(
                    run_id=RUN_ID, group_id=group, kind=FrameKind.FORK.value, opener_token_id=opener, member_count=2, created_at=NOW
                )
            )
        losses = [
            ("inner", INNER_GROUP, "left", WITNESS),
            ("inner", INNER_GROUP, "right", NON_WITNESS),
            ("outer", OUTER_GROUP, "outer-right", "outer-right"),
        ]
        if delivered:
            losses.append(("outer", OUTER_GROUP, "outer-left", "opener"))
        for closer, group, member, token_id in losses:
            record_group_loss(
                conn,
                run_id=RUN_ID,
                spec=GroupLossSpec(closer_name=closer, group_id=group, member_key=member, token_id=token_id, reason="quarantined"),
                recorded_by=WORKER,
                now=NOW,
            )

    # Resume checks for owed group failures after all losses have been adopted.
    seat = register_run_leader(RunCoordinationRepository(db.engine), run_id=RUN_ID, worker_id=WORKER, window_seconds=80.0)
    ledger = GroupLossRepository(db.engine)
    unadopted = ledger.list_unadopted_group_losses(run_id=RUN_ID)
    assert ledger.adopt_group_losses(loss_ids=[loss.loss_id for loss in unadopted], coordination_token=seat) == len(losses)
    assert ledger.list_unadopted_group_losses(run_id=RUN_ID) == []


def _lineage(db: LandscapeDB, token_id: str) -> list[tuple[int, str, str, str]]:
    frames = token_lineage_frames_table
    with db.connection() as conn:
        rows = conn.execute(
            select(frames.c.depth, frames.c.kind, frames.c.group_id, frames.c.member_key)
            .where(frames.c.run_id == RUN_ID, frames.c.token_id == token_id)
            .order_by(frames.c.depth)
        )
        return [(row.depth, row.kind, row.group_id, row.member_key) for row in rows]


def _assert_fixture_facts(db: LandscapeDB, bindings: GroupBindingView, *, delivered: bool) -> None:
    assert bindings.enclosing_fork_closers == {"inner": "outer"}
    candidate_closers = bindings.escalation_candidate_closers()
    assert candidate_closers == frozenset({"inner"})
    assert dict(bindings.coalesce_closer_nodes) == {"outer": "coalesce::outer", "inner": "coalesce::inner"}
    assert dict(bindings.collector_closer_nodes) == {}
    losses = group_losses_table
    frames = token_lineage_frames_table
    with db.connection() as conn:
        loss_rows = conn.execute(
            select(losses.c.closer_name, losses.c.group_id, losses.c.member_key, losses.c.token_id).where(losses.c.run_id == RUN_ID)
        ).all()
        assert {(row.closer_name, row.group_id) for row in loss_rows if row.closer_name in candidate_closers} == {("inner", INNER_GROUP)}
        assert {(row.member_key, row.token_id) for row in loss_rows if row.group_id == INNER_GROUP} == {
            ("left", WITNESS),
            ("right", NON_WITNESS),
        }
        assert any(tuple(row) == ("outer", OUTER_GROUP, "outer-left", "opener") for row in loss_rows) is delivered
        assert conn.execute(select(func.count()).select_from(collector_group_failures_table)).scalar_one() == 0
        # The released-coalesce prune has no completed states to use.
        assert conn.execute(select(func.count()).select_from(node_states_table)).scalar_one() == 0
        assert set(conn.execute(select(group_records_table.c.group_id)).scalars()) == {OUTER_GROUP, INNER_GROUP}
        inner_members = conn.execute(
            select(frames.c.member_key, frames.c.token_id).where(frames.c.run_id == RUN_ID, frames.c.group_id == INNER_GROUP)
        )
        assert {(row.member_key, row.token_id) for row in inner_members} == {("left", WITNESS), ("right", NON_WITNESS)}

    for carrier in (WITNESS, NON_WITNESS):
        assert {group for _, _, group, _ in _lineage(db, carrier)} == {OUTER_GROUP, INNER_GROUP}
    assert RecorderFactory(db).execution.any_member_token_for_group(run_id=RUN_ID, group_id=INNER_GROUP) == WITNESS


def _read_group_failures(db: LandscapeDB, bindings: GroupBindingView, *, resume: bool) -> bool | tuple[FailedGroup, ...]:
    factory = RecorderFactory(db)
    reads = GroupSettlementReads(
        execution=factory.execution,
        data_flow=factory.data_flow,
        scheduler=factory.scheduler,
        memoize_lineage_for_pass=resume,
    )
    if resume:
        return reads.has_owed_group_failure(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore)
    return reads.failed_groups(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore)


def _assert_clean_read(db: LandscapeDB, bindings: GroupBindingView, *, delivered: bool, resume: bool) -> None:
    owed = _read_group_failures(db, bindings, resume=resume)
    if resume:
        assert owed is (not delivered)
    elif delivered:
        assert owed == ()
    else:
        assert owed == (
            FailedGroup(
                closer_name="inner",
                group_id=INNER_GROUP,
                enclosing=LineageFrame(kind=FrameKind.FORK, group_id=OUTER_GROUP, member_key="outer-left"),
                enclosing_closer_name="outer",
            ),
        )


@pytest.mark.parametrize("resume", _READERS)
@pytest.mark.parametrize("delivered", [pytest.param(True, id="delivered"), pytest.param(False, id="undelivered")])
def test_clean_group_failure_reads(delivered: bool, resume: bool) -> None:
    with LandscapeDB.in_memory() as db:
        bindings = _bindings()
        _seed(db, delivered=delivered)
        _assert_fixture_facts(db, bindings, delivered=delivered)
        _assert_clean_read(db, bindings, delivered=delivered, resume=resume)


@pytest.mark.parametrize("resume", _READERS)
@pytest.mark.parametrize("token_id", _CARRIERS)
def test_delivered_group_failure_rejects_member_lineage_gap(token_id: str, resume: bool) -> None:
    with LandscapeDB.in_memory() as db:
        bindings = _bindings()
        _seed(db, delivered=True)
        _assert_clean_read(db, bindings, delivered=True, resume=resume)

        before = _lineage(db, token_id)
        assert [depth for depth, *_ in before] == [0, 1]
        frames = token_lineage_frames_table
        with db.engine.begin() as conn:
            changed = conn.execute(
                frames.update()
                .where(frames.c.run_id == RUN_ID, frames.c.token_id == token_id, frames.c.group_id == INNER_GROUP, frames.c.depth == 1)
                .values(depth=2)
            )
            assert changed.rowcount == 1
        assert _lineage(db, token_id) == [before[0], (2, *before[1][1:])]
        _assert_fixture_facts(db, bindings, delivered=True)

        with pytest.raises(AuditIntegrityError, match="non-dense depths") as caught:
            _read_group_failures(db, bindings, resume=resume)
        assert repr(INNER_GROUP) in str(caught.value)
        assert repr(token_id) in str(caught.value)


@pytest.mark.parametrize("resume", _READERS)
@pytest.mark.parametrize(
    ("depth", "member_key", "diagnostic"),
    [(2, "", "invalid member_key"), (2.5, "suffix-member", "invalid depth")],
    ids=["empty-member-key", "fractional-depth"],
)
def test_delivered_group_failure_rejects_malformed_non_witness_suffix(
    resume: bool, depth: int | float, member_key: str, diagnostic: str
) -> None:
    with LandscapeDB.in_memory() as db:
        bindings = _bindings()
        _seed(db, delivered=True)
        _assert_fixture_facts(db, bindings, delivered=True)
        _assert_clean_read(db, bindings, delivered=True, resume=resume)
        with db.engine.begin() as conn:
            conn.execute(
                insert(token_lineage_frames_table),
                [
                    {
                        "token_id": NON_WITNESS,
                        "run_id": RUN_ID,
                        "depth": suffix_depth,
                        "kind": FrameKind.EXPAND.value,
                        "group_id": group_id,
                        "member_key": key,
                    }
                    for suffix_depth, group_id, key in ((depth, "suffix", member_key), (3, "nested-suffix", NON_WITNESS))
                ],
            )
        assert RecorderFactory(db).execution.any_member_token_for_group(run_id=RUN_ID, group_id=INNER_GROUP) == WITNESS

        with pytest.raises(AuditIntegrityError, match=diagnostic) as caught:
            _read_group_failures(db, bindings, resume=resume)
        assert repr(INNER_GROUP) in str(caught.value)
        assert repr(NON_WITNESS) in str(caught.value)


@pytest.mark.parametrize("resume", _READERS)
def test_group_failure_rejects_missing_record_with_carrier_identity(resume: bool) -> None:
    with LandscapeDB.in_memory() as db:
        bindings = _bindings()
        _seed(db, delivered=True)
        _assert_fixture_facts(db, bindings, delivered=True)
        _assert_clean_read(db, bindings, delivered=True, resume=resume)
        with db.engine.begin() as conn:
            removed = conn.execute(group_records_table.delete().where(group_records_table.c.group_id == INNER_GROUP))
            assert removed.rowcount == 1

        with pytest.raises(AuditIntegrityError, match="no group_records row") as caught:
            _read_group_failures(db, bindings, resume=resume)
        assert repr(INNER_GROUP) in str(caught.value)
        assert any(repr(token_id) in str(caught.value) for token_id in (WITNESS, NON_WITNESS))


@pytest.mark.parametrize("resume", _READERS)
@pytest.mark.parametrize("token_id", _CARRIERS)
def test_delivered_group_failure_rejects_crossed_member_prefix(token_id: str, resume: bool) -> None:
    with LandscapeDB.in_memory() as db:
        bindings = _bindings()
        _seed(db, delivered=True)
        _assert_clean_read(db, bindings, delivered=True, resume=resume)

        opener = _lineage(db, "opener")
        before = _lineage(db, token_id)
        assert opener == [(0, FrameKind.FORK.value, OUTER_GROUP, "outer-left")]
        assert before[:1] == opener
        assert [depth for depth, *_ in before] == [0, 1]
        frames = token_lineage_frames_table
        with db.engine.begin() as conn:
            changed = conn.execute(
                frames.update()
                .where(frames.c.run_id == RUN_ID, frames.c.token_id == token_id, frames.c.depth == 0)
                .values(member_key="outer-right")
            )
            assert changed.rowcount == 1
        assert _lineage(db, "opener") == opener
        assert _lineage(db, token_id) == [(0, FrameKind.FORK.value, OUTER_GROUP, "outer-right"), before[1]]
        _assert_fixture_facts(db, bindings, delivered=True)

        with pytest.raises(AuditIntegrityError, match="lineage prefix disagrees with opener") as caught:
            _read_group_failures(db, bindings, resume=resume)
        assert repr(INNER_GROUP) in str(caught.value)
        assert repr(token_id) in str(caught.value)
