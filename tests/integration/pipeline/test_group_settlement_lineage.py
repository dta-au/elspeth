"""Group settlement verifies the lineage of every member whose group it reads."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from itertools import count
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import CoalesceName, RowResult, Token
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint.recovery import group_binding_view_from_graph
from elspeth.core.landscape.data_flow import tokens as data_flow_tokens
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.group_settlement import GroupSettlementReads
from elspeth.engine import processor as engine_processor
from elspeth.engine.processor import RowProcessor
from elspeth.engine.work_items import WorkItem
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline import test_follower_escalation_window_resume as window

pytestmark = pytest.mark.parametrize("later_forks_first", [False, True], ids=["mint-order", "later-forks-first"])


@pytest.fixture(autouse=True)
def _ordered_token_ids(monkeypatch: pytest.MonkeyPatch, later_forks_first: bool) -> None:
    """Keep the ID order stable and make later-minted witnesses possible."""
    sequence = count(1)
    block = 0xFFFF if later_forks_first else 0

    def generate() -> str:
        # Fork outcome IDs use the first 12 hex digits of this same generator.
        return f"{block:04x}{next(sequence):08x}{'0' * 20}"

    if later_forks_first:
        fork_token = data_flow_tokens.RowTokenRepository.fork_token

        def fork_in_next_block(*args: Any, **kwargs: Any) -> tuple[list[Token], str]:
            nonlocal block
            block -= 1
            return fork_token(*args, **kwargs)

        monkeypatch.setattr(data_flow_tokens.RowTokenRepository, "fork_token", fork_in_next_block)

    monkeypatch.setattr(engine_processor, "generate_id", generate)
    monkeypatch.setattr(data_flow_tokens, "generate_id", generate)


def _seed_member_depth(db_file: Path, run_id: str, target: str, *, later_forks_first: bool) -> str | None:
    with closing(sqlite3.connect(db_file)) as conn, conn:
        [(group_id,)] = conn.execute(
            "SELECT DISTINCT group_id FROM token_lineage_frames WHERE run_id=? AND kind='fork' AND member_key IN (?,?)",
            (run_id, *sorted(window._DEEP_ROSTERS["merge_deep_x"])),
        ).fetchall()
        members = conn.execute(
            "SELECT member_key, token_id FROM token_lineage_frames WHERE run_id=? AND group_id=? ORDER BY member_key, token_id",
            (run_id, group_id),
        ).fetchall()
        witness_key, witness = members[0]
        if target == "clean":
            return None
        # The eight hex digits after the block encode mint position in either order.
        minima = conn.execute(
            """
            SELECT group_id, token_id, first_mint FROM (
                SELECT group_id, token_id,
                       MIN(SUBSTR(token_id, 5, 8)) OVER (PARTITION BY group_id) AS first_mint,
                       ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY member_key, token_id) AS witness_rank
                FROM token_lineage_frames WHERE run_id=?
            ) WHERE witness_rank=1 ORDER BY group_id
            """,
            (run_id,),
        ).fetchall()
        token_id = witness
        if target == "other-member":
            witness_groups = {
                token: [group for group, first_token, _ in minima if first_token == token]
                for member, token in members
                if member != witness_key
            }
            token_id = next((token for token, groups in witness_groups.items() if not groups), None)
            assert token_id is not None, (
                f"Group {group_id!r} has no other member off every witness path (token to groups: {witness_groups!r})"
            )
        params = (run_id, token_id)
        if later_forks_first:
            carried_groups = dict(
                conn.execute("SELECT group_id, member_key FROM token_lineage_frames WHERE run_id=? AND token_id=?", params)
            )
            mint_positions = {
                (group, carried_groups[group]): (int(first_mint, 16), int(first_token[4:12], 16))
                for group, first_token, first_mint in minima
                if group in carried_groups
            }
            assert any(witness_mint > first_mint for first_mint, witness_mint in mint_positions.values()), (
                f"Seed {token_id!r} in merge_deep_x group {group_id!r} carries no later-minted witness "
                f"(group and member key to first and witness mint positions: {mint_positions!r})"
            )
        depths_query = "SELECT depth FROM token_lineage_frames WHERE run_id=? AND token_id=? ORDER BY depth"
        assert conn.execute(depths_query, params).fetchall() == [(0,), (1,), (2,)]
        changed = conn.execute("UPDATE token_lineage_frames SET depth=3 WHERE run_id=? AND token_id=? AND depth=2", params)
        assert changed.rowcount == 1
        assert conn.execute(depths_query, params).fetchall() == [(0,), (1,), (3,)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        return str(token_id)


def _fresh_record(root: Path) -> tuple[object, ...]:
    control = window._build(root, SinkEffectExecutionPurpose.FRESH)
    try:
        control.run()
        return window._record(control)
    finally:
        control.db.close()


def _resume_from_window(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, losses: frozenset[str], target: str, later_forks_first: bool
) -> None:
    all_lost = losses == window._ALL_LOST
    run = window._build(root, SinkEffectExecutionPurpose.FRESH)
    try:
        window._interrupt_in_follower_window(run, monkeypatch, losses)
        run_id = window._assert_cut(run, all_lost=all_lost)
        before = window._ledger(run) if target == "clean" and not all_lost else None
    finally:
        run.db.close()
    token_id = _seed_member_depth(root / "audit.db", run_id, target, later_forks_first=later_forks_first)
    resumed = window._build(root, SinkEffectExecutionPurpose.RESUME)
    try:
        if token_id is None:
            admitted, cause = window._resume(resumed, run_id)
            assert admitted, cause
            if all_lost:
                assert window._record(resumed) == _fresh_record(root.parent / "control")
            else:
                assert before is not None
                control = window._build(root.parent / "control", SinkEffectExecutionPurpose.FRESH)
                try:
                    control.run()
                    window._assert_preserved(
                        before,
                        window._ledger(resumed),
                        window._ledger(control),
                        outer_node_id=str(control.graph.get_coalesce_id_map()[CoalesceName("merge_outer")]),
                    )
                finally:
                    control.db.close()
        else:
            with pytest.raises(AuditIntegrityError, match="non-dense depths") as failure:
                window._resume(resumed, run_id)
            assert repr(token_id) in str(failure.value)
    finally:
        resumed.db.close()


@pytest.mark.parametrize("target", ["clean", "witness", "other-member"])
@pytest.mark.parametrize("all_lost", [True, False], ids=["all", "partial"])
def test_resume_settlement_verifies_member_lineage(
    target: str, all_lost: bool, later_forks_first: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    losses = window._ALL_LOST if all_lost else window._PARTIAL_LOST
    monkeypatch.setattr(ValueTransform, "process", window._lose(losses, ValueTransform.process))
    _resume_from_window(tmp_path / "run", monkeypatch, losses=losses, target=target, later_forks_first=later_forks_first)


@pytest.mark.parametrize("target", ["clean", "witness", "other-member"])
def test_delivered_parent_loss_checks_candidate_lineage(
    target: str, later_forks_first: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    losses = window._PARTIAL_LOST
    monkeypatch.setattr(ValueTransform, "process", window._lose(losses, ValueTransform.process))
    run = window._build(tmp_path / "run", SinkEffectExecutionPurpose.FRESH)
    try:
        assert window._interrupt_in_follower_window(run, monkeypatch, losses)
        # The cut proves both deep groups failed and their losses reached merge_inner.
        run_id = window._assert_cut(run, all_lost=False)
        bindings = group_binding_view_from_graph(run.graph)
        assert bindings.enclosing_fork_closers is not None
        assert bindings.enclosing_fork_closers["merge_deep_x"] == "merge_inner"
        with run.db.connection() as conn:
            group_id = conn.execute(
                select(window._frames.c.group_id)
                .where(window._frames.c.run_id == run_id, window._frames.c.member_key.in_(window._DEEP_ROSTERS["merge_deep_x"]))
                .distinct()
            ).scalar_one()
    finally:
        run.db.close()

    token_id = _seed_member_depth(run.root / "audit.db", run_id, target, later_forks_first=later_forks_first)
    resumed = window._build(run.root, SinkEffectExecutionPurpose.RESUME)
    try:
        factory = RecorderFactory(resumed.db)
        reads = GroupSettlementReads(
            execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler, memoize_lineage_for_pass=True
        )
        if token_id is None:
            candidates = reads.failed_groups(run_id=run_id, bindings=bindings, restore=factory.barrier_restore)
            assert [candidate.closer_name for candidate in candidates] == ["merge_inner"]
        else:
            with pytest.raises(AuditIntegrityError, match="non-dense depths") as failure:
                reads.failed_groups(run_id=run_id, bindings=bindings, restore=factory.barrier_restore)
            assert repr(group_id) in str(failure.value)
            assert repr(token_id) in str(failure.value)
    finally:
        resumed.db.close()


@pytest.mark.parametrize("target", ["clean", "witness", "other-member"])
@pytest.mark.parametrize("all_lost", [True, False], ids=["all", "partial"])
def test_end_of_run_settlement_verifies_member_lineage(
    target: str, all_lost: bool, later_forks_first: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    losses = window._ALL_LOST if all_lost else window._PARTIAL_LOST
    monkeypatch.setattr(ValueTransform, "process", window._lose(losses, ValueTransform.process))
    expected = _fresh_record(tmp_path / "control") if target == "clean" else None
    run = window._build(tmp_path / "run", SinkEffectExecutionPurpose.FRESH)
    intake = RowProcessor._run_barrier_intake_pass
    seeded = False
    token_id: str | None = None

    def settle(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        nonlocal seeded, token_id
        if not seeded:
            with run.db.connection() as conn:
                ready = window._ready_leaves(conn, ctx.run_id)
            if ready.keys() == window._LEAVES:
                token_id = _seed_member_depth(run.root / "audit.db", ctx.run_id, target, later_forks_first=later_forks_first)
                seeded = True
        return intake(processor, ctx)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(RowProcessor, "_run_barrier_intake_pass", settle)
            if target == "clean":
                run.run()
                assert window._record(run) == expected
            else:
                with pytest.raises(AuditIntegrityError, match="non-dense depths") as failure:
                    run.run()
                assert token_id is not None and repr(token_id) in str(failure.value)
        assert seeded
    finally:
        run.db.close()
