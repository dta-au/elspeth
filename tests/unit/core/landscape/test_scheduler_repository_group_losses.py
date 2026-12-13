"""Group-loss ledger (spec §6.2): the unified replacement for the retired
``coalesce_branch_losses`` §E.5 hand-off ledger.

``record_group_loss`` rides the CALLER's lease-fenced disposition transaction
(record-then-notify uniformity rule); rows are append-only with an
``adopted_epoch`` replay cursor — never deleted, never consumed
destructively. ``list_unadopted_group_losses`` is the leader's per-iteration
replay read; ``adopt_group_losses`` is the fenced cursor mark;
``list_group_losses`` is the §E.4 takeover-restore full read.
``authenticate_adoption_loss`` is the adoption-context frame guard: no
claimed token exists on that path, so the spec authenticates against the
durable roster authority instead (declared FORK roster, or an EXPAND
``token_lineage_frames`` witness).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import case, event, false, insert, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql import FromClause
from sqlalchemy.sql.selectable import Exists

from elspeth.contracts import NodeType, RunStatus
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.scheduler import GroupLossSpec
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler import GroupLossRepository, authenticate_adoption_loss, group_losses, record_group_loss
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    group_losses_table,
    nodes_table,
    rows_table,
    runs_table,
    token_lineage_frames_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import expire_leader_seat, lowered_sqlite_variable_limit, make_landscape_db
from tests.helpers.run_coordination import register_run_leader

RUN_ID = "run-group-loss-1"
WORKER = f"worker:{RUN_ID}:deadbeef"
_NOW = datetime(2026, 6, 12, 12, 0, 0, tzinfo=UTC)
NODE_ID = "transform-1"
SOURCE_NODE_ID = "source-1"


def _payload_json() -> str:
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract

    return TokenSchedulerRepository.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))


def _spec(**overrides: object) -> GroupLossSpec:
    base = {
        "closer_name": "merge_paths",
        "group_id": "fg_001",
        "member_key": "path_a",
        "token_id": "tok_a",
        "reason": "quarantined",
    }
    base.update(overrides)
    return GroupLossSpec(**base)  # type: ignore[arg-type]


@pytest.fixture
def db() -> LandscapeDB:
    return make_landscape_db()


def _seed_run_and_nodes(db: LandscapeDB) -> None:
    with db.engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=RUN_ID,
                started_at=_NOW,
                config_hash=fake_sha256("cfg"),
                settings_json="{}",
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
                    registered_at=_NOW,
                )
            )


def _seed_row_and_token(db: LandscapeDB, *, row_id: str, token_id: str, source_row_index: int) -> None:
    with db.engine.begin() as conn:
        conn.execute(
            insert(rows_table).values(
                row_id=row_id,
                run_id=RUN_ID,
                source_node_id=SOURCE_NODE_ID,
                row_index=source_row_index,
                source_row_index=source_row_index,
                ingest_sequence=source_row_index,
                source_data_hash=fake_sha256(f"hash-{row_id}"),
                created_at=_NOW,
            )
        )
        conn.execute(insert(tokens_table).values(token_id=token_id, row_id=row_id, run_id=RUN_ID, created_at=_NOW))


@pytest.fixture
def seat_token(db: LandscapeDB) -> CoordinationToken:
    """Seed a RUNNING run + nodes, the natural-key tokens the test bodies
    reference (``tok_a``/``tok_b``/``tok_IMPOSTOR``), and mint the epoch-1
    leader seat."""
    _seed_run_and_nodes(db)
    _seed_row_and_token(db, row_id="row-a", token_id="tok_a", source_row_index=0)
    _seed_row_and_token(db, row_id="row-b", token_id="tok_b", source_row_index=1)
    _seed_row_and_token(db, row_id="row-impostor", token_id="tok_IMPOSTOR", source_row_index=2)
    return register_run_leader(RunCoordinationRepository(db.engine), run_id=RUN_ID, worker_id=WORKER, window_seconds=80.0)


@pytest.fixture
def seeded_run(db: LandscapeDB, seat_token: CoordinationToken) -> tuple[LandscapeDB, str]:
    return db, RUN_ID


@pytest.fixture
def seeded_run_with_frames(db: LandscapeDB, seat_token: CoordinationToken) -> tuple[LandscapeDB, str]:
    """``seeded_run`` plus one durable ``token_lineage_frames`` row
    (run_id, group_id='eg_001', member_key='tok_child_1')."""
    _seed_row_and_token(db, row_id="row-child", token_id="tok_child_1", source_row_index=3)
    with db.engine.begin() as conn:
        conn.execute(
            insert(token_lineage_frames_table).values(
                token_id="tok_child_1",
                run_id=RUN_ID,
                depth=0,
                kind=FrameKind.EXPAND.value,
                group_id="eg_001",
                member_key="tok_child_1",
            )
        )
    return db, RUN_ID


@pytest.fixture
def seeded_claimed_item(db: LandscapeDB, seat_token: CoordinationToken):
    """One claimed (LEASED) work item, built via the real enqueue+claim path
    (mirrors the predecessor suite's ``TestDispositionComposition._leased_item``)."""
    repo = TokenSchedulerRepository(db.engine)
    _seed_row_and_token(db, row_id="row-claim", token_id="tok-claim", source_row_index=10)
    repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER),
        token_id="tok-claim",
        row_id="row-claim",
        node_id=NODE_ID,
        step_index=1,
        ingest_sequence=10,
        row_payload_json=_payload_json(),
    )
    claimed = repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER), lease_owner=WORKER, lease_seconds=60)
    assert claimed is not None
    return db, repo, claimed


def test_record_group_loss_is_idempotent_on_group_scoped_natural_key(seeded_run):
    db, run_id = seeded_run
    with db.engine.begin() as conn:
        assert record_group_loss(conn, run_id=run_id, spec=_spec(), recorded_by="w1", now=_NOW) is True
        assert record_group_loss(conn, run_id=run_id, spec=_spec(), recorded_by="w2", now=_NOW) is False


def test_same_key_different_token_raises_tier1(seeded_run):
    db, run_id = seeded_run
    with db.engine.begin() as conn:
        record_group_loss(conn, run_id=run_id, spec=_spec(), recorded_by="w1", now=_NOW)
        with pytest.raises(AuditIntegrityError, match="token lineage corruption"):
            record_group_loss(conn, run_id=run_id, spec=_spec(token_id="tok_IMPOSTOR"), recorded_by="w1", now=_NOW)


def test_sibling_inner_groups_do_not_collide(seeded_run):
    """The rev-2 key-collision hazard is structurally gone: same closer, same
    member_key, DISTINCT group_ids — two rows, no conflict."""
    db, run_id = seeded_run
    with db.engine.begin() as conn:
        assert record_group_loss(conn, run_id=run_id, spec=_spec(group_id="fg_001"), recorded_by="w1", now=_NOW)
        assert record_group_loss(conn, run_id=run_id, spec=_spec(group_id="fg_002", token_id="tok_b"), recorded_by="w1", now=_NOW)


def test_takeover_read_returns_full_table_regardless_of_adopted_epoch(seeded_run, seat_token):
    """§E.4 STATED REQUIREMENT (spec §6.2): list_group_losses reads adopted
    AND unadopted rows. A restore filtered by adopted_epoch is the enumerated
    mutant this test kills."""
    db, run_id = seeded_run
    repo = GroupLossRepository(db.engine)
    with db.engine.begin() as conn:
        record_group_loss(conn, run_id=run_id, spec=_spec(member_key="path_a"), recorded_by="w1", now=_NOW)
        record_group_loss(conn, run_id=run_id, spec=_spec(member_key="path_b", token_id="tok_b"), recorded_by="w1", now=_NOW)
    unadopted = repo.list_unadopted_group_losses(run_id=run_id)
    repo.adopt_group_losses(loss_ids=[unadopted[0].loss_id], coordination_token=seat_token)
    assert len(repo.list_unadopted_group_losses(run_id=run_id)) == 1
    assert len(repo.list_group_losses(run_id=run_id)) == 2  # FULL table


def test_adopt_group_losses_does_not_remark_an_already_adopted_row_under_a_new_epoch(seeded_run, seat_token):
    """§E.5 CAS fence: ``adopt_group_losses``'s ``adopted_epoch IS NULL``
    predicate is what makes the mark idempotent across a leader takeover.
    Adopt once under epoch 1, then adopt the SAME loss_id again under a
    genuinely new epoch (a real seat takeover, not a hand-built token) — the
    second call must mark 0 rows. Kills the fence-removed mutant: without
    the predicate the second UPDATE has no WHERE clause stopping it and
    happily re-marks the already-adopted row under the new epoch."""
    db, run_id = seeded_run
    repo = GroupLossRepository(db.engine)
    with db.engine.begin() as conn:
        record_group_loss(conn, run_id=run_id, spec=_spec(), recorded_by="w1", now=_NOW)
    unadopted = repo.list_unadopted_group_losses(run_id=run_id)
    loss_id = unadopted[0].loss_id
    marked_first = repo.adopt_group_losses(loss_ids=[loss_id], coordination_token=seat_token)
    assert marked_first == 1

    # The adopt refreshed the seat from the DATABASE clock (ADR-047), so the
    # window lapses through the database too, not through a future ``now``.
    expire_leader_seat(db, run_id)
    datetime.now(UTC)
    new_epoch_token = RunCoordinationRepository(db.engine).acquire_run_leadership(
        run_id=run_id,
        worker_id=f"{WORKER}-takeover",
        window_seconds=80.0,
        entry_point="resume",
    )
    assert new_epoch_token.leader_epoch != seat_token.leader_epoch
    marked_second = repo.adopt_group_losses(loss_ids=[loss_id], coordination_token=new_epoch_token)
    assert marked_second == 0


def test_authenticate_adoption_loss_fork_accepts_declared_branch(seeded_run):
    db, run_id = seeded_run
    with db.engine.begin() as conn:
        authenticate_adoption_loss(
            conn,
            run_id=run_id,
            spec=_spec(member_key="path_a"),
            frame_kind=FrameKind.FORK,
            declared_roster=("path_a", "path_b"),
        )  # no raise


def test_authenticate_adoption_loss_fork_rejects_undeclared_member(seeded_run):
    db, run_id = seeded_run
    with db.engine.begin() as conn, pytest.raises(AuditIntegrityError, match="roster authority"):
        authenticate_adoption_loss(
            conn,
            run_id=run_id,
            spec=_spec(member_key="phantom"),
            frame_kind=FrameKind.FORK,
            declared_roster=("path_a", "path_b"),
        )


def test_authenticate_adoption_loss_expand_requires_frames_row(seeded_run_with_frames):
    """seeded_run_with_frames seeds one token_lineage_frames row
    (run_id, group_id='eg_001', member_key='tok_child_1')."""
    db, run_id = seeded_run_with_frames
    with db.engine.begin() as conn:
        authenticate_adoption_loss(
            conn,
            run_id=run_id,
            spec=_spec(group_id="eg_001", member_key="tok_child_1", token_id="tok_child_1"),
            frame_kind=FrameKind.EXPAND,
            declared_roster=None,
        )  # no raise
        with pytest.raises(AuditIntegrityError, match="roster authority"):
            authenticate_adoption_loss(
                conn,
                run_id=run_id,
                spec=_spec(group_id="eg_001", member_key="tok_phantom", token_id="tok_phantom"),
                frame_kind=FrameKind.EXPAND,
                declared_roster=None,
            )


def test_mark_failed_records_every_staged_group_loss_in_one_transaction(seeded_claimed_item):
    """The singular §E.5 parameter is now a per-frame collection (spec §6.2):
    every spec in group_losses commits iff the disposition commits."""
    db, repo, claimed = seeded_claimed_item
    losses = (
        _spec(member_key="path_a", token_id=claimed.token_id),
        _spec(group_id="eg_outer", member_key=claimed.token_id, token_id=claimed.token_id, closer_name="page_stitcher"),
    )
    repo.mark_failed(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=WORKER),
        work_item_id=claimed.work_item_id,
        expected_lease_owner=claimed.lease_owner,
        group_losses=losses,
    )
    ledger = GroupLossRepository(db.engine).list_group_losses(run_id=claimed.run_id)
    assert {(loss.closer_name, loss.group_id, loss.member_key) for loss in ledger} == {
        ("merge_paths", "fg_001", "path_a"),
        ("page_stitcher", "eg_outer", claimed.token_id),
    }
    assert all(loss.recorded_by for loss in ledger)


def _pre_change_group_loss_has_frame(losses: FromClause = group_losses_table, *, kind: FrameKind | Mapping[str, FrameKind]) -> Exists:
    # Pre-change reference predicate for equivalence and the VM-step control.
    frames = token_lineage_frames_table
    query = select(1).where(
        frames.c.run_id == losses.c.run_id,
        frames.c.group_id == losses.c.group_id,
        frames.c.member_key == losses.c.member_key,
        frames.c.token_id == losses.c.token_id,
    )
    if isinstance(kind, FrameKind):
        query = query.where(frames.c.kind == kind.value)
    elif kind:
        kind_by_closer = case({name: frame_kind.value for name, frame_kind in kind.items()}, value=losses.c.closer_name)
        query = query.where(frames.c.kind == kind_by_closer)
    else:
        query = query.where(false())
    return query.correlate(losses).exists()


@pytest.mark.parametrize("fork_loss_token", ["shallow", "deep"])
@pytest.mark.parametrize(
    ("kind", "expected_losses"),
    [
        (FrameKind.FORK, {"fork-match", "wrong-kind-for-closer", "unknown-closer"}),
        (FrameKind.EXPAND, {"expand-match"}),
        ({"merge": FrameKind.FORK, "collect": FrameKind.EXPAND}, {"fork-match", "expand-match"}),
        ({}, set()),
    ],
    ids=["fork", "expand", "by-closer", "empty"],
)
def test_group_loss_lineage_matches_pre_change_predicate(
    db: LandscapeDB, fork_loss_token: str, kind: FrameKind | Mapping[str, FrameKind], expected_losses: set[str]
) -> None:
    _seed_run_and_nodes(db)
    for index, token in enumerate(("shallow", "deep", "sibling", "no-frame")):
        _seed_row_and_token(db, row_id=f"row-{token}", token_id=token, source_row_index=index)

    with db.engine.begin() as conn:
        for token in ("shallow", "deep", "sibling"):
            conn.execute(
                insert(token_lineage_frames_table).values(
                    token_id=token, run_id=RUN_ID, depth=0, kind=FrameKind.FORK.value, group_id="fork", member_key="branch"
                )
            )
        for token in ("deep", "sibling"):
            conn.execute(
                insert(token_lineage_frames_table).values(
                    token_id=token, run_id=RUN_ID, depth=1, kind=FrameKind.EXPAND.value, group_id="expand", member_key=token
                )
            )
        # Include another token's valid member, plus rows whose only defect
        # is the addressed group, the closer's kind or the missing frame.
        for loss_id, closer, group, member, token in (
            ("fork-match", "merge", "fork", "branch", fork_loss_token),
            ("expand-match", "collect", "expand", "deep", "deep"),
            ("wrong-token", "collect", "expand", "sibling", "deep"),
            ("wrong-kind-for-closer", "collect", "fork", "branch", "deep"),
            ("wrong-group", "merge", "other-group", "branch", "deep"),
            ("wrong-member", "merge", "fork", "other-member", "deep"),
            ("unknown-closer", "unmapped", "fork", "branch", "deep"),
            ("no-frame", "merge", "fork", "empty-member", "no-frame"),
        ):
            conn.execute(
                insert(group_losses_table).values(
                    loss_id=loss_id,
                    run_id=RUN_ID,
                    closer_name=closer,
                    group_id=group,
                    member_key=member,
                    token_id=token,
                    reason="quarantined",
                    recorded_by=WORKER,
                    recorded_at=_NOW,
                )
            )

        losses = group_losses_table.alias("loss")
        selected = select(losses.c.loss_id)
        old = set(conn.execute(selected.where(_pre_change_group_loss_has_frame(losses, kind=kind))).scalars())
        new = set(conn.execute(selected.where(group_losses.group_loss_has_frame(losses, kind=kind))).scalars())
        assert new == old == expected_losses


def _checked_loss_vm_steps(db: LandscapeDB, path: Path) -> int:
    captured: list[tuple[str, tuple[object, ...]]] = []

    def capture(
        _conn: object, _cursor: object, statement: str, parameters: tuple[object, ...], _context: object, _executemany: bool
    ) -> None:
        if "FROM group_losses" in statement and "token_lineage_frames" in statement:
            captured.append((statement, parameters))

    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        losses = GroupLossRepository(db.engine).list_group_losses(run_id=RUN_ID, verify_lineage=True, frame_kind={"merge": FrameKind.FORK})
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)
    assert [loss.token_id for loss in losses] == ["lost"]
    [(statement, parameters)] = captured

    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    with closing(sqlite3.connect(path)) as conn:
        conn.execute(statement, parameters).fetchall()  # Warm the statement before counting.
        conn.set_progress_handler(tick, 1)
        try:
            rows = conn.execute(statement, parameters).fetchall()
        finally:
            conn.set_progress_handler(None, 1)
    assert [row[-1] for row in rows] == [1]
    return steps


def test_checked_group_loss_read_steps_are_flat_as_branch_grows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steps: list[int] = []
    reference_steps: list[int] = []
    for member_frame_count in (1, 16):
        path = tmp_path / f"branch-{member_frame_count}.db"
        with LandscapeDB.from_url(f"sqlite:///{path}") as db:
            _seed_run_and_nodes(db)
            # Put the named token last in the group/member index's candidate range.
            tokens = [f"other-{index}" for index in range(member_frame_count - 1)] + ["lost"]
            for index, token in enumerate(tokens):
                _seed_row_and_token(db, row_id=f"row-{token}", token_id=token, source_row_index=index)
            with db.engine.begin() as conn:
                for token in tokens:
                    conn.execute(
                        insert(token_lineage_frames_table).values(
                            token_id=token, run_id=RUN_ID, depth=0, kind=FrameKind.FORK.value, group_id="fork", member_key="branch"
                        )
                    )
                    conn.execute(
                        insert(token_lineage_frames_table).values(
                            token_id=token, run_id=RUN_ID, depth=1, kind=FrameKind.EXPAND.value, group_id="expand", member_key=token
                        )
                    )
                record_group_loss(
                    conn,
                    run_id=RUN_ID,
                    spec=GroupLossSpec(closer_name="merge", group_id="fork", member_key="branch", token_id="lost", reason="quarantined"),
                    recorded_by=WORKER,
                    now=_NOW,
                )

            steps.append(_checked_loss_vm_steps(db, path))
            with monkeypatch.context() as patch:
                patch.setattr(group_losses, "group_loss_has_frame", _pre_change_group_loss_has_frame)
                reference_steps.append(_checked_loss_vm_steps(db, path))

    assert reference_steps[0] < reference_steps[1], reference_steps
    assert steps[0] == steps[1], steps


# --- Bound-parameter budget (elspeth-5887 X2) ---------------------------------
# One batch may name every lost member of an expansion, and a resume adopts
# every recorded loss of the run, so neither statement may bind a list that
# grows with the loss count. SQLite here refuses a statement over 99 binds,
# with the shared budget lowered to 60.


def test_recording_and_adopting_many_group_losses_binds_a_bounded_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.landscape import bind_budget
    from elspeth.core.landscape.scheduler.group_losses import record_group_losses

    monkeypatch.setattr(bind_budget, "BIND_BUDGET_PER_STATEMENT", 60)
    members = 120
    with lowered_sqlite_variable_limit(monkeypatch, 99):
        db = make_landscape_db()
        _seed_run_and_nodes(db)
        for index in range(members):
            _seed_row_and_token(db, row_id=f"row-{index}", token_id=f"tok_{index}", source_row_index=index)
        seat = register_run_leader(RunCoordinationRepository(db.engine), run_id=RUN_ID, worker_id=WORKER, window_seconds=80.0)
        # Control: this connection refuses a statement that binds one parameter per member.
        with db.engine.connect() as conn, pytest.raises(OperationalError, match="too many SQL variables"):
            conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.token_id.in_([f"tok_{index}" for index in range(members)])))

        with db.engine.begin() as conn:
            recorded = record_group_losses(
                conn,
                run_id=RUN_ID,
                specs=[_spec(member_key=f"member_{index:03d}", token_id=f"tok_{index}") for index in range(members)],
                recorded_by="w1",
                now=_NOW,
            )
        repo = GroupLossRepository(db.engine)
        unadopted = repo.list_unadopted_group_losses(run_id=RUN_ID)
        adopted = repo.adopt_group_losses(loss_ids=[loss.loss_id for loss in unadopted], coordination_token=seat)

        assert recorded == members
        assert len(unadopted) == members
        assert adopted == members
        assert repo.list_unadopted_group_losses(run_id=RUN_ID) == []
