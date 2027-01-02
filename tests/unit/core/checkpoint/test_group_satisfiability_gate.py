"""Fail-closed group-satisfiability resume gate (spec §8, ADR-038 amendment, ADR-042 D4).

Every minted member of every bound group must be lost (group_losses row,
adopted or not), live (a frame-bearing token without a completed terminal),
or arrived (a journal row addressed to the group's closer AND held there —
``barrier_blocked_at`` set). A member with none of the three can never settle, so the roster can never close: refuse resume naming
closer, group, and member. Unbound groups are inert provenance and never
refuse (ADR-020 batch posture, made structural).
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import delete, event, insert, select, update

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.enums import CollectorGroupFailureReason, FrameKind, NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.group_binding_view import GroupBindingView
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.types import CoalesceName, CollectorName, NodeID
from elspeth.core.checkpoint.recovery import (
    GroupSatisfiabilityMode,
    check_group_satisfiability_resumable,
)
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding, GroupBindingRegistry
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.group_settlement import FailedGroup, GroupSettlementReads
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    collector_group_failures_table,
    group_losses_table,
    group_records_table,
    node_states_table,
    nodes_table,
    rows_table,
    token_lineage_frames_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.engine.barrier_coordination import BarrierIntakeCoordinator, BarrierJournalRestoreContext
from elspeth.engine.coalesce_executor import CoalesceExecutor
from elspeth.engine.executors.collector import CollectorExecutor
from tests.fixtures.factories import make_context
from tests.fixtures.group_lineage import (
    COALESCE_NODE_ID,
    EXPAND_GROUP,
    FORK_GROUP,
    NOW,
    OPENER_NODE_ID,
    RUN_ID,
    SOURCE_NODE_ID,
    ensure_expand_group_record,
    ensure_fork_group_record,
    payload_json,
    seed_expand_group,
    seed_fork_member,
    seed_loss,
    seed_run,
    terminalize,
)
from tests.fixtures.landscape import leader_member_token, leader_token_for, make_factory, make_landscape_db, recorded_read_ordinal
from tests.unit.core.landscape.test_scheduler_repository_group_losses import (
    _capture_sqlite_reads,
    _is_group_lineage_read,
    _is_group_witness_read,
    _replay_sqlite_read,
    _SqliteRead,
)
from tests.unit.engine.test_processor import _make_processor

# These fixtures exercise the ordinary settlement checks in both modes.
_both_modes = pytest.mark.parametrize(
    "mode",
    [
        pytest.param(GroupSatisfiabilityMode.ENTRY, id="entry"),
        pytest.param(GroupSatisfiabilityMode.TERMINAL, id="terminal"),
    ],
)

_FORK_BINDINGS = GroupBindingView(
    fork_branch_closers={"path_a": "merger", "path_b": "merger"},
    fork_branch_rosters={
        "path_a": ("path_a", "path_b"),
        "path_b": ("path_a", "path_b"),
    },
    scope_opener_closers={},
    coalesce_closer_nodes={"merger": COALESCE_NODE_ID},
    collector_closer_nodes={},
    require_all_collectors=frozenset(),
)
_UNBOUND = GroupBindingView(
    fork_branch_closers={},
    fork_branch_rosters={},
    scope_opener_closers={},
    coalesce_closer_nodes={},
    collector_closer_nodes={},
    require_all_collectors=frozenset(),
)
_SCOPE_BINDINGS = GroupBindingView(
    fork_branch_closers={},
    fork_branch_rosters={},
    scope_opener_closers={OPENER_NODE_ID: "page_stitcher"},
    coalesce_closer_nodes={},
    collector_closer_nodes={},
    require_all_collectors=frozenset(),
)
_COLLECTOR_NAME = "page_stitcher"
_COLLECTOR_NODE = "collector::page_stitcher"
_NESTED_COLLECTOR = replace(
    _FORK_BINDINGS,
    scope_opener_closers=_SCOPE_BINDINGS.scope_opener_closers,
    collector_closer_nodes={_COLLECTOR_NAME: _COLLECTOR_NODE},
    require_all_collectors=frozenset({_COLLECTOR_NAME}),
)
_ENCLOSING_MEMBER = LineageFrame(kind=FrameKind.FORK, group_id=FORK_GROUP, member_key="path_a")


def test_binding_view_refuses_a_closer_with_two_frame_kinds() -> None:
    with pytest.raises(AuditIntegrityError, match=r"both FORK and EXPAND.*merger"):
        replace(_FORK_BINDINGS, scope_opener_closers={OPENER_NODE_ID: "merger"})


def _seed_closed_fork_with_adopted_losses(db: LandscapeDB, *, arrived: bool) -> None:
    seed_run(db)
    factory = make_factory(db)
    root = factory.data_flow.create_token("row-1", coordination_token=leader_token_for(db, RUN_ID))
    for branch, token_id in (("path_a", "tok-a"), ("path_b", "tok-b")):
        seed_fork_member(db, token_id=token_id, member_key=branch)
        if arrived:
            _seed_arrival(db, token_id=token_id)
        terminalize(db, token_id)
        seed_loss(db, member_key=branch, token_id=token_id, adopted_epoch=1)
    ensure_fork_group_record(factory, run_id=RUN_ID, group_id=FORK_GROUP, opener_token_id=root.token_id)


@_both_modes
@pytest.mark.parametrize("corruption", ["no-frames", "opposite-kind", "unbound-closer"])
def test_group_gate_checks_losses_independently_of_frame_discovery(mode: GroupSatisfiabilityMode, corruption: str) -> None:
    db = make_landscape_db()
    # Independent arrivals ensure the unknown closer is the only reason for refusal.
    _seed_closed_fork_with_adopted_losses(db, arrived=corruption == "unbound-closer")
    assert check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode).check.can_resume
    closer = "unknown" if corruption == "unbound-closer" else "merger"
    with db.engine.begin() as conn:
        if corruption == "no-frames":
            conn.execute(delete(token_lineage_frames_table).where(token_lineage_frames_table.c.group_id == FORK_GROUP))
        elif corruption == "opposite-kind":
            conn.execute(
                update(token_lineage_frames_table)
                .where(token_lineage_frames_table.c.group_id == FORK_GROUP)
                .values(kind=FrameKind.EXPAND.value)
            )
        else:
            conn.execute(update(group_losses_table).where(group_losses_table.c.closer_name == "merger").values(closer_name=closer))

    with pytest.raises(AuditIntegrityError, match=rf"{RUN_ID}.*{closer}.*{FORK_GROUP}.*path_[ab].*tok-[ab]"):
        check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)


_TWO_COALESCES = replace(
    _FORK_BINDINGS,
    fork_branch_closers={**_FORK_BINDINGS.fork_branch_closers, "path_x": "other", "path_y": "other"},
    fork_branch_rosters={**_FORK_BINDINGS.fork_branch_rosters, "path_x": ("path_x", "path_y"), "path_y": ("path_x", "path_y")},
    coalesce_closer_nodes={"merger": COALESCE_NODE_ID, "other": "coalesce::other"},
)
_TWO_COLLECTORS = replace(
    _SCOPE_BINDINGS,
    scope_opener_closers={OPENER_NODE_ID: _COLLECTOR_NAME, "transform::other": "other_stitcher"},
    collector_closer_nodes={_COLLECTOR_NAME: _COLLECTOR_NODE, "other_stitcher": "collector::other"},
)


@_both_modes
@pytest.mark.parametrize("arrived", [True, False])
def test_gate_refuses_a_loss_filed_under_another_coalesce(mode: GroupSatisfiabilityMode, arrived: bool) -> None:
    db = make_landscape_db()
    _seed_closed_fork_with_adopted_losses(db, arrived=arrived)
    assert check_group_satisfiability_resumable(db, RUN_ID, _TWO_COALESCES, mode=mode).check.can_resume
    with db.engine.begin() as conn:
        moved = conn.execute(update(group_losses_table).where(group_losses_table.c.member_key == "path_a").values(closer_name="other"))
        assert moved.rowcount == 1

    with pytest.raises(AuditIntegrityError, match=rf"{FORK_GROUP}.*recorded at closer 'other'.*bound closer is 'merger'"):
        check_group_satisfiability_resumable(db, RUN_ID, _TWO_COALESCES, mode=mode)


@_both_modes
def test_gate_refuses_a_loss_filed_under_another_collector(mode: GroupSatisfiabilityMode) -> None:
    db = make_landscape_db()
    seed_run(db)
    (lost, live) = seed_expand_group(db, member_count=2)
    seed_loss(db, closer_name=_COLLECTOR_NAME, group_id=EXPAND_GROUP, member_key=lost, token_id=lost, adopted_epoch=1)
    assert check_group_satisfiability_resumable(db, RUN_ID, _TWO_COLLECTORS, mode=mode).check.can_resume
    with db.engine.begin() as conn:
        moved = conn.execute(update(group_losses_table).values(closer_name="other_stitcher"))
        assert moved.rowcount == 1

    with pytest.raises(
        AuditIntegrityError, match=rf"{EXPAND_GROUP}.*recorded at closer 'other_stitcher'.*bound closer is '{_COLLECTOR_NAME}'"
    ):
        check_group_satisfiability_resumable(db, RUN_ID, _TWO_COLLECTORS, mode=mode)
    assert live != lost


@_both_modes
def test_gate_refuses_a_member_key_no_writer_produces(mode: GroupSatisfiabilityMode) -> None:
    db = make_landscape_db()
    seed_run(db)
    members = seed_expand_group(db, member_count=2)
    assert check_group_satisfiability_resumable(db, RUN_ID, _SCOPE_BINDINGS, mode=mode).check.can_resume
    with db.engine.begin() as conn:
        # SQLite keeps a BLOB in a TEXT column. Its text form is a third, invented key.
        conn.exec_driver_sql("UPDATE token_lineage_frames SET member_key = CAST(member_key AS BLOB) WHERE member_key = ?", (members[0],))

    with pytest.raises(AuditIntegrityError, match=rf"{EXPAND_GROUP}.*invalid member_key"):
        check_group_satisfiability_resumable(db, RUN_ID, _SCOPE_BINDINGS, mode=mode)


@_both_modes
def test_empty_binding_view_allows_provenance_and_refuses_a_loss(mode: GroupSatisfiabilityMode) -> None:
    db = make_landscape_db()
    seed_run(db)
    factory = make_factory(db)
    root = factory.data_flow.create_token("row-1", coordination_token=leader_token_for(db, RUN_ID))
    seed_fork_member(db, token_id="tok-a", member_key="path_a")
    seed_fork_member(db, token_id="tok-b", member_key="path_b")
    ensure_fork_group_record(factory, run_id=RUN_ID, group_id=FORK_GROUP, opener_token_id=root.token_id)
    terminalize(db, "tok-a")
    terminalize(db, "tok-b")
    with db.engine.begin() as conn:
        conn.execute(delete(token_lineage_frames_table).where(token_lineage_frames_table.c.group_id == FORK_GROUP))

    assert check_group_satisfiability_resumable(db, RUN_ID, _UNBOUND, mode=mode).check.can_resume
    seed_loss(db, member_key="path_a", token_id="tok-a", adopted_epoch=1)
    with pytest.raises(AuditIntegrityError, match=r"merger.*path_a.*tok-a"):
        check_group_satisfiability_resumable(db, RUN_ID, _UNBOUND, mode=mode)


def _enqueue_journal_row(db: LandscapeDB, *, token_id: str, node_id: str) -> None:
    TokenSchedulerRepository(db.engine).enqueue_ready(
        token_id=token_id,
        row_id="row-1",
        node_id=node_id,
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload_json(),
        member_token=leader_member_token(make_factory(db), RUN_ID),
    )


def _seed_arrival(db: LandscapeDB, *, token_id: str) -> None:
    """Journal evidence that the member's token reached the coalesce closer:
    addressed to it AND held there (``barrier_blocked_at``, the stamp only
    ``mark_blocked`` writes). The address alone is the member's binding,
    present from creation; the hold stamp is what proves arrival."""
    _enqueue_journal_row(db, token_id=token_id, node_id=COALESCE_NODE_ID)
    with db.engine.begin() as conn:
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.token_id == token_id)
            .values(coalesce_name="merger", barrier_key="merger", barrier_blocked_at=NOW)
        )


@_both_modes
class TestForkGroups:
    def test_both_members_live_is_satisfiable(self, mode: GroupSatisfiabilityMode) -> None:
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-a", member_key="path_a")
        seed_fork_member(db, token_id="tok-b", member_key="path_b")
        gate = check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)
        assert gate.check.can_resume
        assert gate.unsatisfiable_members == ()

    def test_terminal_member_without_loss_or_arrival_refuses_naming_the_member(self, mode: GroupSatisfiabilityMode) -> None:
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-a", member_key="path_a")
        seed_fork_member(db, token_id="tok-b", member_key="path_b")
        terminalize(db, "tok-b")
        gate = check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)
        assert not gate.check.can_resume
        assert len(gate.unsatisfiable_members) == 1
        member = gate.unsatisfiable_members[0]
        assert member.closer_name == "merger"
        assert member.group_id == FORK_GROUP
        assert member.member_key == "path_b"
        assert member.kind is FrameKind.FORK
        # Exact-reason refusal (spec §9 row 5: "prefer exact-reason refusal").
        assert gate.check.reason is not None
        assert gate.check.cause is ResumeRefusalCause.GROUP_UNSATISFIABLE
        for needle in ("merger", FORK_GROUP, "path_b", "group_losses"):
            assert needle in gate.check.reason

    def test_group_losses_row_settles_the_member_adopted_or_not(self, mode: GroupSatisfiabilityMode) -> None:
        for adopted_epoch in (None, 7):
            db = make_landscape_db()
            seed_run(db)
            seed_fork_member(db, token_id="tok-a", member_key="path_a")
            seed_fork_member(db, token_id="tok-b", member_key="path_b")
            terminalize(db, "tok-b")
            seed_loss(db, member_key="path_b", token_id="tok-b", adopted_epoch=adopted_epoch)
            gate = check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)
            assert gate.check.can_resume, f"adopted_epoch={adopted_epoch} must not filter the loss read"

    def test_arrived_terminal_member_is_settled(self, mode: GroupSatisfiabilityMode) -> None:
        """A consumed member of a closed group: terminal, no loss, journal row at the closer."""
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-a", member_key="path_a")
        seed_fork_member(db, token_id="tok-b", member_key="path_b")
        _seed_arrival(db, token_id="tok-a")
        _seed_arrival(db, token_id="tok-b")
        terminalize(db, "tok-a")
        terminalize(db, "tok-b")
        gate = check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)
        assert gate.check.can_resume

    def test_unbound_fork_group_never_refuses(self, mode: GroupSatisfiabilityMode) -> None:
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-a", member_key="path_a")
        terminalize(db, "tok-a")
        gate = check_group_satisfiability_resumable(db, RUN_ID, _UNBOUND, mode=mode)
        assert gate.check.can_resume

    def test_declared_roster_member_never_minted_refuses(self, mode: GroupSatisfiabilityMode) -> None:
        """Fail-closed: a declared branch with no frames rows can never settle either."""
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-a", member_key="path_a")
        terminalize(db, "tok-a")
        _seed_arrival(db, token_id="tok-a")
        gate = check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)
        assert not gate.check.can_resume
        assert [m.member_key for m in gate.unsatisfiable_members] == ["path_b"]

    @pytest.mark.parametrize("missing_frame", [True, False], ids=["missing-frame", "swapped-token"])
    def test_loss_must_name_the_minted_fork_member(self, mode: GroupSatisfiabilityMode, missing_frame: bool) -> None:
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-a", member_key="path_a")
        seed_fork_member(db, token_id="tok-b", member_key="path_b")
        if missing_frame:
            with db.engine.begin() as conn:
                conn.execute(delete(token_lineage_frames_table).where(token_lineage_frames_table.c.token_id == "tok-b"))
        seed_loss(db, member_key="path_a", token_id="tok-a", adopted_epoch=1)
        seed_loss(db, member_key="path_b", token_id="tok-b" if missing_frame else "tok-a", adopted_epoch=None)

        with pytest.raises(AuditIntegrityError, match=r"path_b.*no matching minted lineage frame"):
            check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)

    def test_mixed_binding_within_one_group_is_integrity_error(self, mode: GroupSatisfiabilityMode) -> None:
        """Ruling 23 whole-roster: one group half-bound is corrupt config/audit state."""
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-a", member_key="path_a")
        seed_fork_member(db, token_id="tok-b", member_key="path_b")
        half_bound = GroupBindingView(
            fork_branch_closers={"path_a": "merger"},
            fork_branch_rosters={"path_a": ("path_a", "path_b")},
            scope_opener_closers={},
            coalesce_closer_nodes={"merger": COALESCE_NODE_ID},
            collector_closer_nodes={},
            require_all_collectors=frozenset(),
        )
        with pytest.raises(AuditIntegrityError, match="whole-roster"):
            check_group_satisfiability_resumable(db, RUN_ID, half_bound, mode=mode)


@_both_modes
class TestExpandGroups:
    def test_bound_expand_member_terminal_unsettled_refuses(self, mode: GroupSatisfiabilityMode) -> None:
        db = make_landscape_db()
        seed_run(db)
        members = seed_expand_group(db, member_count=2)
        terminalize(db, members[0])
        gate = check_group_satisfiability_resumable(db, RUN_ID, _SCOPE_BINDINGS, mode=mode)
        assert not gate.check.can_resume
        member = gate.unsatisfiable_members[0]
        assert member.kind is FrameKind.EXPAND
        assert member.closer_name == "page_stitcher"
        assert member.member_key == members[0]

    def test_unbound_expand_group_is_inert(self, mode: GroupSatisfiabilityMode) -> None:
        db = make_landscape_db()
        seed_run(db)
        members = seed_expand_group(db, member_count=2)
        terminalize(db, members[0])
        gate = check_group_satisfiability_resumable(db, RUN_ID, _UNBOUND, mode=mode)
        assert gate.check.can_resume

    def test_arrived_collector_member_is_settled_via_collector_name(self, mode: GroupSatisfiabilityMode) -> None:
        """A flushed collector member: terminal, no loss, journal row whose
        collector_name (NOT bare barrier_key — WS4 formats collector
        barrier_key as 'collector:<name>:<group-id>') names the closer.

        barrier_key is deliberately NULL so this test discriminates the
        collector_name disjunct ALONE — with the compound key present the
        barrier_key disjunct rescues the row and a deleted collector_name
        disjunct survives green (measured: mutant MB4's first round)."""
        db = make_landscape_db()
        seed_run(db)
        members = seed_expand_group(db, member_count=1)
        _enqueue_journal_row(db, token_id=members[0], node_id=OPENER_NODE_ID)
        with db.engine.begin() as conn:
            conn.execute(
                update(token_work_items_table)
                .where(token_work_items_table.c.token_id == members[0])
                .values(collector_name="page_stitcher", barrier_key=None, barrier_blocked_at=NOW)
            )
        terminalize(db, members[0])
        gate = check_group_satisfiability_resumable(db, RUN_ID, _SCOPE_BINDINGS, mode=mode)
        assert gate.check.can_resume, f"collector_name disjunct missing: {gate.check.reason}"

    def test_arrived_collector_member_settles_via_compound_barrier_key_alone(self, mode: GroupSatisfiabilityMode) -> None:
        """The compound-key disjunct in its own right: a row whose cursor
        column is somehow unset but whose barrier_key carries the WS4
        compound address still counts as arrived — the gate calls
        collector_barrier_key rather than re-deriving the format."""
        db = make_landscape_db()
        seed_run(db)
        members = seed_expand_group(db, member_count=1)
        _enqueue_journal_row(db, token_id=members[0], node_id=OPENER_NODE_ID)
        with db.engine.begin() as conn:
            conn.execute(
                update(token_work_items_table)
                .where(token_work_items_table.c.token_id == members[0])
                .values(
                    collector_name=None,
                    barrier_key=collector_barrier_key("page_stitcher", EXPAND_GROUP),
                    barrier_blocked_at=NOW,
                )
            )
        terminalize(db, members[0])
        gate = check_group_satisfiability_resumable(db, RUN_ID, _SCOPE_BINDINGS, mode=mode)
        assert gate.check.can_resume, f"compound barrier_key disjunct missing: {gate.check.reason}"

    def test_bound_but_never_held_member_is_unsatisfiable(self, mode: GroupSatisfiabilityMode) -> None:
        """elspeth-76e936568e — the hole the gate had. A member that died
        INSIDE the region before reaching its collector: its only journal
        row sits at the in-region node, stamped with the collector's full
        binding address (collector_name AND the compound barrier_key, exactly
        as the engine stamps every in-region work item at creation), but
        ``barrier_blocked_at`` is NULL because it was never held at the
        barrier; terminal; no group_losses row. The old arrived limb matched
        the address and called this settled, so a run — or a resume — over
        it converged with the group never closed. It is unsatisfiable on the
        gate's own definition and must be named as such.

        Mutation oracle for the limb: drop the ``barrier_blocked_at`` condition
        and this goes green for the wrong reason. Measured against real runs
        2026-09-05: a released member and a diverted member carry IDENTICAL
        address columns; only the hold stamp differs."""
        db = make_landscape_db()
        seed_run(db)
        members = seed_expand_group(db, member_count=1)
        _enqueue_journal_row(db, token_id=members[0], node_id=OPENER_NODE_ID)
        with db.engine.begin() as conn:
            conn.execute(
                update(token_work_items_table)
                .where(token_work_items_table.c.token_id == members[0])
                .values(
                    collector_name="page_stitcher",
                    barrier_key=collector_barrier_key("page_stitcher", EXPAND_GROUP),
                    barrier_blocked_at=None,
                )
            )
        terminalize(db, members[0])
        gate = check_group_satisfiability_resumable(db, RUN_ID, _SCOPE_BINDINGS, mode=mode)
        assert not gate.check.can_resume
        assert len(gate.unsatisfiable_members) == 1
        member = gate.unsatisfiable_members[0]
        assert (member.closer_name, member.group_id, member.member_key, member.kind) == (
            "page_stitcher",
            EXPAND_GROUP,
            members[0],
            FrameKind.EXPAND,
        )

    def test_empty_expand_group_is_vacuously_satisfiable(self, mode: GroupSatisfiabilityMode) -> None:
        db = make_landscape_db()
        seed_run(db)
        seed_expand_group(db, member_count=0)
        gate = check_group_satisfiability_resumable(db, RUN_ID, _SCOPE_BINDINGS, mode=mode)
        assert gate.check.can_resume

    def test_member_count_mismatch_is_integrity_error(self, mode: GroupSatisfiabilityMode) -> None:
        db = make_landscape_db()
        seed_run(db)
        seed_expand_group(db, member_count=2)
        with db.engine.begin() as conn:
            conn.execute(update(group_records_table).where(group_records_table.c.group_id == EXPAND_GROUP).values(member_count=3))
        with pytest.raises(AuditIntegrityError, match="member_count"):
            check_group_satisfiability_resumable(db, RUN_ID, _SCOPE_BINDINGS, mode=mode)


@pytest.fixture
def nested_collector() -> tuple[LandscapeDB, list[str]]:
    return _seed_nested_collector(member_count=2)


@pytest.fixture
def empty_nested_collector() -> LandscapeDB:
    db, _ = _seed_nested_collector(member_count=0, terminal_opener=False)
    return db


def _seed_nested_collector(
    *, member_count: int, terminal_opener: bool = True, db: LandscapeDB | None = None
) -> tuple[LandscapeDB, list[str]]:
    """A bound collector inside path_a, with no enclosing loss or collector node completion."""
    if db is None:
        db = make_landscape_db()
    seed_run(db)
    with db.engine.begin() as conn:
        conn.execute(insert(tokens_table).values(token_id="tok-root", row_id="row-1", run_id=RUN_ID, created_at=NOW))
        conn.execute(
            insert(nodes_table).values(
                run_id=RUN_ID,
                node_id=_COLLECTOR_NODE,
                plugin_name="test",
                node_type=NodeType.COLLECTOR.value,
                plugin_version="1.0",
                determinism="deterministic",
                config_hash="0" * 64,
                config_json="{}",
                registered_at=NOW,
            )
        )
    ensure_fork_group_record(make_factory(db), run_id=RUN_ID, group_id=FORK_GROUP, opener_token_id="tok-root")
    seed_fork_member(db, token_id="tok-b", member_key="path_b")
    members = seed_expand_group(db, member_count=member_count, opener_path=(_ENCLOSING_MEMBER,))
    for token_id in ["tok-root", *members]:
        terminalize(db, token_id)
    if terminal_opener:
        terminalize(db, "tok-opener")
    return db, members


def _lose_collector_members(db: LandscapeDB, members: list[str]) -> None:
    for member in members:
        seed_loss(db, member_key=member, token_id=member, adopted_epoch=None, closer_name=_COLLECTOR_NAME, group_id=EXPAND_GROUP)


def _record_collector_failure(db: LandscapeDB, reason: CollectorGroupFailureReason) -> None:
    with db.engine.begin() as conn:
        conn.execute(
            insert(collector_group_failures_table).values(
                run_id=RUN_ID,
                group_id=EXPAND_GROUP,
                collector_node_id=_COLLECTOR_NODE,
                failure_reason=reason.value,
                recorded_at=NOW,
            )
        )


def _nested_collector_registry() -> GroupBindingRegistry:
    return GroupBindingRegistry(
        bindings=(
            GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID("gate::fork"),
                opener_name="fork",
                closer_node_id=NodeID(COALESCE_NODE_ID),
                closer_name="merger",
                closer_kind=CloserKind.COALESCE,
                policy="require_all",
                member_roster=("path_a", "path_b"),
            ),
            GroupBinding(
                kind=FrameKind.EXPAND,
                opener_node_id=NodeID(OPENER_NODE_ID),
                opener_name="exploder",
                closer_node_id=NodeID(_COLLECTOR_NODE),
                closer_name=_COLLECTOR_NAME,
                closer_kind=CloserKind.COLLECTOR,
                policy="require_all",
                member_roster=(),
            ),
        )
    )


def _nested_collector_intake(factory: RecorderFactory) -> BarrierIntakeCoordinator:
    return _make_processor(
        factory,
        run_id=RUN_ID,
        source_node_id=SOURCE_NODE_ID,
        coalesce_node_ids={CoalesceName("merger"): NodeID(COALESCE_NODE_ID)},
        group_bindings=_nested_collector_registry(),
    )._barrier_intake


def test_coalesce_restore_refuses_a_loss_with_an_expand_frame() -> None:
    db = make_landscape_db()
    seed_run(db)
    seed_fork_member(db, token_id="tok-a", member_key="path_a")
    seed_loss(db, member_key="path_a", token_id="tok-a", adopted_epoch=None)
    with db.engine.begin() as conn:
        conn.execute(
            update(token_lineage_frames_table).where(token_lineage_frames_table.c.token_id == "tok-a").values(kind=FrameKind.EXPAND.value)
        )
    factory = make_factory(db)
    coalesce = Mock(spec=CoalesceExecutor)
    before = factory.scheduler.list_group_losses(run_id=RUN_ID)

    with pytest.raises(AuditIntegrityError, match=r"merger.*fg-1.*path_a.*tok-a"):
        _make_processor(
            factory,
            run_id=RUN_ID,
            source_node_id=SOURCE_NODE_ID,
            coalesce_executor=coalesce,
            coalesce_node_ids={CoalesceName("merger"): NodeID(COALESCE_NODE_ID)},
            group_bindings=_nested_collector_registry(),
            barrier_restore=BarrierJournalRestoreContext(resume_checkpoint_id="checkpoint", barrier_scalars=None, batch_id_remap={}),
        )

    assert before and all(loss.adopted_epoch is None for loss in before)
    assert factory.scheduler.list_group_losses(run_id=RUN_ID) == before
    assert coalesce.mock_calls == []


def test_mixed_replay_checks_every_loss_before_adopting_any() -> None:
    db, members = _seed_nested_collector(member_count=1)
    (member,) = members
    _lose_collector_members(db, members)
    seed_loss(db, member_key="path_a", token_id="tok-opener", adopted_epoch=None)
    with db.engine.begin() as conn:
        conn.execute(
            update(token_lineage_frames_table)
            .where(token_lineage_frames_table.c.token_id == member, token_lineage_frames_table.c.group_id == EXPAND_GROUP)
            .values(kind=FrameKind.FORK.value)
        )
    factory = make_factory(db)
    coalesce = Mock(spec=CoalesceExecutor)
    coalesce.has_recorded_branch_loss.return_value = False
    coalesce.notify_branch_lost.return_value = None
    collector = Mock(spec=CollectorExecutor)
    collector.has_replayed_member_loss.return_value = False
    collector.notify_member_lost.return_value = None
    intake = _make_processor(
        factory,
        run_id=RUN_ID,
        source_node_id=SOURCE_NODE_ID,
        coalesce_executor=coalesce,
        coalesce_node_ids={CoalesceName("merger"): NodeID(COALESCE_NODE_ID)},
        collector_executor=collector,
        collector_node_ids={CollectorName(_COLLECTOR_NAME): NodeID(_COLLECTOR_NODE)},
        group_bindings=_nested_collector_registry(),
    )._barrier_intake
    before = factory.scheduler.list_group_losses(run_id=RUN_ID)
    ctx = make_context(run_id=RUN_ID)

    assert [loss.closer_name for loss in before] == ["merger", _COLLECTOR_NAME]
    assert all(loss.adopted_epoch is None for loss in before)
    with pytest.raises(AuditIntegrityError, match=rf"{_COLLECTOR_NAME}.*{EXPAND_GROUP}.*{member}"):
        intake.replay_durable_group_losses(ctx)

    assert factory.scheduler.list_group_losses(run_id=RUN_ID) == before
    assert coalesce.mock_calls == []
    assert collector.mock_calls == []


@pytest.fixture
def recorded_collector_failure(nested_collector: tuple[LandscapeDB, list[str]]) -> LandscapeDB:
    """Both minted collector members are lost, the failure is recorded, and path_a has no loss."""
    db, members = nested_collector
    _lose_collector_members(db, members)
    _record_collector_failure(db, CollectorGroupFailureReason.COLLECTOR_MISSING_MEMBERS)
    return db


class TestNestedCollectorRecovery:
    @_both_modes
    def test_unwritten_require_all_verdict_with_every_member_lost(
        self, nested_collector: tuple[LandscapeDB, list[str]], mode: GroupSatisfiabilityMode
    ) -> None:
        """The all-lost verdict read admits ENTRY when the collector has no verdict or completed node state."""
        db, members = nested_collector
        _lose_collector_members(db, members)
        factory = make_factory(db)
        record = factory.barrier_restore.get_group_record(run_id=RUN_ID, group_id=EXPAND_GROUP)
        assert record is not None
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        assert reads.all_lost_collector_owes_verdict(
            closer_name=_COLLECTOR_NAME, record=record, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore
        )

        gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_COLLECTOR, mode=mode)

        assert gate.check.can_resume is (mode is GroupSatisfiabilityMode.ENTRY)
        expected = [] if mode is GroupSatisfiabilityMode.ENTRY else [(FORK_GROUP, "path_a")]
        assert [(member.group_id, member.member_key) for member in gate.unsatisfiable_members] == expected

    def test_unwritten_verdict_with_an_unsettled_collector_member(self, nested_collector: tuple[LandscapeDB, list[str]]) -> None:
        db, members = nested_collector
        _lose_collector_members(db, members[:1])

        gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_COLLECTOR, mode=GroupSatisfiabilityMode.ENTRY)

        assert gate.check.cause is ResumeRefusalCause.GROUP_UNSATISFIABLE
        assert [(member.group_id, member.member_key) for member in gate.unsatisfiable_members] == [
            (FORK_GROUP, "path_a"),
            (EXPAND_GROUP, members[1]),
        ]
        assert gate.check.reason is not None
        assert f"group {EXPAND_GROUP!r} member {members[1]!r}" in gate.check.reason

    @_both_modes
    def test_best_effort_losing_every_member_owes_only_the_enclosing_loss(
        self, nested_collector: tuple[LandscapeDB, list[str]], mode: GroupSatisfiabilityMode
    ) -> None:
        db, members = nested_collector
        _lose_collector_members(db, members)
        bindings = replace(_NESTED_COLLECTOR, require_all_collectors=frozenset())

        gate = check_group_satisfiability_resumable(db, RUN_ID, bindings, mode=mode)

        assert gate.check.can_resume is (mode is GroupSatisfiabilityMode.ENTRY)
        expected = [] if mode is GroupSatisfiabilityMode.ENTRY else [(FORK_GROUP, "path_a")]
        assert [(member.group_id, member.member_key) for member in gate.unsatisfiable_members] == expected
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        record = factory.barrier_restore.get_group_record(run_id=RUN_ID, group_id=EXPAND_GROUP)
        assert record is not None
        assert not reads.all_lost_collector_owes_verdict(
            closer_name=_COLLECTOR_NAME, record=record, bindings=bindings, restore=factory.barrier_restore
        )
        assert reads.has_owed_group_failure(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore)
        (owed,) = reads.failed_groups(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore)
        assert owed.all_members_lost and owed.enclosing == _ENCLOSING_MEMBER

    @pytest.mark.parametrize("count", [0, 1])
    def test_best_effort_terminal_members_without_losses_are_not_a_complete_loss(
        self, nested_collector: tuple[LandscapeDB, list[str]], count: int
    ) -> None:
        db, members = nested_collector
        _lose_collector_members(db, members[:count])
        bindings = replace(_NESTED_COLLECTOR, require_all_collectors=frozenset())
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        gate = check_group_satisfiability_resumable(db, RUN_ID, bindings, mode=GroupSatisfiabilityMode.ENTRY)
        assert gate.check.cause is ResumeRefusalCause.GROUP_UNSATISFIABLE
        assert (FORK_GROUP, "path_a") in [(member.group_id, member.member_key) for member in gate.unsatisfiable_members]
        assert reads.failed_groups(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore) == ()

    @pytest.mark.parametrize("conflict", ["failure", "opener", "arrival", "reason", "token", "none"])
    def test_best_effort_all_lost_delivery_requires_consistent_evidence(
        self, nested_collector: tuple[LandscapeDB, list[str]], conflict: str
    ) -> None:
        db, members = nested_collector
        _lose_collector_members(db, members)
        bindings = replace(_NESTED_COLLECTOR, require_all_collectors=frozenset(), enclosing_fork_closers={_COLLECTOR_NAME: "merger"})
        seed_loss(
            db,
            member_key="path_a",
            token_id=members[0] if conflict == "token" else "tok-opener",
            reason="group_failed" if conflict == "reason" else "all_members_lost",
            adopted_epoch=1,
        )
        if conflict == "failure":
            _record_collector_failure(db, CollectorGroupFailureReason.COLLECTOR_MISSING_MEMBERS)
        if conflict in ("opener", "arrival"):
            with db.engine.begin() as conn:
                conn.execute(
                    insert(node_states_table).values(
                        state_id="collector-state",
                        token_id="tok-opener" if conflict == "opener" else members[0],
                        run_id=RUN_ID,
                        node_id=_COLLECTOR_NODE,
                        step_index=3,
                        attempt=0,
                        claim_first_attempt=0,
                        status="open",
                        input_hash="0" * 64,
                        started_at=NOW,
                    )
                )
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        if conflict == "none":
            assert reads.failed_groups(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore) == ()
        else:
            diagnostic = {"reason": "reason", "token": "opener"}.get(conflict, "all-lost")
            with pytest.raises(AuditIntegrityError, match=diagnostic):
                reads.failed_groups(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore)

    @pytest.mark.parametrize("prune", [False, True])
    @pytest.mark.parametrize("reason", ["all_members_lost", "group_failed"])
    def test_best_effort_plugin_failure_requires_a_failure_delivery(
        self, nested_collector: tuple[LandscapeDB, list[str]], prune: bool, reason: str
    ) -> None:
        db, members = nested_collector
        _lose_collector_members(db, members[:1])
        _record_collector_failure(db, CollectorGroupFailureReason.COLLECTOR_TRANSFORM_ERROR)
        seed_loss(db, member_key="path_a", token_id="tok-opener", reason=reason, adopted_epoch=1)
        bindings = replace(
            _NESTED_COLLECTOR,
            require_all_collectors=frozenset(),
            enclosing_fork_closers={_COLLECTOR_NAME: "merger"} if prune else None,
        )
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        if reason == "group_failed":
            assert reads.failed_groups(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore) == ()
        else:
            with pytest.raises(AuditIntegrityError, match="reason"):
                reads.failed_groups(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore)

    def test_best_effort_delivered_loss_must_still_have_a_unique_opener(self, nested_collector: tuple[LandscapeDB, list[str]]) -> None:
        db, members = nested_collector
        _lose_collector_members(db, members)
        seed_loss(db, member_key="path_a", token_id="tok-opener", reason="all_members_lost", adopted_epoch=1)
        seed_fork_member(db, token_id="second-carrier", member_key="path_a")
        bindings = replace(_NESTED_COLLECTOR, require_all_collectors=frozenset(), enclosing_fork_closers={_COLLECTOR_NAME: "merger"})
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        with pytest.raises(AuditIntegrityError, match="exactly one live token"):
            reads.failed_groups(run_id=RUN_ID, bindings=bindings, restore=factory.barrier_restore)

    def test_recorded_collector_failure_admits_entry(self, nested_collector: tuple[LandscapeDB, list[str]]) -> None:
        """``_failure_on_record`` admits the member before the unwritten-verdict check."""
        db, members = nested_collector
        _lose_collector_members(db, members)
        with db.engine.begin() as conn:
            conn.execute(
                insert(collector_group_failures_table).values(
                    run_id=RUN_ID,
                    group_id=EXPAND_GROUP,
                    collector_node_id=_COLLECTOR_NODE,
                    failure_reason=CollectorGroupFailureReason.COLLECTOR_MISSING_MEMBERS.value,
                    recorded_at=NOW,
                )
            )

        gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_COLLECTOR, mode=GroupSatisfiabilityMode.ENTRY)

        assert gate.check.can_resume
        assert gate.unsatisfiable_members == ()

    def test_recorded_collector_failure_owes_no_new_verdict(self, recorded_collector_failure: LandscapeDB) -> None:
        """The C3 store has an all-lost roster and a stored verdict, through the verdict read alone."""
        factory = make_factory(recorded_collector_failure)
        record = factory.barrier_restore.get_group_record(run_id=RUN_ID, group_id=EXPAND_GROUP)
        assert record is not None
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)

        assert not reads.all_lost_collector_owes_verdict(
            closer_name=_COLLECTOR_NAME, record=record, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore
        )

    def test_missing_collector_members_still_owe_enclosing_loss(self, recorded_collector_failure: LandscapeDB) -> None:
        """A recorded two-member failure with both members lost is still an escalation candidate."""
        factory = make_factory(recorded_collector_failure)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)

        (failed,) = reads.failed_groups(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore)

        assert (failed.closer_name, failed.group_id, failed.enclosing_closer_name, failed.enclosing) == (
            _COLLECTOR_NAME,
            EXPAND_GROUP,
            "merger",
            _ENCLOSING_MEMBER,
        )

        intake = _nested_collector_intake(factory)
        intake._repark_restored_group_failures()
        intake._stage_pending_escalations()

        (loss,) = factory.scheduler.list_group_losses(run_id=RUN_ID, closer_names=frozenset({"merger"}), group_id=FORK_GROUP)
        assert (loss.member_key, loss.token_id, loss.reason) == ("path_a", "tok-opener", "group_failed")

    @pytest.mark.parametrize(("declared", "minted"), [(2, 0), (0, 1)], ids=["missing-frames", "unexpected-frame"])
    def test_empty_expansion_verdict_checks_member_count_first(self, declared: int, minted: int) -> None:
        """The opener carries path_a without a loss, so both readers reach the corrupt roster."""
        db, _ = _seed_nested_collector(member_count=minted)
        _record_collector_failure(db, CollectorGroupFailureReason.EMPTY_EXPANSION)
        with db.engine.begin() as conn:
            conn.execute(update(group_records_table).where(group_records_table.c.group_id == EXPAND_GROUP).values(member_count=declared))
        diagnostic = (
            rf"Expand group {EXPAND_GROUP!r} in run {RUN_ID!r}: group_records\.member_count={declared} "
            rf"but {minted} distinct member frames exist"
        )
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)

        with pytest.raises(AuditIntegrityError, match=diagnostic):
            reads.failed_groups(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore)
        with pytest.raises(AuditIntegrityError, match=diagnostic):
            reads.member_recoverable(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore, member=_ENCLOSING_MEMBER)

    @pytest.mark.parametrize(
        ("reason", "declared"),
        [(CollectorGroupFailureReason.EMPTY_EXPANSION, 2), (CollectorGroupFailureReason.COLLECTOR_MISSING_MEMBERS, 0)],
        ids=["empty-reason-with-members", "missing-members-reason-with-empty-roster"],
    )
    def test_collector_failure_reason_must_agree_with_declared_count(self, reason: CollectorGroupFailureReason, declared: int) -> None:
        """Declared and minted counts agree, all minted members are lost, and path_a has no loss."""
        db, members = _seed_nested_collector(member_count=declared)
        _lose_collector_members(db, members)
        _record_collector_failure(db, reason)
        diagnostic = (
            rf"Collector group {EXPAND_GROUP!r} in run {RUN_ID!r}: failure reason {reason.value!r} "
            rf"disagrees with group_records\.member_count={declared}"
        )
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)

        with pytest.raises(AuditIntegrityError, match=diagnostic):
            reads.failed_groups(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore)
        with pytest.raises(AuditIntegrityError, match=diagnostic):
            reads.member_recoverable(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore, member=_ENCLOSING_MEMBER)

    def test_empty_expansion_verdict_stages_no_enclosing_loss(self, empty_nested_collector: LandscapeDB) -> None:
        """A valid empty verdict precedes the live opener's outcome and its enclosing path_a loss."""
        db = empty_nested_collector
        _record_collector_failure(db, CollectorGroupFailureReason.EMPTY_EXPANSION)
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        intake = _nested_collector_intake(factory)

        candidates = reads.failed_groups(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore)
        intake._repark_restored_group_failures()
        intake._stage_pending_escalations()

        assert not factory.barrier_restore.has_group_member_loss(
            run_id=RUN_ID, closer_name="merger", group_id=FORK_GROUP, member_key="path_a"
        )
        assert candidates == ()

    def test_terminal_empty_expansion_opener_without_enclosing_loss_refuses_entry(self, empty_nested_collector: LandscapeDB) -> None:
        """The valid empty verdict and the opener's terminal filter outcome precede the path_a loss."""
        db = empty_nested_collector
        _record_collector_failure(db, CollectorGroupFailureReason.EMPTY_EXPANSION)
        factory = make_factory(db)
        factory.data_flow.record_token_outcome_leader(
            coordination_token=leader_token_for(db, RUN_ID),
            ref=TokenRef(token_id="tok-opener", run_id=RUN_ID),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.FILTER_DROPPED,
        )
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)

        recoverable = reads.member_recoverable(
            run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore, member=_ENCLOSING_MEMBER
        )
        gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_COLLECTOR, mode=GroupSatisfiabilityMode.ENTRY)
        candidates = reads.failed_groups(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore)

        assert not recoverable
        assert not gate.check.can_resume
        assert gate.check.cause is ResumeRefusalCause.GROUP_UNSATISFIABLE
        assert [(member.group_id, member.member_key) for member in gate.unsatisfiable_members] == [(FORK_GROUP, "path_a")]
        assert candidates == ()

    def test_corrupt_collector_member_count_fails_closed(self, nested_collector: tuple[LandscapeDB, list[str]]) -> None:
        db, members = nested_collector
        _lose_collector_members(db, members)
        with db.engine.begin() as conn:
            conn.execute(update(group_records_table).where(group_records_table.c.group_id == EXPAND_GROUP).values(member_count=3))
        diagnostic = rf"Expand group {EXPAND_GROUP!r} in run {RUN_ID!r}: group_records\.member_count=3 but 2 distinct member frames exist"
        factory = make_factory(db)
        reads = GroupSettlementReads(
            execution=factory.execution, data_flow=factory.data_flow, scheduler=TokenSchedulerRepository(db.engine)
        )

        # Exercise the entry read itself, since the gate's initial roster scan
        # also detects the mismatch and would mask a regression in this path.
        with pytest.raises(AuditIntegrityError, match=diagnostic):
            reads.member_recoverable(
                run_id=RUN_ID,
                bindings=_NESTED_COLLECTOR,
                restore=factory.barrier_restore,
                member=LineageFrame(kind=FrameKind.FORK, group_id=FORK_GROUP, member_key="path_a"),
            )
        with pytest.raises(AuditIntegrityError, match=diagnostic):
            check_group_satisfiability_resumable(db, RUN_ID, _NESTED_COLLECTOR, mode=GroupSatisfiabilityMode.ENTRY)


@_both_modes
class TestForkGroupMembership:
    def test_each_bound_group_is_judged_on_its_own_members_only(self, mode: GroupSatisfiabilityMode) -> None:
        """Two bound groups share branch names; a terminal member of one never taints the other."""
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-1a", member_key="path_a", group_id="fork-1")
        seed_fork_member(db, token_id="tok-2a", member_key="path_a", group_id="fork-2")
        seed_fork_member(db, token_id="tok-1b", member_key="path_b", group_id="fork-1")
        seed_fork_member(db, token_id="tok-2b", member_key="path_b", group_id="fork-2")
        terminalize(db, "tok-2b")
        gate = check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)
        assert [(member.group_id, member.member_key) for member in gate.unsatisfiable_members] == [("fork-2", "path_b")]

    def test_whole_roster_closure_is_judged_per_group(self, mode: GroupSatisfiabilityMode) -> None:
        """An unbound member in one group is an integrity error even when another group is clean."""
        db = make_landscape_db()
        seed_run(db)
        seed_fork_member(db, token_id="tok-1a", member_key="path_a", group_id="fork-1")
        seed_fork_member(db, token_id="tok-1b", member_key="path_b", group_id="fork-1")
        seed_fork_member(db, token_id="tok-2a", member_key="path_a", group_id="fork-2")
        seed_fork_member(db, token_id="tok-2x", member_key="unbound_branch", group_id="fork-2")
        with pytest.raises(AuditIntegrityError, match=r"'fork-2'.*unbound_branch"):
            check_group_satisfiability_resumable(db, RUN_ID, _FORK_BINDINGS, mode=mode)


_NESTED_FORKS = (
    ("merge_outer", "root", ("outer_a", "outer_b")),
    ("merge_inner", "outer_a", ("inner_a1", "inner_a2")),
    ("merge_deep_x", "inner_a1", ("deep_x1", "deep_x2")),
    ("merge_deep_y", "inner_a2", ("deep_y1", "deep_y2")),
)
_NESTED_FORK_BINDINGS = GroupBindingView(
    fork_branch_closers={member: closer for closer, _opener, roster in _NESTED_FORKS for member in roster},
    fork_branch_rosters={member: roster for _closer, _opener, roster in _NESTED_FORKS for member in roster},
    scope_opener_closers={},
    coalesce_closer_nodes={closer: f"coalesce::{closer}" for closer, _opener, _roster in _NESTED_FORKS},
    collector_closer_nodes={},
    require_all_collectors=frozenset(),
)


def _seed_two_level_forks(db: LandscapeDB, *, row_id: str, open_inner: bool) -> None:
    factory = make_factory(db)
    leader = leader_token_for(db, RUN_ID)
    parent = f"{row_id}-root"
    factory.data_flow.create_token(row_id, coordination_token=leader, token_id=parent)
    for closer, _opener, roster in _NESTED_FORKS[: 2 if open_inner else 1]:
        group_id = f"{row_id}-{closer}"
        outer_path = factory.data_flow.load_lineage_paths(RUN_ID, [parent])[parent]
        ensure_fork_group_record(factory, run_id=RUN_ID, group_id=group_id, opener_token_id=parent)
        for arm in roster:
            factory.data_flow.create_token(
                row_id,
                coordination_token=leader,
                token_id=f"{row_id}-{arm}",
                lineage_path=(*outer_path, LineageFrame(kind=FrameKind.FORK, group_id=group_id, member_key=arm)),
            )
        with db.engine.begin() as conn:
            conn.execute(
                insert(token_parents_table),
                [
                    {"token_id": f"{row_id}-{arm}", "parent_token_id": parent, "run_id": RUN_ID, "ordinal": ordinal}
                    for ordinal, arm in enumerate(roster)
                ],
            )
        factory.data_flow.record_token_outcome_leader(
            coordination_token=leader,
            ref=TokenRef(token_id=parent, run_id=RUN_ID),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.FORK_PARENT,
        )
        parent = f"{row_id}-{roster[0]}"


def _nested_fork_intake(factory: RecorderFactory) -> BarrierIntakeCoordinator:
    registry = GroupBindingRegistry(
        bindings=tuple(
            GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID(f"gate::{closer}"),
                opener_name=opener,
                closer_node_id=NodeID(_NESTED_FORK_BINDINGS.coalesce_closer_nodes[closer]),
                closer_name=closer,
                closer_kind=CloserKind.COALESCE,
                policy="require_all",
                member_roster=roster,
            )
            for closer, opener, roster in _NESTED_FORKS
        )
    )
    return _make_processor(factory, run_id=RUN_ID, source_node_id=SOURCE_NODE_ID, group_bindings=registry)._barrier_intake


class TestStoredForkFailure:
    @pytest.fixture
    def failed_inner_fork(self) -> tuple[LandscapeDB, str]:
        db = make_landscape_db()
        seed_run(db)
        _seed_two_level_forks(db, row_id="row-1", open_inner=True)
        inner = "row-1-merge_inner"
        for arm in ("inner_a1", "inner_a2"):
            terminalize(db, f"row-1-{arm}")
            seed_loss(db, member_key=arm, token_id=f"row-1-{arm}", adopted_epoch=1, closer_name="merge_inner", group_id=inner)
        return db, inner

    @pytest.mark.parametrize("path", ["staging", "repark", "count"])
    def test_group_opener_must_agree_with_its_member_witness(self, failed_inner_fork: tuple[LandscapeDB, str], path: str) -> None:
        db, inner = failed_inner_fork
        with db.engine.begin() as conn:
            conn.execute(
                insert(rows_table).values(
                    row_id="row-2",
                    run_id=RUN_ID,
                    source_node_id=SOURCE_NODE_ID,
                    row_index=1,
                    source_row_index=1,
                    ingest_sequence=1,
                    source_read_ordinal=recorded_read_ordinal(),
                    source_data_hash="1" * 64,
                    created_at=NOW,
                )
            )
        _seed_two_level_forks(db, row_id="row-2", open_inner=False)
        with db.engine.begin() as conn:
            conn.execute(update(group_records_table).where(group_records_table.c.group_id == inner).values(opener_token_id="row-2-outer_a"))

        self._assert_escalation_refused(
            db,
            inner=inner,
            path=path,
            diagnostic=rf"Group {inner!r}.*token 'row-1-inner_a1' lineage prefix disagrees with opener 'row-2-outer_a'",
        )

    @pytest.mark.parametrize("path", ["staging", "repark", "count"])
    def test_enclosing_frame_must_resolve_to_its_failed_group_opener(self, failed_inner_fork: tuple[LandscapeDB, str], path: str) -> None:
        db, inner = failed_inner_fork
        factory = make_factory(db)
        opener = "row-1-outer_a"
        successor = "row-1-inner-successor"
        (enclosing,) = factory.data_flow.load_lineage_paths(RUN_ID, [opener])[opener]

        # Simulate a successor minted from the inner members despite the stored failure.
        # Its parent links supersede the opener at the same enclosing frame.
        factory.data_flow.create_token(
            "row-1", coordination_token=leader_token_for(db, RUN_ID), token_id=successor, lineage_path=(enclosing,)
        )
        with db.engine.begin() as conn:
            conn.execute(
                insert(token_parents_table),
                [
                    {"token_id": successor, "parent_token_id": parent, "run_id": RUN_ID, "ordinal": ordinal}
                    for ordinal, parent in enumerate(("row-1-inner_a1", "row-1-inner_a2"))
                ],
            )

        self._assert_escalation_refused(
            db,
            inner=inner,
            path=path,
            diagnostic=rf"failed group {inner!r}.*enclosing frame .* is {successor!r}, but the failed group's opener is {opener!r}",
        )

    @staticmethod
    def _assert_escalation_refused(db: LandscapeDB, *, inner: str, path: str, diagnostic: str) -> None:
        intake = _nested_fork_intake(make_factory(db))
        if path != "repark":
            intake.note_group_failed(closer_name="merge_inner", group_id=inner, reason="all_members_lost")
        check = {
            "staging": intake._stage_pending_escalations,
            "repark": intake._repark_restored_group_failures,
            "count": intake.count_parked_group_failures,
        }[path]
        with pytest.raises(AuditIntegrityError, match=diagnostic):
            check()
        with db.engine.connect() as conn:
            assert conn.execute(select(group_losses_table.c.loss_id).where(group_losses_table.c.closer_name == "merge_outer")).all() == []

    @pytest.mark.parametrize("missing_frame", [True, False], ids=["missing-frame", "swapped-token"])
    @pytest.mark.parametrize("path", ["roster", "repark"])
    def test_closed_roster_requires_a_minted_frame_for_each_loss(self, missing_frame: bool, path: str) -> None:
        db = make_landscape_db()
        seed_run(db)
        _seed_two_level_forks(db, row_id="row-1", open_inner=True)
        first, second = "row-1-inner_a1", "row-1-inner_a2"
        group_id = "row-1-merge_inner"
        if missing_frame:
            with db.engine.begin() as conn:
                conn.execute(
                    delete(token_lineage_frames_table).where(
                        token_lineage_frames_table.c.token_id == second, token_lineage_frames_table.c.group_id == group_id
                    )
                )
        seed_loss(db, member_key="inner_a1", token_id=first, adopted_epoch=1, closer_name="merge_inner", group_id=group_id)
        seed_loss(
            db,
            member_key="inner_a2",
            token_id=second if missing_frame else first,
            adopted_epoch=1,
            closer_name="merge_inner",
            group_id=group_id,
        )
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)

        if path == "repark":
            intake = _nested_fork_intake(factory)
            with pytest.raises(AuditIntegrityError, match=r"inner_a2.*no matching minted lineage frame"):
                intake._repark_restored_group_failures()
        else:
            with pytest.raises(AuditIntegrityError, match=r"inner_a2.*no matching minted lineage frame"):
                reads.roster_settled(
                    run_id=RUN_ID, closer_name="merge_inner", group_id=group_id, kind=FrameKind.FORK, fork_roster=("inner_a1", "inner_a2")
                )

    def test_flat_fork_skips_the_failure_scan(self) -> None:
        db = make_landscape_db()
        seed_run(db)
        factory = make_factory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        statement_count = 0

        def count_sql(*_args: object) -> None:
            nonlocal statement_count
            statement_count += 1

        event.listen(db.engine, "before_cursor_execute", count_sql)
        try:
            with db.engine.begin() as conn:
                before_select = statement_count
                conn.execute(select(1))
                assert statement_count - before_select == 1
            before_scan = statement_count
            assert reads.failed_groups(run_id=RUN_ID, bindings=_FORK_BINDINGS, restore=factory.barrier_restore) == ()
            assert statement_count == before_scan, "flat fork issued SQL while scanning for group failures"
        finally:
            event.remove(db.engine, "before_cursor_execute", count_sql)


def _seed_nested_fork_losses(db: LandscapeDB, *, omit_losses_at: str | None = None) -> None:
    """Persist terminal deep leaves and their ancestry before enclosing loss escalation."""
    seed_run(db)
    factory = make_factory(db)
    leader = leader_token_for(db, RUN_ID)
    factory.data_flow.create_token("row-1", coordination_token=leader, token_id="root")
    paths: dict[str, tuple[LineageFrame, ...]] = {"root": ()}
    for closer, opener, roster in _NESTED_FORKS:
        group_id = f"fork-{closer}"
        ensure_fork_group_record(factory, run_id=RUN_ID, group_id=group_id, opener_token_id=opener)
        for member in roster:
            path = (*paths[opener], LineageFrame(kind=FrameKind.FORK, group_id=group_id, member_key=member))
            factory.data_flow.create_token("row-1", coordination_token=leader, token_id=member, lineage_path=path)
            paths[member] = path
        with db.engine.begin() as conn:
            conn.execute(
                insert(token_parents_table),
                [
                    {"token_id": member, "parent_token_id": opener, "run_id": RUN_ID, "ordinal": ordinal}
                    for ordinal, member in enumerate(roster)
                ],
            )
        factory.data_flow.record_token_outcome_leader(
            coordination_token=leader,
            ref=TokenRef(token_id=opener, run_id=RUN_ID),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.FORK_PARENT,
        )

    for closer, _opener, roster in _NESTED_FORKS[2:]:
        for member in roster:
            factory.data_flow.record_token_outcome_leader(
                coordination_token=leader,
                ref=TokenRef(token_id=member, run_id=RUN_ID),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
                error_hash="0" * 16,
            )
            if closer != omit_losses_at:
                seed_loss(db, member_key=member, token_id=member, adopted_epoch=1, closer_name=closer, group_id=f"fork-{closer}")


class TestNestedForkRecovery:
    def test_entry_admits_when_deep_losses_owe_an_enclosing_loss(self) -> None:
        db = make_landscape_db()
        _seed_nested_fork_losses(db)

        gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_FORK_BINDINGS, mode=GroupSatisfiabilityMode.ENTRY)

        assert gate.check.can_resume, gate.check.reason
        assert gate.unsatisfiable_members == ()

    def test_terminal_refuses_members_that_still_owe_losses(self) -> None:
        db = make_landscape_db()
        _seed_nested_fork_losses(db)

        gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_FORK_BINDINGS, mode=GroupSatisfiabilityMode.TERMINAL)

        assert not gate.check.can_resume
        assert gate.check.cause is ResumeRefusalCause.GROUP_UNSATISFIABLE
        assert [(member.closer_name, member.member_key) for member in gate.unsatisfiable_members] == [
            ("merge_inner", "inner_a1"),
            ("merge_inner", "inner_a2"),
            ("merge_outer", "outer_a"),
        ]

    def test_entry_refuses_when_one_deep_roster_has_no_recorded_losses(self) -> None:
        db = make_landscape_db()
        _seed_nested_fork_losses(db, omit_losses_at="merge_deep_x")

        gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_FORK_BINDINGS, mode=GroupSatisfiabilityMode.ENTRY)

        assert not gate.check.can_resume
        assert gate.check.cause is ResumeRefusalCause.GROUP_UNSATISFIABLE
        assert [(member.closer_name, member.member_key) for member in gate.unsatisfiable_members] == [
            ("merge_deep_x", "deep_x1"),
            ("merge_deep_x", "deep_x2"),
            ("merge_inner", "inner_a1"),
        ]


def _advance_lineage_depth(db: LandscapeDB, *, token_id: str, depth: int) -> None:
    frames = token_lineage_frames_table
    with db.engine.begin() as conn:
        changed = conn.execute(
            update(frames).where(frames.c.run_id == RUN_ID, frames.c.token_id == token_id, frames.c.depth == depth).values(depth=depth + 1)
        )
        assert changed.rowcount == 1


@pytest.mark.parametrize("target", ["clean", "witness", "other-member"])
def test_entry_checks_lineage_of_group_awaiting_its_first_loss(target: str) -> None:
    with make_landscape_db() as db:
        _seed_nested_fork_losses(db, omit_losses_at="merge_inner")
        group_id = "fork-merge_inner"
        with db.connection() as conn:
            for ledger in (group_losses_table, collector_group_failures_table):
                assert (
                    conn.execute(select(ledger.c.group_id).where(ledger.c.run_id == RUN_ID, ledger.c.group_id == group_id)).first() is None
                )
        factory = make_factory(db)
        assert factory.execution.any_member_token_for_group(run_id=RUN_ID, group_id=group_id) == "deep_x1"

        def entry() -> None:
            gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_FORK_BINDINGS, mode=GroupSatisfiabilityMode.ENTRY)
            assert gate.check.can_resume, gate.check.reason
            assert gate.unsatisfiable_members == ()

        if target == "clean":
            entry()
        else:
            token_id, depth = ("deep_x1", 2) if target == "witness" else ("inner_a2", 1)
            _advance_lineage_depth(db, token_id=token_id, depth=depth)
            with pytest.raises(AuditIntegrityError, match=rf"{token_id!r}.*non-dense depths"):
                entry()


@pytest.mark.parametrize("target", ["clean", "witness", "other-member"])
@pytest.mark.parametrize("reader", ["entry", "owed", "failed", "parked", "staging"])
def test_failed_group_readers_check_member_lineage(nested_collector: tuple[LandscapeDB, list[str]], reader: str, target: str) -> None:
    db, members = nested_collector
    _lose_collector_members(db, members)
    _record_collector_failure(db, CollectorGroupFailureReason.COLLECTOR_MISSING_MEMBERS)
    factory = make_factory(db)
    assert factory.execution.any_member_token_for_group(run_id=RUN_ID, group_id=EXPAND_GROUP) == members[0]
    reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
    intake = _nested_collector_intake(factory)
    intake.note_group_failed(closer_name=_COLLECTOR_NAME, group_id=EXPAND_GROUP, reason="all_members_lost")

    def read() -> None:
        if reader == "entry":
            gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_COLLECTOR, mode=GroupSatisfiabilityMode.ENTRY)
            assert gate.check.can_resume and gate.unsatisfiable_members == ()
        elif reader == "owed":
            assert reads.has_owed_group_failure(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore)
        elif reader == "failed":
            assert reads.failed_groups(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore) == (
                FailedGroup(
                    closer_name=_COLLECTOR_NAME, group_id=EXPAND_GROUP, enclosing=_ENCLOSING_MEMBER, enclosing_closer_name="merger"
                ),
            )
        elif reader == "parked":
            assert intake.count_parked_group_failures() == 1
        else:
            intake._stage_pending_escalations()
            (loss,) = factory.scheduler.list_group_losses(
                run_id=RUN_ID, closer_names=frozenset({"merger"}), group_id=FORK_GROUP, verify_lineage=True, frame_kind=FrameKind.FORK
            )
            assert (loss.member_key, loss.token_id, loss.reason) == ("path_a", "tok-opener", "group_failed")

    if target == "clean":
        read()
    else:
        token_id = members[0] if target == "witness" else members[1]
        _advance_lineage_depth(db, token_id=token_id, depth=1)
        with pytest.raises(AuditIntegrityError, match=rf"{token_id!r}.*non-dense depths"):
            read()
        assert not factory.scheduler.list_group_losses(
            run_id=RUN_ID, closer_names=frozenset({"merger"}), group_id=FORK_GROUP, verify_lineage=True, frame_kind=FrameKind.FORK
        )


@pytest.mark.parametrize("lineage", ["dense", "non-dense"])
def test_escalation_checks_lineage_minted_after_parked_count(lineage: str) -> None:
    with make_landscape_db() as db:
        seed_run(db)
        _seed_two_level_forks(db, row_id="row-1", open_inner=True)
        factory = make_factory(db)
        intake = _nested_fork_intake(factory)
        group_id = "row-1-merge_inner"
        intake.note_group_failed(closer_name="merge_inner", group_id=group_id, reason="all_members_lost")
        assert intake.count_parked_group_failures() == 1
        intake._stage_pending_escalations()
        assert not factory.scheduler.list_group_losses(
            run_id=RUN_ID,
            closer_names=frozenset({"merge_outer"}),
            group_id="row-1-merge_outer",
            verify_lineage=True,
            frame_kind=FrameKind.FORK,
        )

        parent_id = "row-1-inner_a2"
        path = factory.data_flow.load_lineage_paths(RUN_ID, [parent_id])[parent_id]
        late_token = "late-member"
        ensure_expand_group_record(factory, run_id=RUN_ID, group_id="late-group", opener_token_id=parent_id, member_count=1)
        factory.data_flow.create_token(
            "row-1",
            coordination_token=leader_token_for(db, RUN_ID),
            token_id=late_token,
            lineage_path=(*path, LineageFrame(kind=FrameKind.EXPAND, group_id="late-group", member_key=late_token)),
        )
        with db.engine.begin() as conn:
            conn.execute(insert(token_parents_table).values(token_id=late_token, parent_token_id=parent_id, run_id=RUN_ID, ordinal=0))
        terminalize(db, late_token)
        for arm in ("inner_a1", "inner_a2"):
            token_id = f"row-1-{arm}"
            terminalize(db, token_id)
            seed_loss(db, member_key=arm, token_id=token_id, adopted_epoch=1, closer_name="merge_inner", group_id=group_id)
        assert factory.execution.any_member_token_for_group(run_id=RUN_ID, group_id=group_id) == "row-1-inner_a1"

        if lineage == "non-dense":
            _advance_lineage_depth(db, token_id=late_token, depth=2)
            with pytest.raises(AuditIntegrityError, match=rf"{late_token!r}.*non-dense depths"):
                intake._stage_pending_escalations()
        else:
            intake._stage_pending_escalations()
        losses = factory.scheduler.list_group_losses(
            run_id=RUN_ID,
            closer_names=frozenset({"merge_outer"}),
            group_id="row-1-merge_outer",
            verify_lineage=True,
            frame_kind=FrameKind.FORK,
        )
        expected = [("outer_a", "row-1-outer_a", "group_failed")] if lineage == "dense" else []
        assert [(loss.member_key, loss.token_id, loss.reason) for loss in losses] == expected


def test_recoverable_walk_checks_each_group_once() -> None:
    with make_landscape_db() as db:
        _seed_nested_fork_losses(db)
        factory = make_factory(db)
        reads = GroupSettlementReads(
            execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler, memoize_lineage_for_pass=True
        )
        member = LineageFrame(kind=FrameKind.FORK, group_id="fork-merge_outer", member_key="outer_a")
        with _capture_sqlite_reads(db) as captured:
            assert reads.member_recoverable(run_id=RUN_ID, bindings=_NESTED_FORK_BINDINGS, restore=factory.barrier_restore, member=member)

    witness_reads = Counter(params[1] for statement, params in captured if _is_group_witness_read(statement))
    member_reads = Counter(params[1] for statement, params in captured if _is_group_lineage_read(statement))
    assert witness_reads == {"fork-merge_deep_x": 2, "fork-merge_deep_y": 1, "fork-merge_inner": 1}
    assert member_reads == dict.fromkeys(witness_reads, 1)


def _lineage_and_total_steps(path: Path, captured: list[_SqliteRead], members: list[str], *, passes: int) -> tuple[int, int]:
    member_reads = [i for i, (statement, _) in enumerate(captured) if _is_group_lineage_read(statement)]
    witness_reads = [i for i, (statement, _) in enumerate(captured) if _is_group_witness_read(statement)]
    assert [captured[i][1][1] for i in witness_reads] == [EXPAND_GROUP] * passes
    # One page holds every member here, so each pass reads the group once.
    assert [captured[i][1][:2] for i in member_reads] == [(RUN_ID, EXPAND_GROUP)] * passes
    assert witness_reads == [i + 2 for i in member_reads]
    check_steps = 0
    total_steps = 0
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        for i, read in enumerate(captured):
            rows, steps = _replay_sqlite_read(conn, read)
            total_steps += steps
            if i in member_reads:
                assert {token_id for _member_key, token_id in rows} == set(members)
                _, path_params = captured[i + 1]
                assert path_params[0] == RUN_ID
                assert set(path_params[1:]) == set(members)
                check_steps += steps
            elif i - 1 in member_reads:
                assert len(rows) == 2 * len(members)
                check_steps += steps
    return check_steps, total_steps


def test_restore_group_lineage_work_scales_with_members(tmp_path: Path) -> None:
    counts: list[tuple[int, int]] = []
    for member_count in (1, 16):
        path = tmp_path / f"restore-{member_count}.db"
        with LandscapeDB.from_url(f"sqlite:///{path}") as db:
            _, members = _seed_nested_collector(member_count=member_count, db=db)
            _lose_collector_members(db, members)
            _record_collector_failure(db, CollectorGroupFailureReason.COLLECTOR_MISSING_MEMBERS)
            factory = make_factory(db)
            intake = _nested_collector_intake(factory)

            with _capture_sqlite_reads(db) as captured:
                # Advisory and enforcing entry gates each have their own pass.
                for _ in range(2):
                    gate = check_group_satisfiability_resumable(db, RUN_ID, _NESTED_COLLECTOR, mode=GroupSatisfiabilityMode.ENTRY)
                    assert gate.check.can_resume and gate.unsatisfiable_members == ()
                reads = GroupSettlementReads(
                    execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler, memoize_lineage_for_pass=True
                )
                assert reads.has_owed_group_failure(run_id=RUN_ID, bindings=_NESTED_COLLECTOR, restore=factory.barrier_restore)
                intake._repark_restored_group_failures()
            counts.append(_lineage_and_total_steps(path, captured, members, passes=4))

    _assert_group_lineage_work_growth(counts, passes=4, total_steps_per_pass_member=240)


def test_end_of_run_group_lineage_work_scales_with_members(tmp_path: Path) -> None:
    counts: list[tuple[int, int]] = []
    for member_count in (1, 16):
        path = tmp_path / f"staging-{member_count}.db"
        with LandscapeDB.from_url(f"sqlite:///{path}") as db:
            _, members = _seed_nested_collector(member_count=member_count, db=db)
            _lose_collector_members(db, members)
            factory = make_factory(db)
            intake = _nested_collector_intake(factory)
            intake.note_group_failed(closer_name=_COLLECTOR_NAME, group_id=EXPAND_GROUP, reason="all_members_lost")
            assert intake.count_parked_group_failures() == 1
            with _capture_sqlite_reads(db) as captured:
                intake._stage_pending_escalations()
            (loss,) = factory.scheduler.list_group_losses(
                run_id=RUN_ID, closer_names=frozenset({"merger"}), group_id=FORK_GROUP, verify_lineage=True, frame_kind=FrameKind.FORK
            )
            assert (loss.member_key, loss.token_id, loss.reason) == ("path_a", "tok-opener", "group_failed")
            counts.append(_lineage_and_total_steps(path, captured, members, passes=1))

    _assert_group_lineage_work_growth(counts, passes=1, total_steps_per_pass_member=150)


def _assert_group_lineage_work_growth(counts: list[tuple[int, int]], *, passes: int, total_steps_per_pass_member: int) -> None:
    (small_check, small_total), (large_check, large_total) = counts
    # Compare incremental VM work for the 15 added members, across all passes.
    added_member_reads = 15 * passes
    assert small_check > 0
    assert 0 < large_check - small_check <= 48 * added_member_reads, counts
    assert 0 < large_total - small_total <= total_steps_per_pass_member * added_member_reads, counts


@_both_modes
class TestForkGroupScale:
    def test_member_grouping_is_linear_in_the_number_of_groups(self, mode: GroupSatisfiabilityMode) -> None:
        """Reject #187's quadratic pair rescan using actual group-key comparisons.

        Keep the real SQL query and 32k frames, but measure the Python grouping
        work rather than database latency or worker scheduling. Sorting and SQL
        execution are outside this historical-regression comparison budget.
        """
        groups = 16_000
        db = make_landscape_db()
        seed_run(db)
        with db.engine.begin() as conn:
            conn.execute(
                insert(tokens_table),
                [
                    {"token_id": f"tok-{group}-{arm}", "row_id": "row-1", "run_id": RUN_ID, "created_at": NOW}
                    for group in range(groups)
                    for arm in ("a", "b")
                ],
            )
            conn.execute(
                insert(token_lineage_frames_table),
                [
                    {
                        "token_id": f"tok-{group}-{arm}",
                        "run_id": RUN_ID,
                        "depth": 0,
                        "kind": FrameKind.FORK.value,
                        "group_id": f"fork-{group}",
                        "member_key": f"path_{arm}",
                    }
                    for group in range(groups)
                    for arm in ("a", "b")
                ],
            )
        comparisons = 0
        decoded_group_keys = 0
        comparison_budget = 4 * groups

        class GroupKey(str):
            __hash__ = str.__hash__

            def __str__(self) -> str:
                # Preserve the observer through production's str(row.group_id).
                return self

            def __eq__(self, other: object) -> bool:
                nonlocal comparisons
                comparisons += 1
                # Fail fast even if the historical 16k-by-32k rescan returns.
                assert comparisons <= comparison_budget, f"fork grouping exceeded {comparison_budget} key comparisons"
                return super().__eq__(other)

        probe = GroupKey("fork-probe")
        assert probe == GroupKey("fork-probe")
        assert probe == "fork-probe"
        assert (probe == "fork-other") is False
        assert hash(probe) == hash("fork-probe")
        assert str(probe) is probe
        comparisons = 0

        def decode_group_key(raw: bytes) -> str:
            nonlocal decoded_group_keys
            value = raw.decode()
            if value.startswith("fork-"):
                decoded_group_keys += 1
                return GroupKey(value)
            return value

        # This fixture's StaticPool reuses one SQLite connection. Instrument
        # only its group IDs, leaving production builtins and SQL unchanged.
        with db.engine.connect() as conn:
            driver = conn.connection.driver_connection
            assert isinstance(driver, sqlite3.Connection)
            original_text_factory = driver.text_factory
            assert original_text_factory is str
            driver.text_factory = decode_group_key
            try:
                gate = check_group_satisfiability_resumable(db, RUN_ID, _UNBOUND, mode=mode)
            finally:
                driver.text_factory = original_text_factory

        assert gate.check.can_resume
        assert decoded_group_keys == 2 * groups
        assert comparisons > 0, "group-key normalization erased the comparison observer"
