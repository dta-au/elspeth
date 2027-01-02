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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import count, pairwise, product
from pathlib import Path

import pytest
from sqlalchemy import case, event, false, func, insert, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql import ColumnElement, FromClause, Select, Subquery
from sqlalchemy.sql.selectable import Exists

from elspeth.contracts import NodeStateStatus, NodeType, RunStatus
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import GroupLossSpec
from elspeth.core.landscape import data_flow_repository, execution_repository
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time, read_landscape_transaction_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.group_settlement import GroupSettlementReads
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler import (
    GroupLossRepository,
    authenticate_adoption_loss,
    group_losses,
    record_group_loss,
    restore_read_model,
)
from elspeth.core.landscape.scheduler.restore_read_model import BarrierRestoreReadModel
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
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
from tests.fixtures.landscape import expire_leader_seat, lowered_sqlite_variable_limit, make_landscape_db, recorded_read_ordinal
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
                source_read_ordinal=recorded_read_ordinal(),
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


def test_a_loss_committed_with_its_outcome_is_only_adopted_when_its_claim_closes(seeded_run):
    """The claim's close adds no second row, keeps an earlier adoption, and leaves an unapplied loss for replay."""
    db, run_id = seeded_run
    repo = GroupLossRepository(db.engine)

    def close(**fields: object) -> list[int | None]:
        spec = _spec(committed_with_outcome=True, **fields)
        with db.engine.begin() as conn:
            assert group_losses.record_group_losses(conn, run_id=run_id, specs=(spec,), recorded_by="w1", now=_NOW) == 0
        return [row.adopted_epoch for row in repo.list_group_losses(run_id=run_id)]

    with db.engine.begin() as conn:
        record_group_loss(conn, run_id=run_id, spec=_spec(), recorded_by="w1", now=_NOW)
    assert close() == [None]
    assert close(applied_in_memory_epoch=1) == [1]
    assert close(applied_in_memory_epoch=2) == [1]


def test_the_close_of_a_claim_adopts_only_the_losses_it_names(seeded_run):
    db, run_id = seeded_run
    neighbours = {"closer": {"closer_name": "other"}, "group": {"group_id": "fg_002"}, "member": {"member_key": "path_b"}}
    named = replace(_spec(), committed_with_outcome=True, applied_in_memory_epoch=1)
    with db.engine.begin() as conn:
        for fields in ({}, *neighbours.values()):
            assert record_group_loss(conn, run_id=run_id, spec=_spec(**fields), recorded_by="w1", now=_NOW)
        group_losses.record_group_losses(conn, run_id=run_id, specs=(named,), recorded_by="w1", now=_NOW)
    adopted = [
        (row.closer_name, row.group_id, row.member_key)
        for row in GroupLossRepository(db.engine).list_group_losses(run_id=run_id)
        if row.adopted_epoch is not None
    ]
    assert adopted == [(named.closer_name, named.group_id, named.member_key)]


@pytest.mark.parametrize("held", [None, "tok_b"], ids=["absent", "another-token"])
def test_a_committed_loss_the_ledger_does_not_hold_fails_closed(seeded_run, held: str | None):
    db, run_id = seeded_run
    with db.engine.begin() as conn:
        if held is not None:
            record_group_loss(conn, run_id=run_id, spec=_spec(token_id=held), recorded_by="w1", now=_NOW)
        spec = _spec(committed_with_outcome=True, applied_in_memory_epoch=1)
        with pytest.raises(AuditIntegrityError, match="the ledger does not hold it"):
            group_losses.record_group_losses(conn, run_id=run_id, specs=(spec,), recorded_by="w1", now=_NOW)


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


type _SqliteRead = tuple[str, tuple[object, ...]]


@contextmanager
def _capture_sqlite_reads(db: LandscapeDB) -> Iterator[list[_SqliteRead]]:
    captured: list[_SqliteRead] = []

    def capture(
        _conn: object, _cursor: object, statement: str, parameters: tuple[object, ...], _context: object, _executemany: bool
    ) -> None:
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            captured.append((statement, parameters))

    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        yield captured
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)


# The two reads of ``database_clock``. Their answer changes between two runs of
# the same statement; every other read must repeat its rows exactly.
_SQLITE_CLOCK_READS: frozenset[_SqliteRead] = frozenset(
    {
        ("SELECT strftime(?, ?) AS strftime_1", ("%Y-%m-%d %H:%M:%f", "now")),
        ("SELECT CURRENT_TIMESTAMP AS current_timestamp_1", ()),
    }
)


def _replay_sqlite_read(conn: sqlite3.Connection, read: _SqliteRead) -> tuple[list[tuple[object, ...]], int]:
    statement, parameters = read
    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    expected = conn.execute(statement, parameters).fetchall()  # Warm the statement before counting.
    conn.set_progress_handler(tick, 1)
    try:
        rows = conn.execute(statement, parameters).fetchall()
    finally:
        conn.set_progress_handler(None, 1)
    assert rows == expected or read in _SQLITE_CLOCK_READS
    return rows, steps


def test_replay_excuses_only_the_database_clock_from_repeating_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "clock.db"
    with LandscapeDB.from_url(f"sqlite:///{path}") as db, _capture_sqlite_reads(db) as captured, db.engine.connect() as conn:
        read_landscape_decision_time(conn)
        read_landscape_transaction_time(conn)
    assert set(captured) == _SQLITE_CLOCK_READS

    ticks = count()
    with closing(sqlite3.connect(path)) as conn:
        # A clock that moves on at every read, so the replay cannot fall into one instant by luck.
        conn.create_function("strftime", 2, lambda _format, _moment: next(ticks))
        conn.create_function("current_timestamp", 0, lambda: next(ticks))
        for read in captured:
            rows, steps = _replay_sqlite_read(conn, read)
            assert steps > 0
            assert conn.execute(*read).fetchall() != rows
        with pytest.raises(AssertionError):
            _replay_sqlite_read(conn, ("SELECT strftime(?, ?) AS strftime_1", ("%Y", "now")))


def _measure_sqlite_read(
    db: LandscapeDB, path: Path, read: Callable[[], object], *, statement_fragment: str = "token_lineage_frames"
) -> tuple[list[tuple[object, ...]], int]:
    with _capture_sqlite_reads(db) as captured:
        read()
    [lineage_read] = [entry for entry in captured if statement_fragment in entry[0]]
    with closing(sqlite3.connect(path)) as conn:
        return _replay_sqlite_read(conn, lineage_read)


def _is_group_lineage_read(statement: str) -> bool:
    return statement.splitlines()[0].strip() == "SELECT token_lineage_frames.member_key, token_lineage_frames.token_id"


def _is_group_witness_read(statement: str) -> bool:
    return (
        statement.splitlines()[0].strip() == "SELECT token_lineage_frames.token_id"
        and "ORDER BY token_lineage_frames.member_key, token_lineage_frames.token_id" in statement
    )


def _checked_loss_vm_steps(db: LandscapeDB, path: Path) -> int:
    def read() -> None:
        losses = GroupLossRepository(db.engine).list_group_losses(run_id=RUN_ID, verify_lineage=True, frame_kind={"merge": FrameKind.FORK})
        assert [loss.token_id for loss in losses] == ["lost"]

    rows, steps = _measure_sqlite_read(db, path, read)
    assert [row[-1] for row in rows] == [1]
    return steps


def _restore_pre_change_group_scan_indexes(db: LandscapeDB) -> None:
    """Recreate the pre-change index layout after measuring the current read."""
    with db.engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_token_lineage_frames_group_member_token")
        conn.exec_driver_sql("DROP INDEX ix_token_lineage_frames_group_kind")
        conn.exec_driver_sql("CREATE INDEX ix_token_lineage_frames_group ON token_lineage_frames (run_id, group_id, member_key)")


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
            _restore_pre_change_group_scan_indexes(db)
            with monkeypatch.context() as patch:
                patch.setattr(group_losses, "group_loss_has_frame", _pre_change_group_loss_has_frame)
                reference_steps.append(_checked_loss_vm_steps(db, path))

    assert reference_steps[0] < reference_steps[1], reference_steps
    assert steps[0] == steps[1], steps


def _pre_change_member_witness_query(*, run_id: str, group_id: str | ColumnElement[str]) -> Select[tuple[str]]:
    frames = token_lineage_frames_table
    return (
        select(frames.c.token_id)
        .where(frames.c.run_id == run_id, frames.c.group_id == group_id)
        .order_by(frames.c.member_key, frames.c.token_id)
        .limit(1)
    )


def _pre_change_released_group_query(
    *, run_id: str, node_id: str | ColumnElement[str], group_id: str | ColumnElement[str]
) -> Select[tuple[str]]:
    return (
        select(node_states_table.c.state_id)
        .select_from(
            node_states_table.join(
                token_lineage_frames_table,
                (node_states_table.c.token_id == token_lineage_frames_table.c.token_id)
                & (node_states_table.c.run_id == token_lineage_frames_table.c.run_id),
            )
        )
        .where(
            node_states_table.c.run_id == run_id,
            node_states_table.c.node_id == node_id,
            token_lineage_frames_table.c.group_id == group_id,
            node_states_table.c.completed_at.isnot(None),
            node_states_table.c.status == NodeStateStatus.COMPLETED.value,
        )
    )


def _pre_change_has_released_coalesce_candidate(
    self: BarrierRestoreReadModel,
    *,
    run_id: str,
    candidates: Subquery,
    coalesce_closer_nodes: Mapping[str, str],
    fork_branch_closers: Mapping[str, str],
) -> Exists:
    records = group_records_table
    frames = token_lineage_frames_table.alias("roster_frame")
    losses = group_losses_table.alias("candidate_loss")
    # Keep crossed rosters and unauthenticated ledger rows visible to the per-group reader.
    bound_closer = case(dict(fork_branch_closers), value=frames.c.member_key)
    wrong_roster = (
        select(1)
        .where(
            frames.c.run_id == run_id,
            frames.c.group_id == candidates.c.group_id,
            or_(frames.c.kind != FrameKind.FORK.value, bound_closer.is_distinct_from(candidates.c.closer_name)),
        )
        .correlate(candidates)
        .exists()
    )
    wrong_loss = (
        select(1)
        .where(
            losses.c.run_id == run_id,
            losses.c.group_id == candidates.c.group_id,
            losses.c.closer_name == candidates.c.closer_name,
            ~group_losses.group_loss_has_frame(losses, kind=FrameKind.FORK),
        )
        .correlate(candidates)
        .exists()
    )
    closer_node = case(dict(coalesce_closer_nodes), value=candidates.c.closer_name)
    return (
        _pre_change_released_group_query(run_id=run_id, node_id=closer_node, group_id=candidates.c.group_id)
        .where(
            records.c.run_id == run_id,
            records.c.group_id == candidates.c.group_id,
            records.c.kind == FrameKind.FORK.value,
            ~wrong_roster,
            ~wrong_loss,
        )
        .correlate(candidates)
        .exists()
    )


@contextmanager
def _pre_change_group_scan_queries(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as patch:
        patch.setattr(execution_repository, "group_member_witness_query", _pre_change_member_witness_query)
        patch.setattr(restore_read_model, "group_member_witness_query", _pre_change_member_witness_query)
        patch.setattr(BarrierRestoreReadModel, "_has_released_coalesce_candidate", _pre_change_has_released_coalesce_candidate)
        yield


def _seed_group_scans(db: LandscapeDB, member_count: int, *, released: bool, groups: int = 1) -> None:
    _seed_run_and_nodes(db)
    for index in range(groups):
        suffix = "" if groups == 1 else f"-{index:04}"
        _seed_row_and_token(db, row_id=f"row{suffix}", token_id=f"root{suffix}", source_row_index=index)
        with db.engine.begin() as conn:
            _seed_group_scan(conn, member_count, released=released, suffix=suffix)


def _seed_group_scan(conn: Connection, member_count: int, *, released: bool, suffix: str) -> None:
    outer_id, inner_id, expansion_id = f"outer-group{suffix}", f"inner-group{suffix}", f"expansion{suffix}"
    outer = ("fork", outer_id, "outer-left")
    inner = ("fork", inner_id, "left")

    def add_token(token: str, parent: str, lineage: tuple[tuple[str, str, str], ...], *, ordinal: int = 0) -> None:
        token_id = f"{token}{suffix}"
        conn.execute(insert(tokens_table).values(token_id=token_id, row_id=f"row{suffix}", run_id=RUN_ID, created_at=_NOW))
        conn.execute(
            insert(token_parents_table).values(token_id=token_id, parent_token_id=f"{parent}{suffix}", run_id=RUN_ID, ordinal=ordinal)
        )
        conn.execute(
            insert(token_lineage_frames_table),
            [
                {"token_id": token_id, "run_id": RUN_ID, "depth": depth, "kind": kind, "group_id": group, "member_key": member}
                for depth, (kind, group, member) in enumerate(lineage)
            ],
        )

    add_token("opener", "root", (outer,))
    add_token("outer-right", "root", (("fork", outer_id, "outer-right"),), ordinal=1)
    add_token("z-left", "opener", (outer, inner))
    add_token("right", "opener", (outer, ("fork", inner_id, "right")), ordinal=1)
    for index in range(member_count - 1):
        token = f"a-desc-{index:02}"
        add_token(token, "z-left", (outer, inner, ("expand", expansion_id, f"{token}{suffix}")), ordinal=index)
    for group, kind, opener, width in (
        (outer_id, "fork", "root", 2),
        (inner_id, "fork", "opener", 2),
        (expansion_id, "expand", "z-left", member_count - 1),
    ):
        conn.execute(
            insert(group_records_table).values(
                run_id=RUN_ID, group_id=group, kind=kind, opener_token_id=f"{opener}{suffix}", member_count=width, created_at=_NOW
            )
        )
    losses = [("inner", inner_id, "left", "z-left")]
    if released:
        conn.execute(
            insert(node_states_table).values(
                state_id=f"released{suffix}",
                token_id=f"right{suffix}",
                run_id=RUN_ID,
                node_id=NODE_ID,
                step_index=1,
                claim_first_attempt=0,
                status=NodeStateStatus.COMPLETED.value,
                input_hash=fake_sha256("input"),
                output_hash=fake_sha256("output"),
                started_at=_NOW,
                completed_at=_NOW,
            )
        )
    else:
        losses.extend((("inner", inner_id, "right", "right"), ("outer", outer_id, "outer-left", "opener")))
    for closer, group, member, token in losses:
        record_group_loss(
            conn,
            run_id=RUN_ID,
            spec=GroupLossSpec(closer_name=closer, group_id=group, member_key=member, token_id=f"{token}{suffix}", reason="quarantined"),
            recorded_by=WORKER,
            now=_NOW,
        )


def _group_scan_candidates(factory: RecorderFactory, *, delivery: bool) -> list[tuple[str, str]]:
    reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
    return list(
        factory.barrier_restore.group_failure_candidates(
            run_id=RUN_ID,
            coalesce_closer_nodes={"inner": NODE_ID},
            collector_by_node={},
            empty_collector_by_opener={},
            scope_opener_nodes=(),
            fork_branch_closers={"outer-right": "outer", "right": "inner", "outer-left": "outer", "left": "inner"},
            enclosing_fork_closers={"inner": "outer"} if delivery else None,
            check_group_lineage=lambda group_id: reads._check_group_lineage(run_id=RUN_ID, group_id=group_id),
        )
    )


@pytest.mark.parametrize(
    ("delivery", "changed_field", "new_value"),
    [
        (False, None, None),
        (False, "kind", "expand"),
        (False, "member_key", "before"),
        (False, "member_key", "middle"),
        (False, "member_key", "zzz"),
        (False, "member_key", "outer-right"),
        (True, None, None),
        (True, "member_key", "outer-right"),
    ],
    ids=["released", "wrong-kind", "below", "between", "above", "other-closer", "delivered", "wrong-prefix"],
)
def test_group_scans_match_pre_change_queries(
    db: LandscapeDB, monkeypatch: pytest.MonkeyPatch, delivery: bool, changed_field: str | None, new_value: str | None
) -> None:
    _seed_group_scans(db, 16, released=not delivery)
    frames = token_lineage_frames_table
    if changed_field is not None:
        with db.engine.begin() as conn:
            changed = conn.execute(
                frames.update()
                .where(
                    frames.c.run_id == RUN_ID,
                    frames.c.token_id == ("a-desc-00" if delivery else "a-desc-14"),
                    frames.c.group_id == ("outer-group" if delivery else "inner-group"),
                )
                .values({changed_field: new_value})
            )
            assert changed.rowcount == 1
    with db.connection() as conn:
        expected_witness = min(
            (str(member_key), str(token_id))
            for member_key, token_id in conn.execute(
                select(frames.c.member_key, frames.c.token_id).where(frames.c.run_id == RUN_ID, frames.c.group_id == "inner-group")
            )
        )[1]
    factory = RecorderFactory(db)

    def read() -> tuple[str | None, list[tuple[str, str]]]:
        return (
            factory.execution.any_member_token_for_group(run_id=RUN_ID, group_id="inner-group"),
            _group_scan_candidates(factory, delivery=delivery),
        )

    with _pre_change_group_scan_queries(monkeypatch):
        reference = read()
    candidates = [] if changed_field is None else [("inner", "inner-group")]
    assert read() == reference == (expected_witness, candidates)


@pytest.mark.parametrize("site", ["member-witness", "release-roster", "delivered-witness"])
def test_group_scan_steps_are_flat_as_branch_grows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str) -> None:
    steps: list[int] = []
    reference_steps: list[int] = []
    # Isolate the delivery witness probe. The in-page member scan has its own growth pin.
    if site == "delivered-witness":
        monkeypatch.setattr(BarrierRestoreReadModel, "_has_invalid_group_member_lineage", staticmethod(lambda **_kwargs: false()))
    statement_fragment = "AS failure_witness" if site == "delivered-witness" else "token_lineage_frames"
    for member_count in (1, 16):
        path = tmp_path / f"branch-{member_count}.db"
        with LandscapeDB.from_url(f"sqlite:///{path}") as db:
            _seed_group_scans(db, member_count, released=site == "release-roster")
            factory = RecorderFactory(db)

            def read(factory: RecorderFactory = factory, member_count: int = member_count) -> None:
                if site == "member-witness":
                    expected = "z-left" if member_count == 1 else "a-desc-00"
                    assert factory.execution.any_member_token_for_group(run_id=RUN_ID, group_id="inner-group") == expected
                else:
                    assert _group_scan_candidates(factory, delivery=site == "delivered-witness") == []

            _, count = _measure_sqlite_read(db, path, read, statement_fragment=statement_fragment)
            steps.append(count)
            _restore_pre_change_group_scan_indexes(db)
            with _pre_change_group_scan_queries(monkeypatch):
                _, count = _measure_sqlite_read(db, path, read, statement_fragment=statement_fragment)
            reference_steps.append(count)

    assert reference_steps[0] < reference_steps[1], reference_steps
    if site == "release-roster":
        # The release probe looks at each carrier of the candidate group once and stops at the
        # first release. Measured 2026-12-22, sqlite 3.46.1: 821 and 1076 steps, 17 per carrier.
        assert 0 <= steps[1] - steps[0] <= 20 * 15, steps
    else:
        assert steps[0] == steps[1], steps


def test_release_check_grows_with_the_tokens_of_its_own_group_only(tmp_path: Path) -> None:
    def steps(name: str, *, members: int, groups: int = 1, other_rows: int = 0) -> int:
        path = tmp_path / f"{name}.db"
        with LandscapeDB.from_url(f"sqlite:///{path}") as db:
            _seed_group_scans(db, members, released=True, groups=groups)
            for index in range(other_rows):
                _seed_row_and_token(db, row_id=f"other-{index}", token_id=f"other-{index}", source_row_index=groups + index)
            factory = RecorderFactory(db)

            def read() -> None:
                assert _group_scan_candidates(factory, delivery=False) == []

            _, count = _measure_sqlite_read(db, path, read, statement_fragment="released_carrier")
        return count

    small, large, larger = (steps(f"members-{count}", members=count) for count in (16, 1024, 2048))
    print(f"release check: members 16/1024/2048 {small}/{large}/{larger}")
    # Linear in the tokens that carry the candidate group's frame. Measured 17 steps for each.
    assert (larger - large) / 1024 == pytest.approx((large - small) / 1008, rel=0.01)
    assert (large - small) / 1008 <= 20

    # Nothing else in the run is read: other rows cost nothing, and each group costs the same.
    crowded = steps("other-rows", members=16, other_rows=2000)
    few, many = (steps(f"groups-{count}", members=16, groups=count) for count in (8, 64))
    print(f"release check: with 2000 other rows {crowded}; 8/64 groups {few}/{many}")
    assert crowded == small
    assert many <= few * 64 / 8


_SETTLED_GROUP_COUNTS = (5, 50, 500)
_SETTLED_CARRIER_WIDTHS = (2, 8)
# measured: 2026-12-23, sqlite 3.46.1. VM steps at 5/50/500 groups: width 2 (20/200/2000
# carrier frames) 3464/33479/333629; width 8 (110/1100/11000 frames) 9884/97679/975629.
# Secants per added carrier frame: width 2 166.75 and 166.75; width 8 88.68 and 88.68.
# Numbering the candidates, so that the last group of a full page can be told, costs 72
# steps a group. The spread is between a width's two secants, so per-group fixed cost
# cannot hide a steeper later interval. The per-frame cap is the measured maximum, 173.20
# at 5 groups of width 2, with 5% headroom.
_MAX_VM_STEP_SLOPE_SPREAD_PER_CARRIER_FRAME = 1.0
_MAX_VM_STEPS_PER_CARRIER_FRAME = 182.0

_WIDTH_SERIES_GROUP_COUNT = 5
_WIDTH_SERIES_CARRIER_WIDTHS = (2, 8, 32)
# measured: 2026-12-14, sqlite 3.46.1, 5 groups at widths 2/8/32 (20/110/470 carrier
# frames). The fixed tree's two secants are equal (spread 0); with every carrier
# counting its own group's frames they are 86.0 and 116.0 (spread 30.0).
_MAX_WIDTH_SERIES_SLOPE_SPREAD_PER_CARRIER_FRAME = 5.0


@dataclass(frozen=True)
class _PageFrameScalingSample:
    groups: int
    carrier_width: int
    carrier_frames: int
    statement_count: int
    returned_rows: int
    vm_steps: int


def _measure_page_query_frame_scaling(tmp_path: Path, points: Iterable[tuple[int, int]]) -> list[_PageFrameScalingSample]:
    samples = []
    frames = token_lineage_frames_table
    losses = group_losses_table
    for carrier_width, group_count in points:
        path = tmp_path / f"delivered-{group_count}-{carrier_width}.db"
        with LandscapeDB.from_url(f"sqlite:///{path}") as db:
            _seed_group_scans(db, carrier_width - 1, released=False, groups=group_count)
            factory = RecorderFactory(db)
            with db.connection() as conn:
                groups = tuple(
                    conn.execute(
                        select(losses.c.group_id).where(losses.c.run_id == RUN_ID, losses.c.closer_name == "inner").distinct()
                    ).scalars()
                )
                carriers = select(frames.c.token_id).where(frames.c.run_id == RUN_ID, frames.c.group_id.in_(groups)).distinct().subquery()
                carrier_count, carrier_frames = conn.execute(
                    select(func.count(frames.c.token_id.distinct()), func.count())
                    .select_from(frames.join(carriers, carriers.c.token_id == frames.c.token_id))
                    .where(frames.c.run_id == RUN_ID)
                ).one()
            assert len(groups) == group_count
            assert carrier_count == group_count * carrier_width
            assert carrier_frames == group_count * (4 + 3 * (carrier_width - 2))
            with _capture_sqlite_reads(db) as captured:
                assert _group_scan_candidates(factory, delivery=True) == []
            (delivery,) = captured
            assert "AS failure_witness" in delivery[0]
            assert "AS member_path" in delivery[0]
            with closing(sqlite3.connect(path)) as conn:
                rows, steps = _replay_sqlite_read(conn, delivery)
            # No group here owes work and none ends a full page, so nothing is returned.
            assert rows == []
            samples.append(_PageFrameScalingSample(group_count, carrier_width, carrier_frames, len(captured), len(rows), steps))
    return samples


def _page_frame_scaling_slopes(samples: list[_PageFrameScalingSample]) -> dict[int, list[float]]:
    slopes: dict[int, list[float]] = {}
    for width in _SETTLED_CARRIER_WIDTHS:
        points = sorted((sample for sample in samples if sample.carrier_width == width), key=lambda sample: sample.groups)
        slopes[width] = [
            (right.vm_steps - left.vm_steps) / (right.carrier_frames - left.carrier_frames) for left, right in pairwise(points)
        ]
    return slopes


def test_delivered_group_member_check_work_scales_with_members(tmp_path: Path) -> None:
    samples = _measure_page_query_frame_scaling(tmp_path, product(_SETTLED_CARRIER_WIDTHS, _SETTLED_GROUP_COUNTS))
    slopes = _page_frame_scaling_slopes(samples)
    # Compare the two adjacent-interval secants at each width. Linear work
    # gives equal secants; a per-group rescan of settled history makes the
    # later interval steeper. Widths are compared only with themselves, since
    # each group's fixed probe cost is spread over a different carrier count.
    max_spread = _MAX_VM_STEP_SLOPE_SPREAD_PER_CARRIER_FRAME
    max_steps = _MAX_VM_STEPS_PER_CARRIER_FRAME
    for width, width_slopes in slopes.items():
        assert min(width_slopes) > 0, (width, samples, slopes)
        assert max(width_slopes) - min(width_slopes) <= max_spread, (width, samples, slopes)
    assert all(sample.vm_steps <= max_steps * sample.carrier_frames for sample in samples), samples


def test_delivered_group_member_check_work_scales_with_group_width(tmp_path: Path) -> None:
    points = ((width, _WIDTH_SERIES_GROUP_COUNT) for width in _WIDTH_SERIES_CARRIER_WIDTHS)
    samples = sorted(_measure_page_query_frame_scaling(tmp_path, points), key=lambda sample: sample.carrier_width)
    # The group count is fixed, so per-group cost cancels and each secant is the
    # cost of one more carrier frame inside a group. Linear work gives equal
    # secants; a carrier that rescans its own group makes the wider interval steeper.
    slopes = [(right.vm_steps - left.vm_steps) / (right.carrier_frames - left.carrier_frames) for left, right in pairwise(samples)]
    assert min(slopes) > 0, (samples, slopes)
    assert max(slopes) - min(slopes) <= _MAX_WIDTH_SERIES_SLOPE_SPREAD_PER_CARRIER_FRAME, (samples, slopes)


_MALFORMED_FRAME_VALUES = (
    ("empty-group-id", "group_id", "", "invalid group_id"),
    ("empty-member-key", "member_key", "", "invalid member_key"),
    ("fractional-repeated-floor", "depth", 1.5, "invalid depth"),
    ("fractional-dense-floor", "depth", 2.5, "invalid depth"),
    ("integer-member-key", "member_key", 7, "invalid member_key"),
)


def _prepare_group_scan_lineage(db: LandscapeDB, layout: str, *, integer_member_key: bool) -> None:
    frames = token_lineage_frames_table
    with db.engine.begin() as conn:
        if layout == "carrier-suffix":
            conn.execute(
                insert(frames),
                [
                    {
                        "token_id": "z-left",
                        "run_id": RUN_ID,
                        "depth": depth,
                        "kind": FrameKind.EXPAND.value,
                        "group_id": f"suffix-{depth}",
                        "member_key": "z-left",
                    }
                    for depth in (2, 3)
                ],
            )
        elif layout == "opener":
            carriers = select(frames.c.token_id).where(frames.c.run_id == RUN_ID, frames.c.group_id == "inner-group")
            members = tuple(conn.execute(carriers).scalars())
            conn.execute(
                frames.update()
                .where(frames.c.run_id == RUN_ID, frames.c.token_id.in_(members), frames.c.depth > 0)
                .values(depth=frames.c.depth + 3)
            )
            conn.execute(
                insert(frames),
                [
                    {
                        "token_id": token_id,
                        "run_id": RUN_ID,
                        "depth": depth,
                        "kind": FrameKind.FORK.value,
                        "group_id": f"prefix-{depth}",
                        "member_key": f"branch-{depth}",
                    }
                    for token_id in ("opener", *members)
                    for depth in (1, 2, 3)
                ],
            )
        if integer_member_key:
            # SQLite's TEXT affinity stores an ordinary integer assignment as
            # text. Use a test-only copy without affinity on member_key to
            # exercise an integer storage class without coercion.
            conn.exec_driver_sql(
                "CREATE TABLE frame_copy AS "
                "SELECT token_id, run_id, depth, kind, group_id, +member_key AS member_key FROM token_lineage_frames"
            )
            conn.exec_driver_sql("DROP TABLE token_lineage_frames")
            conn.exec_driver_sql("ALTER TABLE frame_copy RENAME TO token_lineage_frames")


@pytest.mark.parametrize(
    ("token_id", "edits", "expected_error", "layout"),
    [
        pytest.param("z-left", (), None, "original", id="clean"),
        pytest.param("z-left", ((1, {"depth": 2}),), "non-dense depths", "original", id="non-witness-gap"),
        pytest.param("a-desc-00", ((2, {"depth": 3}),), "non-dense depths", "original", id="witness-gap"),
        pytest.param("z-left", ((1, {"kind": FrameKind.EXPAND.value}),), None, "original", id="wrong-kind"),
        pytest.param("z-left", ((0, {"member_key": "unbound"}),), "lineage prefix disagrees with opener", "original", id="missing-binding"),
        pytest.param(
            "z-left", ((0, {"member_key": "outer-right"}),), "lineage prefix disagrees with opener", "original", id="crossed-non-witness"
        ),
        pytest.param(
            "a-desc-00", ((0, {"member_key": "outer-right"}),), "lineage prefix disagrees with opener", "original", id="crossed-witness"
        ),
        pytest.param(
            "z-left", ((0, {"kind": FrameKind.EXPAND.value}),), "lineage prefix disagrees with opener", "original", id="crossed-prefix-kind"
        ),
        pytest.param(
            "z-left", ((0, {"group_id": "expansion"}),), "lineage prefix disagrees with opener", "original", id="crossed-prefix-group"
        ),
        pytest.param(
            "a-desc-00",
            ((0, None), (1, {"depth": 0}), (2, {"depth": 1})),
            "lineage prefix disagrees with opener",
            "original",
            id="witness-outermost",
        ),
        pytest.param("a-desc-00", ((2, {"group_id": "inner-group"}),), "exactly one group lineage frame", "original", id="repeated-group"),
        pytest.param("opener", ((0, {"depth": -1}),), "invalid depth", "original", id="negative-opener-depth"),
        pytest.param("opener", ((0, {"depth": 1}),), "non-dense depths", "original", id="opener-gap"),
        pytest.param("z-left", (), None, "carrier-suffix", id="clean-four-frame-carrier"),
        pytest.param("opener", (), None, "opener", id="clean-four-frame-opener"),
        pytest.param("z-left", ((0, {"group_id": ""}),), "invalid group_id", "original", id="prefix-empty-group-id"),
        pytest.param("z-left", ((0, {"member_key": ""}),), "invalid member_key", "original", id="prefix-empty-member-key"),
        *[
            pytest.param(token_id, ((2, {field: value}),), diagnostic, layout, id=f"{layout}-{name}")
            for layout, token_id in (("carrier-suffix", "z-left"), ("opener", "opener"))
            for name, field, value, diagnostic in _MALFORMED_FRAME_VALUES
        ],
    ],
)
def test_group_member_density_sql_agrees_with_python(
    db: LandscapeDB, token_id: str, edits: tuple[tuple[int, dict[str, object] | None], ...], expected_error: str | None, layout: str
) -> None:
    _seed_group_scans(db, 16, released=False)
    group_id = "inner-group"
    frames = token_lineage_frames_table
    factory = RecorderFactory(db)
    assert factory.execution.any_member_token_for_group(run_id=RUN_ID, group_id=group_id) == "a-desc-00"
    _prepare_group_scan_lineage(
        db, layout, integer_member_key=any(change is not None and type(change.get("member_key")) is int for _, change in edits)
    )
    if edits:
        with db.engine.begin() as conn:
            for depth, change in edits:
                at_depth = (frames.c.run_id == RUN_ID, frames.c.token_id == token_id, frames.c.depth == depth)
                edit = frames.delete().where(*at_depth) if change is None else frames.update().where(*at_depth).values(change)
                assert conn.execute(edit).rowcount == 1
                if change is not None and type(change.get("member_key")) is int:
                    assert conn.execute(select(func.typeof(frames.c.member_key)).where(*at_depth)).scalar_one() == "integer"
                if change is not None and layout == "opener":
                    # Keep matching prefixes so these cases isolate malformed
                    # values from the existing crossed-prefix and extent checks.
                    own_frame = frames.alias("inner_carrier")
                    carriers = select(own_frame.c.token_id).where(own_frame.c.run_id == RUN_ID, own_frame.c.group_id == group_id)
                    conn.execute(
                        frames.update()
                        .where(frames.c.run_id == RUN_ID, frames.c.token_id.in_(carriers), frames.c.depth == depth)
                        .values(change)
                    )

    with db.connection() as conn:
        sql_refuses = conn.execute(
            select(
                BarrierRestoreReadModel._has_invalid_group_member_lineage(run_id=RUN_ID, group_id=group_id, dialect_name=conn.dialect.name)
            )
        ).scalar_one()
    reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
    try:
        reads._check_group_lineage(run_id=RUN_ID, group_id=group_id)
    except AuditIntegrityError as error:
        assert expected_error is not None and expected_error in str(error)
        assert repr(group_id) in str(error) and repr(token_id) in str(error)
        python_refuses = True
    else:
        python_refuses = False

    # The kind of a group's own frame and its closer binding have independent readers.
    # M4 (only check min(depth)) incorrectly admits both zero-based gap fixtures.
    assert sql_refuses == python_refuses == (expected_error is not None)


@pytest.mark.parametrize(
    ("field", "value", "diagnostic"),
    [pytest.param(field, value, diagnostic, id=name) for name, field, value, diagnostic in _MALFORMED_FRAME_VALUES]
    + [pytest.param("depth", -1, "invalid depth", id="negative-depth"), pytest.param("kind", "unknown", "invalid kind", id="unknown-kind")],
)
def test_lineage_loader_rejects_malformed_frame_values(db: LandscapeDB, field: str, value: object, diagnostic: str) -> None:
    _seed_group_scans(db, 2, released=False)
    _prepare_group_scan_lineage(db, "carrier-suffix", integer_member_key=type(value) is int and field == "member_key")
    frames = token_lineage_frames_table
    token_id = "z-left"
    with db.engine.begin() as conn:
        if field == "kind":
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
        try:
            changed = conn.execute(
                frames.update().where(frames.c.run_id == RUN_ID, frames.c.token_id == token_id, frames.c.depth == 2).values({field: value})
            )
            assert changed.rowcount == 1
        finally:
            if field == "kind":
                conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")
    factory = RecorderFactory(db)
    with pytest.raises(AuditIntegrityError, match=diagnostic) as caught:
        factory.data_flow.load_lineage_paths(RUN_ID, [token_id])
    assert repr(token_id) in str(caught.value)
    assert repr(RUN_ID) in str(caught.value)


def _spy_on_carrier_pages(factory: RecorderFactory, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    pages: list[tuple[str, ...]] = []
    load = factory.data_flow.load_lineage_paths

    def spy(run_id: str, token_ids: Sequence[str]) -> dict[str, tuple[LineageFrame, ...]]:
        pages.append(tuple(token_ids))
        return load(run_id, token_ids)

    monkeypatch.setattr(factory.data_flow, "load_lineage_paths", spy)
    return pages


@pytest.mark.parametrize("carriers", [5, 6, 7, 17])
def test_group_lineage_check_holds_one_page_of_descendants(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch, carriers: int) -> None:
    monkeypatch.setattr(data_flow_repository, "_GROUP_LINEAGE_PAGE_SIZE", 3)
    _seed_group_scans(db, carriers - 1, released=False)
    factory = RecorderFactory(db)
    pages = _spy_on_carrier_pages(factory, monkeypatch)
    reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)

    reads._check_group_lineage(run_id=RUN_ID, group_id="inner-group")

    opener, *members = pages
    assert opener == ("opener",)
    assert max(map(len, members)) <= 3
    checked = [token for page in members for token in page]
    expected = {"z-left", "right", *(f"a-desc-{index:02}" for index in range(carriers - 2))}
    assert len(checked) == carriers and set(checked) == expected


def test_group_lineage_check_refuses_damage_on_the_last_page(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(data_flow_repository, "_GROUP_LINEAGE_PAGE_SIZE", 3)
    _seed_group_scans(db, 16, released=False)
    factory = RecorderFactory(db)
    frames = token_lineage_frames_table
    # "right" is the greatest member key, so its carrier is read last.
    with db.engine.begin() as conn:
        crossed = conn.execute(
            frames.update()
            .where(frames.c.run_id == RUN_ID, frames.c.token_id == "right", frames.c.depth == 0)
            .values(member_key="outer-right")
        )
        assert crossed.rowcount == 1
    pages = _spy_on_carrier_pages(factory, monkeypatch)
    reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)

    with pytest.raises(AuditIntegrityError, match=r"token 'right' lineage prefix disagrees with opener"):
        reads._check_group_lineage(run_id=RUN_ID, group_id="inner-group")

    assert len(pages) > 2 and "right" in pages[-1]


@pytest.mark.parametrize("key", [b"left", 7, ""], ids=["bytes", "integer", "empty"])
def test_member_roster_refuses_a_key_no_writer_produces(db: LandscapeDB, key: object) -> None:
    _seed_group_scans(db, 2, released=False)
    # A copy without column affinity keeps the integer storage class.
    _prepare_group_scan_lineage(db, "original", integer_member_key=True)
    with db.engine.begin() as conn:
        changed = conn.exec_driver_sql(
            "UPDATE token_lineage_frames SET member_key = ? WHERE token_id = 'z-left' AND group_id = 'inner-group'", (key,)
        )
        assert changed.rowcount == 1
    factory = RecorderFactory(db)

    for read in (factory.execution.member_keys_for_group, factory.barrier_restore.get_group_member_keys):
        assert set(read(run_id=RUN_ID, group_id="outer-group")) == {"outer-left", "outer-right"}
        with pytest.raises(AuditIntegrityError, match=r"inner-group.*invalid member_key"):
            read(run_id=RUN_ID, group_id="inner-group")


def test_delivered_group_density_disagreement_refuses(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_group_scans(db, 1, released=False)
    monkeypatch.setattr(BarrierRestoreReadModel, "_has_invalid_group_member_lineage", staticmethod(lambda **_kwargs: ~false()))
    with pytest.raises(AuditIntegrityError, match=r"SQL and Python member lineage checks disagree.*inner-group"):
        _group_scan_candidates(RecorderFactory(db), delivery=True)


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
