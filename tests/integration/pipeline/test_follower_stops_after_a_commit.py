"""A follower that stops after a commit of its claim leaves the run its uninterrupted result.

The leader hands its ready work to one follower. The follower stops after a
commit of a claim, on an error or by the death of its process. The leader then
goes on, or it stops too. The run, or its resume, must end with the record and
the totals of a run that nothing stopped.
"""

from __future__ import annotations

import multiprocessing
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import RowResult
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.run_result import RunResult
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.landscape.schema import run_workers_table, token_outcomes_table, token_work_items_table
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.processor import RowProcessor
from elspeth.engine.work_items import WorkItem
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.landscape import expire_lease, expire_worker
from tests.integration.pipeline.test_follower_escalation_window_resume import (
    _ALL_LOST,
    _FOUR_LEAVES,
    _LEAVES,
    _build,
    _Cut,
    _lose,
    _mark,
    _ready_work_ids,
    _record,
    _Run,
)
from tests.integration.pipeline.test_resume_after_an_error_in_a_claim import _DIED, _die, _Point, _StopAfterCommit

_LINEAR = (
    _FOUR_LEAVES.partition("gates:")[0].replace("on_success: fork_input", "on_success: first")
    + "transforms:"
    + _mark("mark_first", "first", "second", "x1")
    + _mark("mark_second", "second", "out", "b")
)
# Each shape: its pipeline, the marks whose row fails, and how many work items the follower is offered.
_SHAPES: Mapping[str, tuple[str, frozenset[str], int]] = {
    "linear-discarded": (_LINEAR, frozenset({"'x1'"}), 1),
    "linear-written": (_LINEAR, frozenset(), 1),
    "coalesce-depth-three": (_FOUR_LEAVES, _ALL_LOST, len(_LEAVES)),
}


def _totals(result: RunResult) -> RunResult:
    return replace(result, run_id="run")


def _install(patch: pytest.MonkeyPatch, shape: str) -> None:
    patch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))


def _keep_results(patch: pytest.MonkeyPatch) -> list[RunResult]:
    results: list[RunResult] = []

    def keep(original: Callable[..., RunResult]) -> Callable[..., RunResult]:
        def call(*args: Any, **kwargs: Any) -> RunResult:
            results.append(original(*args, **kwargs))
            return results[-1]

        return call

    patch.setattr(Orchestrator, "run", keep(Orchestrator.run))
    patch.setattr(Orchestrator, "resume", keep(Orchestrator.resume))
    return results


def _follow_until_death(root: str, shape: str, run_id: str, stop_at: _Point) -> None:
    patch = pytest.MonkeyPatch()
    _install(patch, shape)
    run = _build(Path(root), SinkEffectExecutionPurpose.FRESH, pipeline=_SHAPES[shape][0])
    with _StopAfterCommit(stop_at, _die).watch({"db": run.db}, patch):
        run.drain_follower(run_id, start_plugins=True)


def _bury(run: _Run, run_id: str) -> None:
    """Let the run see at once that the follower, and any claim it left open, has expired."""
    with run.db.connection() as conn:
        workers = conn.execute(
            select(run_workers_table.c.worker_id).where(run_workers_table.c.role == "follower", run_workers_table.c.status == "active")
        ).scalars()
        followers = list(workers)
        leased = list(
            conn.execute(
                select(token_work_items_table.c.work_item_id).where(
                    token_work_items_table.c.run_id == run_id, token_work_items_table.c.status == TokenWorkStatus.LEASED.value
                )
            ).scalars()
        )
    for worker_id in followers:
        expire_worker(run.db.engine, worker_id, seconds_ago=10_000)
    for work_item_id in leased:
        expire_lease(run.db.engine, work_item_id, seconds_ago=10_000)


def _run_with_follower(
    run: _Run, shape: str, patch: pytest.MonkeyPatch, *, follow: Callable[[str], None], leader_stops: bool
) -> tuple[str, Exception | None]:
    """Run with ``follow`` in place of the leader's drain, once the offered work is ready. Returns the run's error."""
    intake = RowProcessor._run_barrier_intake_pass
    offered = _SHAPES[shape][2]
    run_ids: list[str] = []

    def hand_off(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        # The class-wide patch is also entered by the follower's own drain.
        if run_ids or len(_ready_work_ids(run.db, ctx.run_id)) != offered or not _at_the_follower_nodes(run, ctx.run_id, shape):
            return intake(processor, ctx)
        run_ids.append(ctx.run_id)
        follow(ctx.run_id)
        _bury(run, ctx.run_id)
        if leader_stops:
            raise _Cut("the leader stops after its follower")
        return intake(processor, ctx)

    raised: Exception | None = None
    with patch.context() as handing:
        handing.setattr(RowProcessor, "_run_barrier_intake_pass", hand_off)
        try:
            run.run()
        except AssertionError:
            raise
        except Exception as exc:
            raised = exc
    assert len(run_ids) == 1, (shape, raised)
    return run_ids[0], raised


def _at_the_follower_nodes(run: _Run, run_id: str, shape: str) -> bool:
    """The leader has flushed the source's buffer, and every ready item stands at one of the first marks."""
    first = {"mark_first"} if shape.startswith("linear") else {"mark_x1", "mark_x2", "mark_y1", "mark_y2"}
    transforms = run.config.transforms
    nodes = {
        str(node)
        for step, node in run.graph.get_transform_id_map().items()
        if isinstance(transform := transforms[step], ValueTransform) and transform._operations[0].target in first
    }
    work = token_work_items_table.c
    with run.db.connection() as conn:
        ready = conn.execute(select(work.node_id).where(work.run_id == run_id, work.status == TokenWorkStatus.READY.value)).scalars()
        return {str(node) for node in ready} <= nodes


def _stopped_item(run: _Run) -> str:
    """What the stopped claim left: whether its token was decided, and how the item stands."""
    work, outcomes = token_work_items_table, token_outcomes_table
    with run.db.connection() as conn:
        found = conn.execute(
            select(work.c.status, outcomes.c.outcome)
            .select_from(
                work.outerjoin(
                    outcomes, (outcomes.c.run_id == work.c.run_id) & (outcomes.c.token_id == work.c.token_id) & (outcomes.c.completed == 1)
                )
            )
            .where(work.c.status.in_((TokenWorkStatus.LEASED.value, TokenWorkStatus.FAILED.value)))
            .order_by(work.c.updated_at.desc())
        ).all()
    open_or_failed = [("decided" if outcome else "undecided", str(status)) for status, outcome in found]
    return "+".join("-".join(item) for item, _count in sorted(Counter(open_or_failed).items())) or "closed"


@pytest.mark.timeout(1800)
@pytest.mark.parametrize("shape", _SHAPES)
def test_a_follower_that_stops_after_a_commit_changes_no_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    pipeline = _SHAPES[shape][0]
    _install(monkeypatch, shape)
    results = _keep_results(monkeypatch)
    counting = _StopAfterCommit()
    control = _build(tmp_path / "control", SinkEffectExecutionPurpose.FRESH, pipeline=pipeline)

    def follow_to_the_end(run_id: str) -> None:
        with counting.watch({"db": control.db}, monkeypatch):
            control.drain_follower(run_id)

    try:
        _run_id, raised = _run_with_follower(control, shape, monkeypatch, follow=follow_to_the_end, leader_stops=False)
        assert raised is None
        expected = _record(control), _totals(results.pop())
    finally:
        control.db.close()
    alone = _build(tmp_path / "alone", SinkEffectExecutionPurpose.FRESH, pipeline=pipeline)
    try:
        alone.run()
        assert (_record(alone), _totals(results.pop())) == expected
    finally:
        alone.db.close()

    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload([__name__])
    classes: Counter[tuple[str, str, str]] = Counter()
    left_behind: Counter[tuple[str, str]] = Counter()
    different: list[tuple[_Point, str, str, str]] = []
    points = counting.points()
    for stop_at in points:
        for stopped_by in ("error", "death"):
            for leader_stops in (False, True):
                leader = "leader-stops" if leader_stops else "leader-goes-on"
                root = tmp_path / f"{stopped_by}-{leader}-{stop_at.after}-{stop_at.number}"
                run = _build(root, SinkEffectExecutionPurpose.FRESH, pipeline=pipeline)

                def follow(
                    run_id: str, run: _Run = run, root: Path = root, stop_at: _Point = stop_at, stopped_by: str = stopped_by
                ) -> None:
                    if stopped_by == "error":
                        stop = _StopAfterCommit(stop_at)
                        with stop.watch({"db": run.db}, monkeypatch), pytest.raises(Exception) as first:
                            run.drain_follower(run_id)
                        assert stop.fired and isinstance(first.value, Exception), stop_at
                    else:
                        child = context.Process(target=_follow_until_death, args=(str(root), shape, run_id, stop_at))
                        child.start()
                        child.join(timeout=120)
                        assert child.exitcode == _DIED, (stop_at, child.exitcode)
                    left_behind[stopped_by, _stopped_item(run)] += 1

                try:
                    run_id, raised = _run_with_follower(run, shape, monkeypatch, follow=follow, leader_stops=leader_stops)
                    if raised is None:
                        seen = _record(run), _totals(results.pop())
                finally:
                    run.db.close()
                ended = "live run finished" if raised is None else f"resumed after {type(raised).__name__}"
                if raised is not None:
                    fresh = _build_for_resume(root, pipeline)
                    try:
                        point = RecoveryManager(fresh.db, fresh.checkpoints).get_resume_point(run_id, fresh.graph)
                        fresh.orchestrator.resume(
                            resume_point=point,
                            config=fresh.config,
                            graph=fresh.graph,
                            settings=fresh.settings,
                            payload_store=fresh.payload_store,
                        )
                        seen = _record(fresh), _totals(results.pop())
                    except Exception as exc:
                        classes[stopped_by, leader, "resume raised"] += 1
                        different.append(
                            (stop_at, stopped_by, leader, f"live {type(raised).__name__}: {raised}; resume {type(exc).__name__}: {exc}")
                        )
                        continue
                    finally:
                        fresh.db.close()
                classes[stopped_by, leader, ended] += 1
                if seen != expected:
                    different.append((stop_at, stopped_by, leader, f"{ended}; saw {seen}; expected {expected}"))

    print(f"follower sweep [{shape}]: commits={counting.commits} claims={counting.claims} points={len(points)}")
    for key, count in sorted(classes.items()):
        print(" ", *key, count)
    print("  left behind", dict(sorted(left_behind.items())))
    for line in different:
        print(*line)
    assert different == []
    assert results == []
    assert expected[1].status in {RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES}


def _build_for_resume(root: Path, pipeline: str) -> _Run:
    return _build(root, SinkEffectExecutionPurpose.RESUME, pipeline=pipeline)
