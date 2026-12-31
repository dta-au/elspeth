"""Nested coalesces whose first evidence is a lost branch, before any arrival."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import group_losses_table, group_records_table, node_states_table, token_lineage_frames_table
from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
from elspeth.engine.orchestrator import Orchestrator, resume
from elspeth.engine.orchestrator.outcomes import flush_coalesce_pending
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.helpers.stop_reads import asked_by_a_write
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_stop_probe_sweep import _lose, _resume, _run, _status, _undecided_tokens, _writes


def _configure(monkeypatch: pytest.MonkeyPatch, *, best_effort: bool, lose_more: bool, collector: bool = False) -> None:
    settings = nested._THIRD_LEVEL
    if best_effort:
        inner = nested._INNER_COALESCE.removeprefix("\ncoalesce:").replace("in_a1", "merge_deep")
        assert settings.count(inner) == 1
        settings = settings.replace(inner, inner.replace("require_all", "best_effort\n    timeout_seconds: 300"))
    if collector:
        settings = (
            settings.replace("input: outer_a", "input: pages")
            .replace("transforms:", nested._INNER_SCOPE)
            .replace("merge: nested", "merge: union\n    union_collision_policy: last_wins", 2)
            .replace(nested._OUTER_COALESCE.replace("INNER", "merge_inner"), nested._OUTER_COALESCE.replace("INNER", "stitched"))
            + nested._SCOPE_CLOSER.replace("input: pages", "input: merge_inner")
            + nested._INNER_SCOPE_DECLARED
        )
        monkeypatch.setitem(nested._DOCS[0], "items", [1])
    lose = nested._every_branch_below_outer_a if lose_more else _writes("a2")
    monkeypatch.setitem(nested._SHAPES, "closure", (settings, lose))
    monkeypatch.setattr(ValueTransform, "process", _lose(lose, ValueTransform.process))


def _build(root: Path, *, capacity: int, fresh: bool = False) -> dict[str, Any]:
    purpose = SinkEffectExecutionPurpose.FRESH if fresh else SinkEffectExecutionPurpose.RESUME
    env = nested._build(root, "closure", purpose=purpose)
    env["orchestrator"] = Orchestrator(
        env["db"],
        checkpoint_manager=env["checkpoints"],
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        coalesce_completed_keys_limit=capacity,
    )
    return env


def _assert_outcome(env: dict[str, Any], *, late_arrival: bool, failed: bool) -> None:
    assert _status(env) == "completed_with_failures"
    assert _undecided_tokens(env) == []
    with env["db"].connection() as conn:
        losses = conn.execute(select(group_losses_table)).all()
        states = node_states_table.c
        errors = (
            conn.execute(select(states.error_json).where(states.node_id.startswith("coalesce_merge_inner_"), states.status == "failed"))
            .scalars()
            .all()
        )
    assert all(loss.adopted_epoch is not None for loss in losses)
    outer = [(loss.member_key, loss.reason) for loss in losses if loss.closer_name == "merge_outer"]
    assert outer == ([("outer_a", "group_failed")] if failed else [])
    if late_arrival:
        assert len(errors) == 1
        error = json.loads(errors[0])
        assert error["failure_reason"] == error["member_disposition"] == "scope_group_failed"
        assert error["branches_arrived"] == []
    else:
        assert errors == []


@pytest.mark.parametrize("capacity", [10000, 1])
def test_require_all_loss_before_arrival_survives_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capacity: int) -> None:
    _configure(monkeypatch, best_effort=False, lose_more=False)
    env = _build(tmp_path, capacity=capacity, fresh=True)
    try:
        _run(env, threading.Event())
        _assert_outcome(env, late_arrival=True, failed=True)
    finally:
        env["db"].close()


class _AfterLoss(threading.Event):
    def __init__(self, env: dict[str, Any]) -> None:
        super().__init__()
        self.env = env

    def is_set(self) -> bool:
        if asked_by_a_write():
            return super().is_set()
        with self.env["db"].connection() as conn:
            loss = group_losses_table.c
            if conn.execute(select(loss.token_id).where(loss.member_key == "inner_a2")).first():
                raise nested._ProcessFault("after member loss")
        return False


def _cut_after_loss(tmp_path: Path) -> None:
    env = _build(tmp_path, capacity=1, fresh=True)
    try:
        with pytest.raises(nested._ProcessFault, match="after member loss"):
            _run(env, _AfterLoss(env))
    finally:
        env["db"].close()


def _sweep(monkeypatch: pytest.MonkeyPatch, *, flush: bool, interrupt: bool = False) -> list[str]:
    # Expire the restored anchor deterministically. The early flush variant
    # injects an EOF sweep here to exercise the same failure with no arrivals.
    original = resume.handle_coalesce_timeouts
    reasons: list[str] = []
    resolve = CoalesceExecutor._fail_pending

    def observe(self: CoalesceExecutor, *args: Any, **kwargs: Any) -> CoalesceOutcome:
        outcome = resolve(self, *args, **kwargs)
        if outcome.coalesce_name == "merge_inner":
            assert not outcome.consumed_tokens
            assert outcome.failure_reason is not None
            reasons.append(outcome.failure_reason)
        return outcome

    def expire(**kwargs: Any) -> None:
        monkeypatch.setattr(resume, "handle_coalesce_timeouts", original)
        executor = kwargs["coalesce_executor"]
        [group] = [pending for (name, _), pending in executor._pending.items() if name == "merge_inner"]
        assert not group.branches and set(group.lost_branches) == {"inner_a2"}
        if flush:
            flush_coalesce_pending(**kwargs)
        else:
            group.first_arrival -= 301
            original(**kwargs)
        if interrupt:
            raise nested._ProcessFault("after sweep")

    monkeypatch.setattr(CoalesceExecutor, "_fail_pending", observe)
    monkeypatch.setattr(resume, "handle_coalesce_timeouts", expire)
    return reasons


@pytest.mark.parametrize("mode", ["open", "timeout", "flush"])
@pytest.mark.parametrize("lose_more", [False, True], ids=["arrival", "loss"])
def test_loss_only_sweep_settles_enclosing_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, lose_more: bool) -> None:
    _configure(monkeypatch, best_effort=True, lose_more=lose_more)
    _cut_after_loss(tmp_path)
    env = _build(tmp_path, capacity=1)
    try:
        if mode != "open":
            reasons = _sweep(monkeypatch, flush=mode == "flush")
        assert _resume(env) is None
        if mode != "open":
            assert reasons == ["all_branches_lost" if mode == "flush" else "best_effort_timeout_no_arrivals"]
        failed = lose_more or mode != "open"
        _assert_outcome(env, late_arrival=failed and not lose_more, failed=failed)
        if not failed:
            assert len((tmp_path / "out.jsonl").read_text().splitlines()) == 1
    finally:
        env["db"].close()


def _assert_enclosing_loss(env: dict[str, Any], parent: str) -> None:
    with env["db"].connection() as conn:
        losses = group_losses_table.c
        records = group_records_table.c
        frames = token_lineage_frames_table.c
        inner = conn.execute(select(losses.group_id).where(losses.member_key == "inner_a2")).scalar_one()
        opener = conn.execute(select(records.opener_token_id).where(records.group_id == inner)).scalar_one()
        frame = conn.execute(select(frames).where(frames.token_id == opener).order_by(frames.depth.desc()).limit(1)).one()
        loss = conn.execute(select(losses).where(losses.closer_name == parent)).one()
    assert (loss.token_id, loss.group_id, loss.member_key, loss.reason) == (opener, frame.group_id, frame.member_key, "group_failed")
    assert frame.kind == ("expand" if parent == "stitch" else "fork")


@pytest.mark.parametrize("parent", ["merge_outer", "stitch"])
@pytest.mark.parametrize(("staged", "lose_more"), [(False, False), (True, False), (True, True)])
def test_reentry_after_timeout_before_arrival(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged: bool, parent: str, lose_more: bool
) -> None:
    _configure(monkeypatch, best_effort=True, lose_more=lose_more, collector=parent == "stitch")
    _cut_after_loss(tmp_path)
    env = _build(tmp_path, capacity=1)
    stage = TokenSchedulerRepository.stage_escalation_loss

    def cut(self: TokenSchedulerRepository, **kwargs: Any) -> bool:
        inserted = stage(self, **kwargs)
        if kwargs["spec"].closer_name == parent:
            assert inserted
            raise nested._ProcessFault("after staging")
        return inserted

    try:
        with monkeypatch.context() as mp:
            reasons = _sweep(mp, flush=False, interrupt=not staged)
            if staged:
                mp.setattr(TokenSchedulerRepository, "stage_escalation_loss", cut)
            with pytest.raises(nested._ProcessFault, match="after staging" if staged else "after sweep"):
                _resume(env)
            assert reasons == ["best_effort_timeout_no_arrivals"]
            # The parent cannot settle while the deeper fork is still live. If
            # both leaves were lost, that failure has already been adopted by
            # merge_inner when we interrupt staging of the enclosing loss.
            with env["db"].connection() as conn:
                losses = group_losses_table.c
                escalations = conn.execute(
                    select(losses.closer_name, losses.member_key, losses.adopted_epoch).where(losses.reason == "group_failed")
                ).all()
            assert [epoch for closer, _, epoch in escalations if closer == parent] == ([None] if staged else [])
            other = [(closer, member, epoch is not None) for closer, member, epoch in escalations if closer != parent]
            assert other == ([("merge_inner", "inner_a1", True)] if lose_more else [])
            if staged:
                _assert_enclosing_loss(env, parent)
    finally:
        env["db"].close()

    # No durable consequence means the restored loss-only clock starts again.
    def check_no_repeat(self: TokenSchedulerRepository, **kwargs: Any) -> bool:
        assert kwargs["spec"].closer_name != parent
        return stage(self, **kwargs)

    monkeypatch.setattr(TokenSchedulerRepository, "stage_escalation_loss", check_no_repeat)
    env = _build(tmp_path, capacity=1)
    try:
        assert _resume(env) is None
        _assert_outcome(env, late_arrival=staged and not lose_more, failed=staged)
        if staged:
            _assert_enclosing_loss(env, parent)
    finally:
        env["db"].close()
