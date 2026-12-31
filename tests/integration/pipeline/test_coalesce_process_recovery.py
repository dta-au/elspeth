"""Committed coalesce-effect recovery at the scheduler completion seam."""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select, update

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.schema import coalesce_effects_table, node_states_table, token_work_items_table
from elspeth.engine.clock import MockClock
from elspeth.engine.processor import BarrierJournalRestoreContext, RowProcessor
from tests.fixtures.factories import make_context
from tests.integration.pipeline.test_barrier_intake_dispositions import (
    _T0,
    COALESCE_NODE,
    RUN_ID,
    _arrive_via_intake,
    _branch_token,
    _coalesce_processor,
    _real_coalesce_executor,
    _record_foreign_loss,
    _usurp_seat,
    _work_item_row,
)
from tests.unit.engine.test_processor import _make_factory


@pytest.mark.parametrize("variant", ["merge-cleanup", "late-merge", "late-failure", "group-failure"])
def test_recorded_coalesce_error_requires_complete_writer_evidence(monkeypatch: pytest.MonkeyPatch, variant: str) -> None:
    clock = MockClock(start=_T0)
    db, factory = _make_factory()
    executor = _real_coalesce_executor(factory, clock, policy="first" if variant == "late-merge" else "require_all")
    processor = _coalesce_processor(factory, executor, clock)

    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("interrupt disposition")

    if variant in ("late-failure", "group-failure"):
        _record_foreign_loss(db, clock, factory, branch="b", token_id="lost-b", reason="quarantined")
    if variant == "group-failure":
        monkeypatch.setattr(processor._barrier_intake, "_dispose_coalesce_verdict", interrupt)
        token = _branch_token("a")
    else:
        _arrive_via_intake(factory, processor, _branch_token("a"))
        if variant == "merge-cleanup":
            monkeypatch.setattr("elspeth.engine.coalesce_executor._merge_data", interrupt)
        else:
            monkeypatch.setattr(processor._barrier_intake, "_record_group_member_terminals", interrupt)
        token = _branch_token("b")
    with pytest.raises(RuntimeError, match="interrupt disposition"):
        _arrive_via_intake(factory, processor, token, ingest_sequence=1)
    items = processor._scheduler.list_blocked_barrier_items(run_id=RUN_ID)
    assert token.token_id in {item.token_id for item in items}
    recorded = factory.barrier_restore.get_recorded_coalesce_failure(RUN_ID, COALESCE_NODE, items)
    assert (recorded is not None) == (variant == "group-failure")
    states = node_states_table.c
    hold = (states.node_id == COALESCE_NODE) & (states.token_id == token.token_id)
    with db.connection() as conn:
        original = json.loads(conn.execute(select(states.error_json).where(hold)).scalar_one())
    required = (
        {"exception", "type", "phase"}
        if variant == "merge-cleanup"
        else {"failure_reason", "expected_branches", "branches_arrived", "merge_policy", "member_disposition"}
    )
    assert required <= original.keys()
    corruptions = [{key: value for key, value in original.items() if key != field} for field in sorted(required)]
    if variant == "merge-cleanup":
        corruptions.append({**original, "exception": []})
    else:
        corruptions.extend(
            [
                {**original, "merge_policy": "unknown"},
                {**original, "expected_branches": ["a", "a"]},
                {**original, "branches_arrived": ["unknown"]},
                {**original, "timeout_ms": True},
            ]
        )
    discriminator = "type" if variant == "merge-cleanup" else "failure_reason"
    duplicate = '{"' + discriminator + '":"conflicting",' + json.dumps(original)[1:]
    for damaged in [*(json.dumps(value) for value in corruptions), duplicate]:
        with db.write_connection() as conn:
            conn.execute(update(node_states_table).where(hold).values(error_json=damaged))
        with pytest.raises(AuditIntegrityError, match="Malformed failed coalesce hold"):
            factory.barrier_restore.get_recorded_coalesce_failure(RUN_ID, COALESCE_NODE, items)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("malformed", "Malformed failed coalesce hold"),
        ("conflicting-cause", "disagree on their roster or cause"),
        ("missing-member", "do not cover their recorded branch roster"),
        ("conflicting-terminal", "conflicts with the terminal"),
    ],
)
def test_recorded_coalesce_failure_requires_the_original_failed_roster(monkeypatch: pytest.MonkeyPatch, damage: str, message: str) -> None:
    clock = MockClock(start=_T0)
    db, factory = _make_factory()
    branches = ("a", "b", "c")
    processor = _coalesce_processor(factory, _real_coalesce_executor(factory, clock, policy="require_all", branches=branches), clock)
    for index, name in enumerate(("a", "b")):
        assert _arrive_via_intake(factory, processor, _branch_token(name), ingest_sequence=index) == []
    _record_foreign_loss(db, clock, factory, branch="c", token_id="tok-branch-c", reason="quarantined")

    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("recorded verdict")

    with monkeypatch.context() as patch:
        patch.setattr(processor._barrier_intake, "_dispose_coalesce_verdict", interrupt)
        with pytest.raises(RuntimeError, match="recorded verdict"):
            processor.run_barrier_intake(make_context(coordination_token=processor._require_coordination_token()))
    with db.write_connection() as conn:
        if damage == "missing-member":
            conn.execute(
                update(token_work_items_table).where(token_work_items_table.c.token_id == "tok-branch-b").values(status="terminal")
            )
        elif damage != "conflicting-terminal":
            states = node_states_table.c
            hold = (states.node_id == COALESCE_NODE) & (states.token_id == "tok-branch-b")
            original = json.loads(conn.execute(select(states.error_json).where(hold)).scalar_one())
            original["failure_reason"] = "incomplete_branches"
            conn.execute(update(node_states_table).where(hold).values(error_json="{" if damage == "malformed" else json.dumps(original)))
    if damage == "conflicting-terminal":
        factory.data_flow.record_token_outcome_leader(
            coordination_token=processor._require_coordination_token(),
            ref=TokenRef(token_id="tok-branch-b", run_id=RUN_ID),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash="a" * 16,
        )
    _usurp_seat(db)
    with pytest.raises(AuditIntegrityError, match=message):
        resumed = _coalesce_processor(
            factory,
            _real_coalesce_executor(factory, clock, policy="require_all", branches=branches),
            clock,
            barrier_restore=BarrierJournalRestoreContext(resume_checkpoint_id="failed-hold", barrier_scalars=None, batch_id_remap={}),
            stamp_blocked_rows_adopted=False,
        )
        resumed.run_barrier_intake(make_context(coordination_token=resumed._require_coordination_token()))
    assert _work_item_row(db, "tok-branch-a")["status"] == TokenWorkStatus.BLOCKED.value
    assert factory.data_flow.get_token_outcome("tok-branch-a") is None


@pytest.mark.parametrize("policy", ["require_all", "first", "best_effort"])
def test_restore_settles_a_due_merge_before_new_intake(monkeypatch: pytest.MonkeyPatch, policy: str) -> None:
    clock = MockClock(start=_T0)
    db, factory = _make_factory()
    executor = _real_coalesce_executor(factory, clock, policy=policy)
    processor = _coalesce_processor(factory, executor, clock)
    if policy == "first":
        _record_foreign_loss(db, clock, factory, branch="a", token_id="tok-branch-a", reason="quarantined")
    else:
        assert _arrive_via_intake(factory, processor, _branch_token("a")) == []

    def interrupt_merge(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("interrupted before merge receipt")

    monkeypatch.setattr(executor, "_execute_merge", interrupt_merge)
    with pytest.raises(RuntimeError, match="interrupted before merge receipt"):
        _arrive_via_intake(factory, processor, _branch_token("b"), ingest_sequence=1)
    assert _work_item_row(db, "tok-branch-b")["status"] == TokenWorkStatus.BLOCKED.value
    with db.connection() as conn:
        assert conn.execute(select(coalesce_effects_table.c.effect_id)).all() == []
    _usurp_seat(db)
    resumed = _coalesce_processor(
        factory,
        _real_coalesce_executor(factory, clock, policy=policy),
        clock,
        barrier_restore=BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-takeover", barrier_scalars=None, batch_id_remap={}),
        stamp_blocked_rows_adopted=False,
    )
    ctx = make_context(
        landscape=factory.plugin_audit_writer(),
        coordination_token=resumed._require_coordination_token(),
        member_token=resumed._require_member_token(),
    )
    with monkeypatch.context() as patch:

        def interrupt_publication(**kwargs: Any) -> None:
            raise RuntimeError("interrupted after restored merge receipt")

        patch.setattr(resumed._barrier_intake, "_complete_coalesce_fire", interrupt_publication)
        with pytest.raises(RuntimeError, match="interrupted after restored merge receipt"):
            resumed.run_barrier_intake(ctx)
    with db.connection() as conn:
        committed_token_id = conn.execute(select(coalesce_effects_table.c.result_token_id)).scalar_one()
    (result,) = resumed.run_barrier_intake(ctx)
    assert result.token.token_id == committed_token_id
    assert result.scheduler_pending_sink
    assert _work_item_row(db, result.token.token_id)["pending_sink_name"] == "out"
    assert resumed.run_barrier_intake(ctx) == []
    with db.connection() as conn:
        assert conn.execute(select(coalesce_effects_table.c.result_token_id)).scalars().all() == [result.token.token_id]


@pytest.mark.timeout(120)
def test_completed_coalesce_effect_before_barrier_completion_resumes_without_remerge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh leader publishes the durable merged token exactly once."""
    clock = MockClock(start=_T0)
    db, factory = _make_factory()
    executor_a = _real_coalesce_executor(factory, clock, policy="require_all")

    def crash_before_barrier_completion(self: RowProcessor, **kwargs: Any) -> None:
        del self, kwargs
        raise RuntimeError("injected crash before coalesce barrier completion")

    real_complete = RowProcessor._complete_coalesce_fire
    monkeypatch.setattr(RowProcessor, "_complete_coalesce_fire", crash_before_barrier_completion)
    processor_a = _coalesce_processor(factory, executor_a, clock)

    assert _arrive_via_intake(factory, processor_a, _branch_token("a")) == []
    with pytest.raises(RuntimeError, match="injected crash before coalesce barrier completion"):
        _arrive_via_intake(factory, processor_a, _branch_token("b"), ingest_sequence=1)
    monkeypatch.setattr(RowProcessor, "_complete_coalesce_fire", real_complete)

    with db.connection() as conn:
        effect = conn.execute(select(coalesce_effects_table)).mappings().one()
        result_work = conn.execute(
            select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.token_id == effect["result_token_id"])
        ).all()
    assert effect["status"] == "completed"
    assert result_work == []
    assert _work_item_row(db, "tok-branch-a")["status"] == TokenWorkStatus.BLOCKED.value
    assert _work_item_row(db, "tok-branch-b")["status"] == TokenWorkStatus.BLOCKED.value

    _usurp_seat(db)
    executor_b = _real_coalesce_executor(factory, clock, policy="require_all")
    processor_b = _coalesce_processor(
        factory,
        executor_b,
        clock,
        barrier_restore=BarrierJournalRestoreContext(
            resume_checkpoint_id="ckpt-takeover",
            barrier_scalars=None,
            batch_id_remap={},
        ),
        stamp_blocked_rows_adopted=False,
    )

    assert executor_b._pending == {}, "the completed merge must not be rebuilt or executed again"
    assert _work_item_row(db, "tok-branch-a")["status"] == TokenWorkStatus.TERMINAL.value
    assert _work_item_row(db, "tok-branch-b")["status"] == TokenWorkStatus.TERMINAL.value
    merged_work = _work_item_row(db, str(effect["result_token_id"]))
    assert merged_work["status"] == TokenWorkStatus.PENDING_SINK.value
    assert merged_work["pending_sink_name"] == "out"
    with db.connection() as conn:
        assert conn.execute(select(coalesce_effects_table.c.effect_id)).all() == [(effect["effect_id"],)]
    assert processor_b.has_blocked_barrier_work() is False


@pytest.mark.timeout(120)
def test_completed_coalesce_effect_with_partial_blocked_members_refuses_without_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proper subset is corruption, not a set of discardable late arrivals."""
    clock = MockClock(start=_T0)
    db, factory = _make_factory()
    executor_a = _real_coalesce_executor(factory, clock, policy="require_all")

    def crash_before_barrier_completion(self: RowProcessor, **kwargs: Any) -> None:
        del self, kwargs
        raise RuntimeError("injected crash before coalesce barrier completion")

    real_complete = RowProcessor._complete_coalesce_fire
    monkeypatch.setattr(RowProcessor, "_complete_coalesce_fire", crash_before_barrier_completion)
    processor_a = _coalesce_processor(factory, executor_a, clock)
    assert _arrive_via_intake(factory, processor_a, _branch_token("a")) == []
    with pytest.raises(RuntimeError, match="injected crash"):
        _arrive_via_intake(factory, processor_a, _branch_token("b"), ingest_sequence=1)
    monkeypatch.setattr(RowProcessor, "_complete_coalesce_fire", real_complete)

    with db.write_connection() as conn:
        effect = conn.execute(select(coalesce_effects_table)).mappings().one()
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.token_id == "tok-branch-b")
            .values(status=TokenWorkStatus.TERMINAL.value)
        )

    _usurp_seat(db)
    with pytest.raises(AuditIntegrityError, match="partial BLOCKED member set"):
        _coalesce_processor(
            factory,
            _real_coalesce_executor(factory, clock, policy="require_all"),
            clock,
            barrier_restore=BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-partial",
                barrier_scalars=None,
                batch_id_remap={},
            ),
            stamp_blocked_rows_adopted=False,
        )

    assert _work_item_row(db, "tok-branch-a")["status"] == TokenWorkStatus.BLOCKED.value
    with db.connection() as conn:
        result_work = conn.execute(
            select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.token_id == effect["result_token_id"])
        ).all()
    assert result_work == []
