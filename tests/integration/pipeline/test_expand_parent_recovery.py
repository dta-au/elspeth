"""A terminal inner roster can owe a loss to its immediate EXPAND parent."""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.checkpoint.recovery import (
    GroupSatisfiabilityMode,
    check_group_satisfiability_resumable,
    group_binding_view_from_bindings,
    group_binding_view_from_graph,
)
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import group_losses_table, group_records_table
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline import test_collector_descendant_owner as descendants
from tests.integration.pipeline import test_loss_only_coalesce_closure as closure
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_stop_probe_sweep import _lose, _resume, _run, _status, _undecided_tokens


def _interrupt(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *, inner: str, restart: bool, count: int = 2) -> str:
    adopt = TokenSchedulerRepository.adopt_group_losses

    def cut(scheduler: TokenSchedulerRepository, *, loss_ids: Sequence[str], coordination_token: CoordinationToken) -> int:
        marked = adopt(scheduler, loss_ids=loss_ids, coordination_token=coordination_token)
        losses = scheduler.list_group_losses(run_id=coordination_token.run_id, closer_names=frozenset({inner}))
        if len(losses) == count and all(loss.adopted_epoch is not None for loss in losses):
            raise nested._ProcessFault("after adoption")
        return marked

    with monkeypatch.context() as fault:
        fault.setattr(TokenSchedulerRepository, "adopt_group_losses", cut)
        with pytest.raises(nested._ProcessFault, match="after adoption"):
            if restart:
                _resume(env)
            else:
                _run(env, threading.Event())
    with env["db"].connection() as conn:
        losses = conn.execute(select(group_losses_table)).all()
    assert {loss.closer_name for loss in losses}.isdisjoint({"assemble", "stitch", "merge_outer"} - {inner})
    children = [loss for loss in losses if loss.closer_name == inner]
    assert len(children) == count and all(loss.adopted_epoch is not None for loss in children)
    run_id = children[0].run_id
    assert isinstance(run_id, str)
    return run_id


def _assert_pending(env: dict[str, Any], run_id: str, inner: str, parent: str) -> None:
    bindings = group_binding_view_from_graph(env["graph"])
    terminal = check_group_satisfiability_resumable(env["db"], run_id, bindings, mode=GroupSatisfiabilityMode.TERMINAL)
    assert not terminal.check.can_resume
    (member,) = [item for item in terminal.unsatisfiable_members if item.closer_name == parent]
    assert member.kind is FrameKind.EXPAND
    entry = check_group_satisfiability_resumable(env["db"], run_id, bindings, mode=GroupSatisfiabilityMode.ENTRY)
    assert entry.check.can_resume, entry.check.reason
    (pending,) = nested._failed_groups(env, run_id)
    assert pending.closer_name == inner and pending.enclosing_closer_name == parent
    assert (pending.enclosing.group_id, pending.enclosing.member_key) == (member.group_id, member.member_key)
    assert bindings.enclosing_expand_closers == {inner: parent}
    assert inner in bindings.escalation_candidate_closers()
    assert inner not in replace(bindings, enclosing_expand_closers={}).escalation_candidate_closers()
    direct = group_binding_view_from_bindings(env["graph"].get_group_bindings().bindings)
    assert inner in direct.escalation_candidate_closers()
    assert direct.matches_parent(inner, parent, FrameKind.EXPAND)
    assert not direct.matches_parent(inner, parent, FrameKind.FORK)
    assert not direct.matches_parent(inner, "unrelated", FrameKind.EXPAND)
    for omitted in ({}, {inner: "unrelated"}):
        wrong = replace(bindings, enclosing_expand_closers=omitted)
        refused = check_group_satisfiability_resumable(env["db"], run_id, wrong, mode=GroupSatisfiabilityMode.ENTRY)
        assert member in refused.unsatisfiable_members


@pytest.mark.parametrize("restart", [False, True])
def test_fork_owes_page_loss_after_final_adoption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool) -> None:
    closure._configure(monkeypatch, best_effort=True, lose_more=True, collector=True)
    if restart:
        closure._cut_after_loss(tmp_path)
    env = closure._build(tmp_path, capacity=1, fresh=not restart)
    try:
        run_id = _interrupt(env, monkeypatch, inner="merge_inner", restart=restart)
        _assert_pending(env, run_id, "merge_inner", "stitch")
    finally:
        env["db"].close()
    env = closure._build(tmp_path, capacity=1)
    try:
        assert _resume(env) is None
        closure._assert_enclosing_loss(env, "stitch")
        closure._assert_outcome(env, late_arrival=False, failed=True)
        assert nested._failed_groups(env, run_id) == ()
    finally:
        env["db"].close()


@pytest.mark.parametrize("restart", [False, True])
def test_collector_owes_document_loss_after_final_adoption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool) -> None:
    def lose(_transform: ValueTransform, row: PipelineRow) -> bool:
        document = row["document"]
        assert isinstance(document, int)
        return document == 7

    monkeypatch.setitem(nested._SHAPES, "closure", (descendants._PIPELINE.replace("require_all", "best_effort"), lose))
    monkeypatch.setattr(ValueTransform, "process", _lose(lose, ValueTransform.process))
    if restart:
        env = closure._build(tmp_path, capacity=1, fresh=True)
        try:
            _interrupt(env, monkeypatch, inner="stitch", restart=False, count=1)
        finally:
            env["db"].close()
    env = closure._build(tmp_path, capacity=1, fresh=not restart)
    try:
        run_id = _interrupt(env, monkeypatch, inner="stitch", restart=restart)
        _assert_pending(env, run_id, "stitch", "assemble")
    finally:
        env["db"].close()
    env = closure._build(tmp_path, capacity=1)
    try:
        assert _resume(env) is None
        assert _status(env) == "completed_with_failures"
        assert not _undecided_tokens(env)
        assert nested._failed_groups(env, run_id) == ()
        (written,) = (tmp_path / "out.jsonl").read_text().splitlines()
        assert json.loads(written)["sum"] == 30
        with env["db"].connection() as conn:
            losses = conn.execute(select(group_losses_table)).all()
            (child,) = {loss.group_id for loss in losses if loss.closer_name == "stitch"}
            (parent,) = [loss for loss in losses if loss.closer_name == "assemble"]
            records = group_records_table.c
            opener = conn.execute(select(records.opener_token_id).where(records.group_id == child)).scalar_one()
        assert parent.token_id == parent.member_key == opener
        assert parent.reason == "all_members_lost" and parent.adopted_epoch is not None
    finally:
        env["db"].close()
