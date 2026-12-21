"""A fork opened by a collector release must settle against that same release."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Select, and_, select, update

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.group_settlement import GroupSettlementReads
from elspeth.core.landscape.schema import group_losses_table, group_records_table, token_lineage_frames_table
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_nested_loss_stop_and_crash import (
    _INNER_COALESCE,
    _INNER_FORK,
    _OUTER_COALESCE,
    _SHAPES,
    _both_inner_branches,
    _build,
    _failed_groups,
    _mark,
    _nested_scope,
    _ProcessFault,
)
from tests.integration.pipeline.test_stop_probe_sweep import Loses, _lose, _resume, _run, _status, _undecided_tokens, _writes


def _install_release_fork(monkeypatch: pytest.MonkeyPatch, *, late_sibling: bool, loses: Loses) -> str:
    # outer_a -> explode -> stitch -> inner_fork -> merge_inner -> merge_outer
    shape = "fork-on-collector-release"
    fork = _INNER_FORK.replace("input: outer_a", "input: stitched")
    marks = _mark("mark_a1", "inner_a1", "in_a1", "a1") + _mark("mark_a2", "inner_a2", "in_a2", "a2")
    settings = _nested_scope(late_sibling=late_sibling, more_transforms=marks).replace("\ntransforms:", fork)
    settings += _INNER_COALESCE + _OUTER_COALESCE.replace("INNER", "merge_inner")
    monkeypatch.setitem(_SHAPES, shape, (settings, loses))
    monkeypatch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))
    return shape


def _release_tokens() -> Select[Any]:
    """Only minting tokens have their own ID as the release frame's member key."""
    frames, groups = token_lineage_frames_table.c, group_records_table.c
    return (
        select(frames.token_id)
        .join(group_records_table, and_(frames.run_id == groups.run_id, frames.group_id == groups.group_id))
        .where(groups.closes_group_id.is_not(None), frames.member_key == frames.token_id)
    )


def _release_opener(db: LandscapeDB) -> str:
    """Identify the fork independently from the enclosing loss and the resolver."""
    groups = group_records_table.c
    with db.connection() as conn:
        return str(
            conn.execute(
                select(groups.opener_token_id).where(groups.kind == FrameKind.FORK.value, groups.opener_token_id.in_(_release_tokens()))
            ).scalar_one()
        )


def _assert_settled(env: dict[str, Any], lost: set[str]) -> None:
    opener = _release_opener(env["db"])
    assert _undecided_tokens(env) == []
    with env["db"].connection() as conn:
        losses = conn.execute(select(group_losses_table)).all()
        if lost:
            (failed_group,) = {loss.group_id for loss in losses if loss.closer_name == "merge_inner"}
            groups = group_records_table.c
            assert conn.execute(select(groups.opener_token_id).where(groups.group_id == failed_group)).scalar_one() == opener
    if not lost:
        assert _status(env) == "completed"
        assert losses == []
        return
    assert _status(env) == "completed_with_failures"
    assert len(losses) == len(lost) + 1
    assert all(loss.adopted_epoch is not None for loss in losses)
    assert {loss.member_key for loss in losses if loss.closer_name == "merge_inner" and loss.reason == "quarantined"} == lost
    (outer,) = (loss for loss in losses if loss.closer_name == "merge_outer")
    assert (outer.member_key, outer.reason, outer.token_id) == ("outer_a", "group_failed", opener)


@pytest.mark.parametrize("late_sibling", [False, True], ids=["prompt", "late"])
@pytest.mark.parametrize(
    ("loses", "lost"),
    [
        pytest.param(_writes("never"), set(), id="clean"),
        pytest.param(_writes("a2"), {"inner_a2"}, id="lose-second"),
        pytest.param(_both_inner_branches, {"inner_a1", "inner_a2"}, id="lose-both"),
    ],
)
def test_release_opens_inner_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_sibling: bool, loses: Loses, lost: set[str]
) -> None:
    shape = _install_release_fork(monkeypatch, late_sibling=late_sibling, loses=loses)
    env = _build(tmp_path, shape)
    try:
        _run(env, threading.Event())
        _assert_settled(env, lost)
        if not lost:
            assert len((tmp_path / "out.jsonl").read_text().splitlines()) == 1
    finally:
        env["db"].close()


def _cut_after_escalation(tmp_path: Path, shape: str, database_url: str | None) -> str:
    env = _build(tmp_path, shape, database_url=database_url)
    db = env["db"]

    class FaultAfterEscalation(threading.Event):
        def is_set(self) -> bool:
            # Cut on the first stop read that can see the durable enclosing loss.
            with db.connection() as conn:
                if conn.execute(select(group_losses_table.c.token_id).where(group_losses_table.c.reason == "group_failed")).first():
                    raise _ProcessFault("durable escalation")
            return False

    try:
        with pytest.raises(_ProcessFault, match="durable escalation"):
            _run(env, FaultAfterEscalation())
        with db.connection() as conn:
            return str(
                conn.execute(select(group_losses_table.c.token_id).where(group_losses_table.c.reason == "group_failed")).scalar_one()
            )
    finally:
        db.close()


def _resume_after_escalation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, late_sibling: bool, database_url: str | None) -> None:
    shape = _install_release_fork(monkeypatch, late_sibling=late_sibling, loses=_writes("a2"))
    recorded = _cut_after_escalation(tmp_path, shape, database_url)
    env = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
    try:
        assert _resume(env) is None
        _assert_settled(env, {"inner_a2"})
        assert recorded == _release_opener(env["db"])
    finally:
        env["db"].close()


@pytest.mark.parametrize("late_sibling", [False, True], ids=["prompt", "late"])
def test_resume_preserves_release_opener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_sibling: bool) -> None:
    _resume_after_escalation(tmp_path, monkeypatch, late_sibling=late_sibling, database_url=None)


@pytest.mark.testcontainer
def test_postgres_resume_preserves_release_opener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        _resume_after_escalation(tmp_path, monkeypatch, late_sibling=False, database_url=url)


@pytest.mark.parametrize("reader", ["failed-groups", "resume"])
def test_refuse_loss_naming_consumed_expand_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str) -> None:
    shape = _install_release_fork(monkeypatch, late_sibling=False, loses=_writes("a2"))
    _cut_after_escalation(tmp_path, shape, None)
    env = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    groups = group_records_table.c
    try:
        with env["db"].engine.begin() as conn:
            parent = conn.execute(
                select(groups.opener_token_id).where(groups.kind == FrameKind.EXPAND.value, groups.closes_group_id.is_(None))
            ).scalar_one()
            # Both tokens carry outer_a. The old expand parent passes a frame-only check.
            delivery = group_losses_table.c.reason == "group_failed"
            conn.execute(update(group_losses_table).where(delivery).values(token_id=parent))
            run_id, recorded = conn.execute(select(group_losses_table.c.run_id, group_losses_table.c.token_id).where(delivery)).one()
            assert recorded == parent
        opener = _release_opener(env["db"])
        assert parent != opener
        with pytest.raises(AuditIntegrityError) as refused:
            if reader == "failed-groups":
                _failed_groups(env, run_id)
            else:
                _resume(env)
        assert parent in str(refused.value)
        assert opener in str(refused.value)
    finally:
        env["db"].close()


def test_outer_roster_waits_for_in_flight_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _install_release_fork(monkeypatch, late_sibling=False, loses=_writes("b"))
    env = _build(tmp_path, shape)
    db = env["db"]
    factory = RecorderFactory(db)
    settlement = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
    observed: list[bool] = []

    class ObserveRelease(threading.Event):
        def is_set(self) -> bool:
            if observed:
                return False
            losses = group_losses_table.c
            with db.connection() as conn:
                sibling = conn.execute(select(losses.run_id, losses.group_id).where(losses.member_key == "outer_b")).first()
                if sibling is None:
                    return False
                release = conn.execute(_release_tokens()).scalar_one_or_none()
            if release is not None and factory.data_flow.get_token_outcome(release) is None:
                observed.append(
                    settlement.roster_settled(
                        run_id=sibling.run_id,
                        closer_name="merge_outer",
                        group_id=sibling.group_id,
                        kind=FrameKind.FORK,
                        fork_roster=("outer_a", "outer_b"),
                    )
                )
            return False

    try:
        _run(env, ObserveRelease())
        assert observed == [False]
    finally:
        db.close()
