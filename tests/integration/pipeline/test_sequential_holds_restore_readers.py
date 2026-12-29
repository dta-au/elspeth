"""What the restore readers make of a token that was held more than once.

A passthrough aggregation releases the token it held, so a later aggregation
can hold the same token again and the token then carries one non-completed
BUFFERED outcome per hold. Each test stops a run of several rows while a later
step holds some of them and asks one reader of the stopped run's durable
state. The corrupt histories are written beside the legal ones, on some of the
held tokens only.
"""

from __future__ import annotations

import dataclasses
import hashlib
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, select, update

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import AggregationMemberAction, BatchStatus, FrameKind, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError
from elspeth.contracts.identity import LineageFrame, lineage_path_from_json
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    batches_table,
    edges_table,
    nodes_table,
    runs_table,
    token_outcomes_table,
    token_work_items_table,
)
from tests.integration.pipeline.test_sequential_holds_resume import (
    TRIPLE,
    TWO_PASSTHROUGH,
    CutAtRead,
    NewDatabase,
    ProcessFault,
    build,
    fault_before_release,
    pipeline_body,
    resume,
    run,
    step_names,
)


@pytest.fixture
def new_database() -> NewDatabase:
    """A database URL for each run of a test; None is a SQLite file beside the run's own files.

    The PostgreSQL twin of the resume module runs the same tests with its own fixture of this name.
    """
    return lambda: None


THREE_PASSTHROUGH = ("passthrough", "passthrough", "passthrough")


def _stopped_with_the_second_step_holding(
    root: Path, kinds: tuple[str, ...], database_url: NewDatabase
) -> tuple[dict[str, Any], str, list[str]]:
    """Stop a run once its second step has recorded several holds; return it, its run id and the held token ids."""
    names = step_names(kinds)
    env = build(root, pipeline_body(kinds), database_url=database_url())

    def adopted_by_the_second_step() -> list[str]:
        with env["db"].connection() as conn:
            return [
                str(token_id)
                for token_id, key in conn.execute(
                    select(token_work_items_table.c.token_id, token_work_items_table.c.barrier_key)
                    .where(token_work_items_table.c.status == TokenWorkStatus.BLOCKED.value)
                    .where(token_work_items_table.c.barrier_adopted_epoch.is_not(None))
                    .order_by(token_work_items_table.c.token_id)
                )
                if key is not None and names[1] in key
            ]

    signal = CutAtRead(env, names, cut_when=lambda _held: len(adopted_by_the_second_step()) >= 2)
    with pytest.raises(GracefulShutdownError):
        run(env, signal)
    assert signal.cut_state is not None
    with env["db"].connection() as conn:
        run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
    held = adopted_by_the_second_step()
    assert len(held) >= 2
    return env, run_id, held


def _node_id(env: dict[str, Any], step: str) -> str:
    with env["db"].connection() as conn:
        (node_id,) = (str(node) for (node,) in conn.execute(select(nodes_table.c.node_id)) if step in str(node))
    return node_id


def _buffered_rows(env: dict[str, Any], token_id: str) -> list[Any]:
    """A token's BUFFERED rows with their aggregation node, in pipeline order (node ids carry the step names)."""
    with env["db"].connection() as conn:
        rows = conn.execute(
            select(token_outcomes_table, batches_table.c.aggregation_node_id)
            .join(batches_table, batches_table.c.batch_id == token_outcomes_table.c.batch_id)
            .where(token_outcomes_table.c.token_id == token_id)
            .where(token_outcomes_table.c.path == TerminalPath.BUFFERED.value)
        ).all()
    order = ("eof_buffer", "passthrough_1", "passthrough_2", "passthrough_3")
    return sorted(
        rows, key=lambda row: (next(index for index, step in enumerate(order) if step in row.aggregation_node_id), row.outcome_id)
    )


def _add_buffered_row(env: dict[str, Any], run_id: str, token_id: str, batch_id: str) -> None:
    with env["db"].engine.begin() as conn:
        template = conn.execute(
            select(token_outcomes_table.c.recorded_at).where(token_outcomes_table.c.token_id == token_id).limit(1)
        ).scalar_one()
        conn.execute(
            insert(token_outcomes_table).values(
                outcome_id=f"out_extra_{token_id[:8]}_{batch_id[:8]}",
                run_id=run_id,
                token_id=token_id,
                outcome=None,
                path=TerminalPath.BUFFERED.value,
                completed=0,
                recorded_at=template,
                batch_id=batch_id,
            )
        )


def _add_draft_batch(env: dict[str, Any], run_id: str, node_id: str, token_id: str) -> str:
    with env["db"].engine.begin() as conn:
        created_at = conn.execute(select(batches_table.c.created_at).limit(1)).scalar_one()
        batch_id = f"extra_batch_{node_id[-8:]}_{token_id[:8]}"
        conn.execute(
            insert(batches_table).values(
                batch_id=batch_id,
                run_id=run_id,
                aggregation_node_id=node_id,
                attempt=0,
                status=BatchStatus.DRAFT.value,
                created_at=created_at,
            )
        )
    return batch_id


def _second_acceptance(env: dict[str, Any], run_id: str, token_id: str, how: str) -> None:
    """Write the acceptance a double write would leave for a token that is legally held twice."""
    _buffer, first, second = _buffered_rows(env, token_id)
    if how == "same-batch":
        _add_buffered_row(env, run_id, token_id, str(second.batch_id))
    elif how == "another-batch-of-the-same-step":
        _add_buffered_row(env, run_id, token_id, _add_draft_batch(env, run_id, str(second.aggregation_node_id), token_id))
    elif how == "open-batch-of-a-later-step":
        _add_buffered_row(env, run_id, token_id, _add_draft_batch(env, run_id, _node_id(env, "passthrough_3"), token_id))
    elif how == "settled-batch-again":
        _add_buffered_row(env, run_id, token_id, str(first.batch_id))
    elif how == "release-receipt-is-not-a-continue":
        # The first step's receipt no longer says the token went on: that hold is open again.
        with env["db"].engine.begin() as conn:
            changed = conn.execute(
                update(aggregation_result_members_table)
                .where(aggregation_result_members_table.c.token_id == token_id)
                .where(aggregation_result_members_table.c.batch_id == first.batch_id)
                .values(action=AggregationMemberAction.DROP_FILTERED.value)
            )
        assert changed.rowcount == 1
    else:
        raise AssertionError(how)


def _holds(env: dict[str, Any], token_id: str) -> tuple[Any, Any, Any]:
    """The acceptances of the buffer, the first step and the second step for one held token."""
    buffer, first, second = _buffered_rows(env, token_id)
    assert len({buffer.aggregation_node_id, first.aggregation_node_id, second.aggregation_node_id}) == 3
    assert second.aggregation_node_id == _node_id(env, "passthrough_2")
    return buffer, first, second


def test_two_holds_of_one_token_in_a_row_are_not_a_duplicate_acceptance(tmp_path: Path, new_database: NewDatabase) -> None:
    env, run_id, held = _stopped_with_the_second_step_holding(tmp_path, THREE_PASSTHROUGH, new_database)
    try:
        for token_id in held:
            buffer, first, _second = _holds(env, token_id)
            with env["db"].connection() as conn:
                settled = conn.execute(
                    select(aggregation_result_members_table.c.batch_id, aggregation_result_members_table.c.action).where(
                        aggregation_result_members_table.c.token_id == token_id
                    )
                ).all()
            # Only the holds before the open one have their release receipt.
            assert sorted(settled) == sorted([(buffer.batch_id, "continue_passthrough"), (first.batch_id, "continue_passthrough")])
        assert RecorderFactory(env["db"]).barrier_restore.find_duplicate_live_buffered_acceptances(run_id) == []
    finally:
        env["db"].close()


@pytest.mark.parametrize(
    "how",
    [
        "same-batch",
        "another-batch-of-the-same-step",
        "open-batch-of-a-later-step",
        "settled-batch-again",
        "release-receipt-is-not-a-continue",
    ],
)
def test_a_double_write_beside_a_settled_hold_is_still_a_duplicate_acceptance(tmp_path: Path, new_database: NewDatabase, how: str) -> None:
    """Settled holds excuse neither a second row in one step nor a second open hold elsewhere.

    A corrupted token with an added row then has four: two settled holds and
    two more, of which ``open-batch-of-a-later-step`` is two open holds in
    different batches of different steps. The last case adds no row.
    """
    env, run_id, held = _stopped_with_the_second_step_holding(tmp_path, THREE_PASSTHROUGH, new_database)
    try:
        reads = RecorderFactory(env["db"]).barrier_restore
        assert reads.find_duplicate_live_buffered_acceptances(run_id) == []
        # Two of the held tokens get the extra acceptance; every other held token stays legal.
        corrupted = sorted(held[:2])
        assert len(held) > len(corrupted) or len(held) == 2
        for token_id in corrupted:
            _second_acceptance(env, run_id, token_id, how)
            assert len(_buffered_rows(env, token_id)) == (3 if how == "release-receipt-is-not-a-continue" else 4)
        assert reads.find_duplicate_live_buffered_acceptances(run_id) == [(token_id, 2) for token_id in corrupted]
        recovery = RecoveryManager(env["db"], env["checkpoints"])
        with pytest.raises(AuditIntegrityError, match="duplicate live BUFFERED acceptances"):
            env["orchestrator"].resume(
                resume_point=recovery.get_resume_point(run_id, env["graph"]),
                config=env["config"],
                graph=env["graph"],
                settings=env["settings"],
                payload_store=env["payload_store"],
            )
    finally:
        env["db"].close()


@pytest.mark.parametrize("opened", ["first-of-three", "middle-of-three"])
def test_an_open_hold_before_a_settled_one_is_a_duplicate_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_database: NewDatabase, opened: str
) -> None:
    """One open hold is legal only as the token's latest hold.

    The fault leaves three tokens with three settled holds each and nothing
    open: the second step's batch is COMPLETED and not yet released. Two of
    them then lose the release receipt of an earlier hold.
    """
    url = new_database()
    env = build(tmp_path, pipeline_body(TWO_PASSTHROUGH), database_url=url)
    try:
        with monkeypatch.context() as patch:
            fault_before_release(patch, "passthrough_2", 1)
            with pytest.raises(ProcessFault, match="fault before"):
                run(env, threading.Event())
        with env["db"].connection() as conn:
            run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
            tokens = sorted(
                str(token_id)
                for (token_id,) in conn.execute(
                    select(aggregation_result_members_table.c.token_id)
                    .join(batches_table, batches_table.c.batch_id == aggregation_result_members_table.c.batch_id)
                    .where(batches_table.c.aggregation_node_id == _node_id(env, "passthrough_2"))
                )
            )
        assert len(tokens) == 3
        reads = RecorderFactory(env["db"]).barrier_restore
        assert reads.find_duplicate_live_buffered_acceptances(run_id) == []
        corrupted = tokens[:2]
        for token_id in corrupted:
            buffer, first, _second = _holds(env, token_id)
            reopened = buffer if opened == "first-of-three" else first
            with env["db"].engine.begin() as conn:
                changed = conn.execute(
                    update(aggregation_result_members_table)
                    .where(aggregation_result_members_table.c.token_id == token_id)
                    .where(aggregation_result_members_table.c.batch_id == reopened.batch_id)
                    .values(action=AggregationMemberAction.DROP_FILTERED.value)
                )
            assert changed.rowcount == 1
        # The open hold and every hold after it.
        conflicting = 3 if opened == "first-of-three" else 2
        assert reads.find_duplicate_live_buffered_acceptances(run_id) == [(token_id, conflicting) for token_id in corrupted]
    finally:
        env["db"].close()
    fresh = build(tmp_path, pipeline_body(TWO_PASSTHROUGH), purpose=SinkEffectExecutionPurpose.RESUME, database_url=url)
    try:
        with pytest.raises(AuditIntegrityError, match="duplicate live BUFFERED acceptances"):
            resume(fresh)
    finally:
        fresh["db"].close()


def test_a_hold_at_a_node_without_a_sequence_number_is_reported(tmp_path: Path, new_database: NewDatabase) -> None:
    """Nothing orders such a hold, so every token it holds is refused."""
    env, run_id, held = _stopped_with_the_second_step_holding(tmp_path, THREE_PASSTHROUGH, new_database)
    try:
        reads = RecorderFactory(env["db"]).barrier_restore
        assert reads.find_duplicate_live_buffered_acceptances(run_id) == []
        with env["db"].engine.begin() as conn:
            changed = conn.execute(
                update(nodes_table).where(nodes_table.c.node_id == _node_id(env, "passthrough_2")).values(sequence_in_pipeline=None)
            )
        assert changed.rowcount == 1
        assert reads.find_duplicate_live_buffered_acceptances(run_id) == [(token_id, 1) for token_id in sorted(held)]
    finally:
        env["db"].close()


@pytest.mark.parametrize(
    "kinds",
    [TRIPLE, ("row_union", "passthrough"), ("coalesce", "transform"), ("collector", "passthrough"), ("queue", "passthrough")],
    ids="-".join,
)
def test_the_stored_node_sequence_orders_every_edge_and_a_resume_keeps_it(
    tmp_path: Path, new_database: NewDatabase, kinds: tuple[str, ...]
) -> None:
    """The order the duplicate hold check relies on: unique, never NULL, rising along every edge, written once per run."""
    url = new_database()
    names = step_names(kinds)
    env = build(tmp_path, pipeline_body(kinds), database_url=url)

    def sequences(of: dict[str, Any]) -> dict[str, int | None]:
        with of["db"].connection() as conn:
            return {
                str(node_id): sequence
                for node_id, sequence in conn.execute(select(nodes_table.c.node_id, nodes_table.c.sequence_in_pipeline))
            }

    try:
        with pytest.raises(ProcessFault):
            run(env, CutAtRead(env, names, cut_when=lambda held: any(count for _name, count in held), fault=True))
        before = sequences(env)
        assert None not in before.values() and len(set(before.values())) == len(before)
        with env["db"].connection() as conn:
            edges = conn.execute(select(edges_table.c.from_node_id, edges_table.c.to_node_id)).all()
        assert len(edges) >= len(before) - 1
        assert all(before[str(source)] < before[str(target)] for source, target in edges), edges
    finally:
        env["db"].close()
    fresh = build(tmp_path, pipeline_body(kinds), purpose=SinkEffectExecutionPurpose.RESUME, database_url=url)
    try:
        resume(fresh)
        assert sequences(fresh) == before
    finally:
        fresh["db"].close()


def test_a_step_reads_only_its_own_acceptance_of_a_token_held_before(tmp_path: Path, new_database: NewDatabase) -> None:
    env, run_id, held = _stopped_with_the_second_step_holding(tmp_path, THREE_PASSTHROUGH, new_database)
    try:
        reads = RecorderFactory(env["db"]).barrier_restore
        for token_id in held:
            buffer, first, second = _holds(env, token_id)
            ref = TokenRef(token_id=token_id, run_id=run_id)
            assert {row.batch_id for row in reads.list_live_buffered_outcomes(ref)} == {buffer.batch_id, first.batch_id, second.batch_id}
            for hold in (buffer, first, second):
                own = reads.list_live_buffered_outcomes(ref, aggregation_node_id=hold.aggregation_node_id)
                assert [row.batch_id for row in own] == [hold.batch_id]
            assert reads.list_live_buffered_outcomes(ref, aggregation_node_id=_node_id(env, "passthrough_3")) == []
    finally:
        env["db"].close()


def test_a_step_owes_no_release_for_the_completed_batch_of_an_earlier_step(tmp_path: Path, new_database: NewDatabase) -> None:
    env, run_id, held = _stopped_with_the_second_step_holding(tmp_path, THREE_PASSTHROUGH, new_database)
    try:
        reads = RecorderFactory(env["db"]).barrier_restore
        # Every held token is a member of a completed batch of the buffer and of the first step.
        assert all(len(_buffered_rows(env, token_id)) == 3 for token_id in held)
        assert (
            reads.list_committed_aggregation_output_receipts(
                run_id, aggregation_node_id=_node_id(env, "passthrough_2"), blocked_token_ids=held
            )
            == ()
        )
    finally:
        env["db"].close()


@dataclasses.dataclass(frozen=True)
class _HeldItem:
    """The fields of a held journal row that the lineage check reads."""

    token_id: str
    barrier_key: str
    lineage_path: tuple[LineageFrame, ...]


def _held_items(env: dict[str, Any]) -> list[Any]:
    with env["db"].connection() as conn:
        return [
            _HeldItem(str(token_id), str(key), lineage_path_from_json(path))
            for token_id, key, path in conn.execute(
                select(token_work_items_table.c.token_id, token_work_items_table.c.barrier_key, token_work_items_table.c.lineage_path_json)
                .where(token_work_items_table.c.status == TokenWorkStatus.BLOCKED.value)
                .where(token_work_items_table.c.barrier_key.is_not(None))
            )
        ]


def test_a_row_union_release_is_the_only_lineage_change_restore_accepts(tmp_path: Path, new_database: NewDatabase) -> None:
    env, run_id, held = _stopped_with_the_second_step_holding(tmp_path, ("row_union", "passthrough"), new_database)
    try:
        reads = RecorderFactory(env["db"]).barrier_restore
        items = [item for item in _held_items(env) if item.token_id in held]
        assert len(items) == len(held) >= 2
        # The union popped each held token's FORK frame; its recorded frames still carry it.
        assert all(item.lineage_path == () for item in items)
        assert all([frame.kind for frame in path] == [FrameKind.FORK] for path in reads._load_lineage_paths(run_id, held).values())
        reads.verify_lineage_journal_consistency(run_id, items)
        forged = dataclasses.replace(items[-1], lineage_path=(LineageFrame(FrameKind.EXPAND, "group", "0"),))
        with pytest.raises(AuditIntegrityError, match="lineage journal/table divergence"):
            reads.verify_lineage_journal_consistency(run_id, [*items[:-1], forged])
        # A token whose row union entry is still held was not released by it.
        with env["db"].engine.begin() as conn:
            conn.execute(
                update(token_work_items_table)
                .where(token_work_items_table.c.token_id == items[0].token_id)
                .where(token_work_items_table.c.row_union_name.is_not(None))
                .values(status=TokenWorkStatus.BLOCKED.value)
            )
        reads.verify_lineage_journal_consistency(run_id, items[1:])
        with pytest.raises(AuditIntegrityError, match=f"lineage journal/table divergence for token '{items[0].token_id}'"):
            reads.verify_lineage_journal_consistency(run_id, items)
    finally:
        env["db"].close()


def test_a_token_no_row_union_released_keeps_its_recorded_lineage(tmp_path: Path, new_database: NewDatabase) -> None:
    """A fork branch held by a coalesce was released by nothing: a path without its FORK frame is refused."""
    kinds = ("passthrough", "coalesce")
    names = step_names(kinds)
    env = build(tmp_path, pipeline_body(kinds), database_url=new_database())
    try:
        signal = CutAtRead(env, names, cut_when=lambda held: held[1][1] >= 1)
        with pytest.raises(GracefulShutdownError):
            run(env, signal)
        with env["db"].connection() as conn:
            run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
        reads = RecorderFactory(env["db"]).barrier_restore
        items = [item for item in _held_items(env) if item.barrier_key == names[1]]
        assert items and all([frame.kind for frame in item.lineage_path] == [FrameKind.FORK] for item in items)
        reads.verify_lineage_journal_consistency(run_id, items)
        popped = [dataclasses.replace(item, lineage_path=()) for item in items]
        with pytest.raises(AuditIntegrityError, match="lineage journal/table divergence"):
            reads.verify_lineage_journal_consistency(run_id, popped)
    finally:
        env["db"].close()


def test_a_released_hold_inside_the_branch_is_no_row_union_release(tmp_path: Path, new_database: NewDatabase) -> None:
    """Only the token's entry at the row union itself, once it left the barrier, witnesses the release.

    The graph build refuses an aggregation inside a row union's branches, so
    the earlier hold is written here: a journal entry of the branch token at
    another barrier that it has left, while the row union still holds it.
    """
    kinds = ("row_union", "passthrough")
    names = step_names(kinds)
    env = build(tmp_path, pipeline_body(kinds), database_url=new_database())
    try:
        signal = CutAtRead(env, names, cut_when=lambda held: held[0][1] >= 2)
        with pytest.raises(GracefulShutdownError):
            run(env, signal)
        with env["db"].connection() as conn:
            run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
        reads = RecorderFactory(env["db"]).barrier_restore
        items = [item for item in _held_items(env) if item.barrier_key == names[0]]
        assert len(items) >= 2 and all([frame.kind for frame in item.lineage_path] == [FrameKind.FORK] for item in items)
        reads.verify_lineage_journal_consistency(run_id, items)
        popped = [dataclasses.replace(item, lineage_path=()) for item in items]
        earlier_barrier = _node_id(env, "eof_buffer")
        with env["db"].engine.begin() as conn:
            entry = dict(
                conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == items[0].token_id)).mappings().one()
            )
            del entry["creation_seq"]  # The journal numbers a new item itself.
            assert entry["row_union_name"] == entry["barrier_key"] == names[0]
            assert entry["status"] == TokenWorkStatus.BLOCKED.value
            conn.execute(
                insert(token_work_items_table).values(
                    entry
                    | {
                        "work_item_id": hashlib.sha256(f"earlier_{entry['work_item_id']}".encode()).hexdigest(),
                        "node_id": earlier_barrier,
                        "barrier_key": earlier_barrier,
                        "status": TokenWorkStatus.TERMINAL.value,
                    }
                )
            )
        # The token has left a barrier, but not the row union: its path may not lose the fork frame.
        reads.verify_lineage_journal_consistency(run_id, items)
        with pytest.raises(AuditIntegrityError, match=f"lineage journal/table divergence for token '{items[0].token_id}'"):
            reads.verify_lineage_journal_consistency(run_id, [popped[0], *items[1:]])
    finally:
        env["db"].close()
