"""A follower that stops after a commit of its claim leaves the run its uninterrupted result.

The leader hands its ready work to one follower. The follower stops after a
commit of a claim, on an error or by the death of its process. The leader then
goes on, or it stops too. The run, or its resume, must end with the record and
the totals of a run that nothing stopped.
"""

from __future__ import annotations

import multiprocessing
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NoReturn

import pytest
from sqlalchemy import select

from elspeth.contracts import PipelineRow, RowResult
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.enums import RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.run_result import RunResult
from elspeth.contracts.scheduler import FollowerResultFact, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import run_workers_table, token_outcomes_table, token_work_items_table
from elspeth.engine.admission import AdmissionPermit
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.processor import RowProcessor
from elspeth.engine.scheduler_drain import SchedulerDrainCoordinator
from elspeth.engine.work_items import WorkItem
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.landscape import expire_lease, expire_worker, leader_token_for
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
    _resume,
    _Run,
)
from tests.integration.pipeline.test_resume_after_an_error_in_a_claim import _DIED, _die, _Point, _StopAfterCommit

_LINEAR = (
    _FOUR_LEAVES.partition("gates:")[0].replace("on_success: fork_input", "on_success: first")
    + "transforms:"
    + _mark("mark_first", "first", "second", "x1")
    + _mark("mark_second", "second", "out", "b")
)
_MARKS = ("x1", "x2", "y1", "y2")
_ONE_COALESCE = (
    _FOUR_LEAVES.partition("gates:")[0]
    + """gates:
  - name: spread
    input: fork_input
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [to_x1, to_x2, to_y1, to_y2]
transforms:"""
    + "".join(_mark(f"mark_{mark}", f"to_{mark}", f"in_{mark}", mark) for mark in _MARKS)
    + """
coalesce:
  - name: merge
    branches: {{to_x1: in_x1, to_x2: in_x2, to_y1: in_y1, to_y2: in_y2}}
    policy: best_effort
    timeout_seconds: 600
    merge: nested
    on_success: out
"""
)


@dataclass(frozen=True, slots=True)
class _Shape:
    pipeline: str
    # The marks whose row fails, and how many work items the followers are offered.
    lost: frozenset[str]
    offered: int
    # Each follower takes one item, in queue order. Before the stop one is held at a barrier, and one
    # is left undecided for the resume to requeue. After the stop one is held.
    neighbours: bool = False


_SHAPES: Mapping[str, _Shape] = {
    "linear-discarded": _Shape(_LINEAR, frozenset({"'x1'"}), 1),
    "linear-written": _Shape(_LINEAR, frozenset(), 1),
    "coalesce-depth-three": _Shape(_FOUR_LEAVES, _ALL_LOST, len(_LEAVES)),
    # x1 is held, x2 is requeued, the stopping follower loses y1, and y2 is held.
    "coalesce-beside-held-and-requeued-leaves": _Shape(_ONE_COALESCE, frozenset({"'y1'"}), len(_MARKS), neighbours=True),
}


def _totals(result: RunResult) -> RunResult:
    return replace(result, run_id="run")


def _install(patch: pytest.MonkeyPatch, shape: str) -> None:
    patch.setattr(ValueTransform, "process", _lose(_SHAPES[shape].lost, ValueTransform.process))


@contextmanager
def _one_claim(patch: pytest.MonkeyPatch, shape: str) -> Iterator[None]:
    """Beside its neighbours, a follower takes one item."""
    claim_ready = SchedulerDrainCoordinator._claim_ready
    claims = 0

    def claim_once(coordinator: SchedulerDrainCoordinator, permit: AdmissionPermit) -> TokenWorkItem | None:
        nonlocal claims
        claims += 1
        return claim_ready(coordinator, permit) if claims == 1 else None

    with patch.context() as limited:
        if _SHAPES[shape].neighbours:
            limited.setattr(SchedulerDrainCoordinator, "_claim_ready", claim_once)
        yield


def _drain(run: _Run, patch: pytest.MonkeyPatch, shape: str, run_id: str, **kwargs: Any) -> None:
    with _one_claim(patch, shape):
        run.drain_follower(run_id, once=_SHAPES[shape].neighbours, **kwargs)
        # A stop after the last commit fires at the next statement, and a drain of one claim has none.
        _ready_work_ids(run.db, run_id)


def _neighbours_before(run: _Run, patch: pytest.MonkeyPatch, shape: str, run_id: str, *, requeued: bool) -> None:
    """One neighbour's item is held at the barrier, and another's fails undecided, for the resume to requeue."""
    if not _SHAPES[shape].neighbours:
        return
    _drain(run, patch, shape, run_id, worker="holds-before")
    with patch.context() as failing:
        if requeued:

            def fail(*_args: Any, **_kwargs: Any) -> NoReturn:
                raise _Cut("a neighbour stops before its item is decided")

            failing.setattr(RowProcessor, "_process_single_token", fail)
        with pytest.raises(_Cut) if requeued else nullcontext():
            _drain(run, patch, shape, run_id, worker="is-requeued")


def _neighbours_after(run: _Run, patch: pytest.MonkeyPatch, shape: str, run_id: str) -> None:
    if _SHAPES[shape].neighbours:
        _drain(run, patch, shape, run_id, worker="holds-after")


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
    run = _build(Path(root), SinkEffectExecutionPurpose.FRESH, pipeline=_SHAPES[shape].pipeline)
    with _StopAfterCommit(stop_at, _die).watch({"db": run.db}, patch):
        _drain(run, patch, shape, run_id, start_plugins=True)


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
    run: _Run, shape: str, patch: pytest.MonkeyPatch, *, follow: Callable[[TokenSchedulerRepository, str], None], leader_stops: bool
) -> tuple[str, Exception | None]:
    """Run with ``follow`` in place of the leader's drain, once the offered work is ready. Returns the run's error."""
    intake = RowProcessor._run_barrier_intake_pass
    offered = _SHAPES[shape].offered
    run_ids: list[str] = []

    def hand_off(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        # The class-wide patch is also entered by the follower's own drain.
        if run_ids or len(_ready_work_ids(run.db, ctx.run_id)) != offered or not _at_the_follower_nodes(run, ctx.run_id, shape):
            return intake(processor, ctx)
        run_ids.append(ctx.run_id)
        follow(processor._scheduler, ctx.run_id)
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
    pipeline = _SHAPES[shape].pipeline
    _install(monkeypatch, shape)
    results = _keep_results(monkeypatch)
    counting = _StopAfterCommit()
    control = _build(tmp_path / "control", SinkEffectExecutionPurpose.FRESH, pipeline=pipeline)

    def follow_to_the_end(_scheduler: TokenSchedulerRepository, run_id: str) -> None:
        _neighbours_before(control, monkeypatch, shape, run_id, requeued=False)
        with counting.watch({"db": control.db}, monkeypatch):
            _drain(control, monkeypatch, shape, run_id)
        _neighbours_after(control, monkeypatch, shape, run_id)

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
                    _scheduler: TokenSchedulerRepository,
                    run_id: str,
                    run: _Run = run,
                    root: Path = root,
                    stop_at: _Point = stop_at,
                    stopped_by: str = stopped_by,
                ) -> None:
                    _neighbours_before(run, monkeypatch, shape, run_id, requeued=True)
                    if stopped_by == "error":
                        stop = _StopAfterCommit(stop_at)
                        with stop.watch({"db": run.db}, monkeypatch), pytest.raises(Exception) as first:
                            _drain(run, monkeypatch, shape, run_id)
                        assert stop.fired and isinstance(first.value, Exception), stop_at
                    else:
                        child = context.Process(target=_follow_until_death, args=(str(root), shape, run_id, stop_at))
                        child.start()
                        child.join(timeout=120)
                        assert child.exitcode == _DIED, (stop_at, child.exitcode)
                    left_behind[stopped_by, _stopped_item(run)] += 1
                    _neighbours_after(run, monkeypatch, shape, run_id)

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


class _Lost(BaseException):
    """The follower is gone: its drain records nothing, and its claim stays open."""


# What each follower does with the one offered row, in turn. "before" and "after" lose the claim before
# or after the row was finished, and "error" ends the last claim as its work returns.
_RECLAIMS = {
    "lost-claim-finished-the-row": ("after", "error"),
    "new-claim-finished-the-row": ("before", "error"),
    "first-of-three-finished-the-row": ("after", "after", "error"),
    "second-of-three-finished-the-row": ("before", "after", "error"),
}


@pytest.mark.parametrize("leader_stops", [False, True], ids=["live-run", "resume"])
@pytest.mark.parametrize("claims", _RECLAIMS.values(), ids=_RECLAIMS)
def test_an_error_on_a_reclaimed_row_counts_the_row_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claims: tuple[str, ...], leader_stops: bool
) -> None:
    shape = "linear-discarded"
    pipeline = _SHAPES[shape].pipeline
    _install(monkeypatch, shape)
    plugin_calls = 0
    process = ValueTransform.process

    def count_calls(self: ValueTransform, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        nonlocal plugin_calls
        plugin_calls += 1
        return process(self, row, ctx)

    monkeypatch.setattr(ValueTransform, "process", count_calls)
    results = _keep_results(monkeypatch)
    alone = _build(tmp_path / "alone", SinkEffectExecutionPurpose.FRESH, pipeline=pipeline)
    try:
        alone.run()
        expected = _record(alone), _totals(results.pop())
    finally:
        alone.db.close()
    assert plugin_calls == 1
    assert (expected[1].rows_processed, expected[1].rows_quarantined) == (1, 1)

    root = tmp_path / "reclaimed"
    run = _build(root, SinkEffectExecutionPurpose.FRESH, pipeline=pipeline)
    work = RowProcessor._process_single_token

    def follow(scheduler: TokenSchedulerRepository, run_id: str) -> None:
        for number, kind in enumerate(claims):

            def claimed(processor: RowProcessor, *args: Any, kind: str = kind, **kwargs: Any) -> Any:
                if kind == "before":
                    raise _Lost
                work(processor, *args, **kwargs)
                raise _Lost if kind == "after" else _Cut("the claim ends on an error after the row was finished")

            with monkeypatch.context() as patch:
                patch.setattr(RowProcessor, "_process_single_token", claimed)
                with pytest.raises(_Cut if kind == "error" else _Lost):
                    run.drain_follower(run_id, worker=f"follower-{number}")
            _bury(run, run_id)
            if kind != "error":
                leader = leader_token_for(run.db, run_id)
                assert scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=0) == 1
        assert _stopped_item(run) == "decided-failed"

    try:
        run_id, raised = _run_with_follower(run, shape, monkeypatch, follow=follow, leader_stops=leader_stops)
        assert type(raised) is (_Cut if leader_stops else type(None)), raised
        if leader_stops:
            run.db.close()
            run = _build(root, SinkEffectExecutionPurpose.RESUME, pipeline=pipeline)
            _resume(run, run_id)
        assert (_record(run), _totals(results.pop())) == expected
        counted = tuple(TokenSchedulerRepository(run.db.engine).reads.follower_results(run_id=run_id))
        assert counted == (FollowerResultFact(TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE),)
    finally:
        run.db.close()
    assert results == []
    # Once the row was finished, no later claim called the plugin again.
    assert plugin_calls == 2
