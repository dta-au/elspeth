"""A completed expansion opener can still contribute to a best-effort coalesce."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select

from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.landscape.schema import (
    group_losses_table,
    group_records_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_work_items_table,
)
from elspeth.engine.barrier_coordination import BarrierIntakeCoordinator, BarrierIntakePassOutcome
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline import test_loss_only_coalesce_closure as closure
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_stop_probe_sweep import _lose, _resume, _run, _writes

_PIPELINE = (
    nested._HEAD.rstrip("\n")
    + nested._INNER_FORK.removesuffix("\ntransforms:")
    + nested._INNER_SCOPE.replace("input: outer_a", "input: inner_a1")
    + nested._mark("mark_a2", "inner_a2", "in_a2", "a2")
    + nested._PROMPT_BRANCH
    + nested._INNER_COALESCE.replace("in_a1", "stitched").replace("require_all", "best_effort\n    timeout_seconds: 300")
    + nested._OUTER_COALESCE.replace("INNER", "merge_inner")
    + nested._SCOPE_CLOSER
    + nested._INNER_SCOPE_DECLARED
)


def _assert_open(env: dict[str, Any]) -> None:
    groups = group_records_table.c
    frames = token_lineage_frames_table.c
    outcomes = token_outcomes_table.c
    work = token_work_items_table.c
    losses = group_losses_table.c
    with env["db"].connection() as conn:
        inner = conn.execute(
            select(losses.group_id).where(losses.closer_name == "merge_inner", losses.member_key == "inner_a2")
        ).scalar_one()
        expansion, opener = conn.execute(select(groups.group_id, groups.opener_token_id).where(groups.kind == "expand")).one()
        assert conn.execute(select(frames.member_key).where(frames.token_id == opener, frames.group_id == inner)).scalar_one() == "inner_a1"
        assert (
            conn.execute(select(outcomes.path).where(outcomes.token_id == opener, outcomes.completed == 1)).scalar_one() == "expand_parent"
        )
        children = select(frames.token_id).where(frames.group_id == expansion)
        assert conn.execute(select(work.status).where(work.token_id.in_(children))).scalars().all() == ["ready", "ready"]
        assert conn.execute(select(groups.group_id).where(groups.closes_group_id == expansion)).first() is None
        assert conn.execute(select(losses.member_key).where(losses.closer_name == "merge_outer")).first() is None


@pytest.mark.parametrize("cuts", [0, 1, 2], ids=["uninterrupted", "after-loss", "after-restored-intake"])
def test_live_expansion_survives_partial_best_effort_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cuts: int) -> None:
    lose = _writes("a2")
    monkeypatch.setitem(nested._SHAPES, "closure", (_PIPELINE, lose))
    monkeypatch.setattr(ValueTransform, "process", _lose(lose, ValueTransform.process))
    if cuts:
        closure._cut_after_loss(tmp_path)
    env = closure._build(tmp_path, capacity=1, fresh=not cuts)
    try:
        if cuts:
            _assert_open(env)
        if cuts == 2:
            intake = BarrierIntakeCoordinator.run_intake_pass

            def cut(self: BarrierIntakeCoordinator, ctx: PluginContext) -> BarrierIntakePassOutcome:
                intake(self, ctx)
                raise nested._ProcessFault("after restored intake")

            with monkeypatch.context() as patch:
                patch.setattr(BarrierIntakeCoordinator, "run_intake_pass", cut)
                with pytest.raises(nested._ProcessFault, match="after restored intake"):
                    _resume(env)
            _assert_open(env)
            env["db"].close()
            env = closure._build(tmp_path, capacity=1)
        if cuts:
            assert _resume(env) is None
        else:
            _run(env, threading.Event())
        closure._assert_outcome(env, late_arrival=False, failed=False)
        [line] = (tmp_path / "out.jsonl").read_text().splitlines()
        assert json.loads(line)["outer_a"] == {"inner_a1": {"batch_size": 2, "count": 2, "mean": 15, "sum": 30}}
    finally:
        env["db"].close()


def test_expired_best_effort_still_rejects_the_late_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lose = _writes("a2")
    monkeypatch.setitem(nested._SHAPES, "closure", (_PIPELINE, lose))
    monkeypatch.setattr(ValueTransform, "process", _lose(lose, ValueTransform.process))
    closure._cut_after_loss(tmp_path)
    env = closure._build(tmp_path, capacity=1)
    try:
        _assert_open(env)
        reasons = closure._sweep(monkeypatch, flush=False)
        assert _resume(env) is None
        assert reasons == ["best_effort_timeout_no_arrivals"]
        closure._assert_outcome(env, late_arrival=True, failed=True)

        # Isolate the restore proof. With the enclosing delivery removed,
        # the completed failed arrival must prove the partial roster failed.
        losses = group_losses_table.c
        with env["db"].engine.begin() as conn:
            run_id, inner = conn.execute(select(losses.run_id, losses.group_id).where(losses.closer_name == "merge_inner")).one()
            conn.execute(delete(group_losses_table).where(losses.closer_name == "merge_outer"))
        assert [group.group_id for group in nested._failed_groups(env, run_id)] == [inner]
    finally:
        env["db"].close()
