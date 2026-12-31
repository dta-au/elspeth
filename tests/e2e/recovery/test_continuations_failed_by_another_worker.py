"""A joined worker claims a row that the leader has just published, fails it, and leaves.

The leader keeps the live payload of every row it publishes: what a barrier
releases, and the children of a fork or an expansion. When another worker fails
such a row without an outcome, the leader drops its own copy and goes on. The
row stays failed in the journal until the end of the input, where the leader
takes it back once that worker has left. The run then ends like one that no
other worker joined, with every row written once.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from sqlalchemy import func, select

from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.contracts.tier_registry import FrameworkBugError
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import rows_table, run_workers_table, scheduler_events_table, token_work_items_table
from elspeth.engine.orchestrator.follower import FollowerProcessor
from elspeth.engine.orchestrator.leader_follower_drain import LeaderFollowerDrain
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.e2e.recovery.test_follower_eof_convergence import join_as_follower
from tests.helpers.count_group_followers import allow_count_group_follower, at_source_end
from tests.integration.pipeline.test_nested_loss_stop_and_crash import (
    _HEAD,
    _INNER_SCOPE,
    _INNER_SCOPE_DECLARED,
    _SCOPE_CLOSER,
    _SHAPES,
    _build,
    _mark,
)
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _signature, _status

_DOCS = [{"id": number, "value": 10 * number, "items": [1, 2]} for number in range(1, 4)]
_TRANSFORMS = (
    _HEAD.replace("on_success: fork_input", "on_success: released").rstrip("\n")
    + _INNER_SCOPE
    + _mark("mark_released", "released", "fork_input", "r")
    + _mark("mark_stitched", "stitched", "a_out", "s")
    + _mark("mark_b", "outer_b", "b_out", "b")
    + _mark("finalize", "JOINED", "out", "done")
    + _SCOPE_CLOSER
    + _INNER_SCOPE_DECLARED
)
_COALESCE = (
    _TRANSFORMS.replace("JOINED", "merge_outer")
    + """
coalesce:
  - name: merge_outer
    branches: {{outer_a: a_out, outer_b: b_out}}
    policy: require_all
    merge: nested
"""
)
_ROW_UNION = (
    _TRANSFORMS.replace("JOINED", "joined")
    + """
row_unions:
  - name: union_ab
    branches: {{outer_a: a_out, outer_b: b_out}}
    on_success: joined
"""
)
# What the leader published -> (the pipeline, the node at which its processing goes on).
_PUBLISHED = {
    "aggregation-release": (_COALESCE, "mark_released"),
    "fork-child": (_COALESCE, "mark_b"),
    "expansion-child": (_COALESCE, "lift"),
    "collector-release": (_COALESCE, "mark_stitched"),
    "coalesce-release": (_COALESCE, "merge_outer"),
    "row-union-release": (_ROW_UNION, "finalize"),
}


def _events(env: dict[str, Any], event_type: str) -> int:
    events = scheduler_events_table.c
    with env["db"].connection() as conn:
        return int(conn.execute(select(func.count()).where(events.event_type == event_type)).scalar_one())


class _FailingWorker:
    """Joins in the leader's thread as soon as the next claimable row waits at this node, and fails it.

    With ``after_the_work`` the row is processed first, so that everything its
    claim commits before the disposition is on record when the error comes.
    """

    def __init__(
        self, root: Path, patch: pytest.MonkeyPatch, shape: str, node: str, *, after_the_work: bool, then: Callable[[], None] = lambda: None
    ) -> None:
        self._then = then
        self._root, self._shape, self._node = root, shape, node
        self._env: dict[str, Any] | None = None
        self._working = False
        self.token: str | None = None
        self.rows_read = 0
        claim, process = TokenSchedulerRepository.claim_ready, RowProcessor._process_single_token

        def claim_after_the_worker(scheduler: TokenSchedulerRepository, **kwargs: Any) -> TokenWorkItem | None:
            if self._env is None:
                self._come_if_it_is_its_turn(scheduler, kwargs["member_token"])
            return claim(scheduler, **kwargs)

        def fail(processor: RowProcessor, **kwargs: Any) -> Any:
            if not self._working:
                return process(processor, **kwargs)
            self.token = kwargs["token"].token_id
            if after_the_work:
                process(processor, **kwargs)
            raise FrameworkBugError("the joined worker fails")

        patch.setattr(TokenSchedulerRepository, "claim_ready", claim_after_the_worker)
        patch.setattr(RowProcessor, "_process_single_token", fail)

    def _come_if_it_is_its_turn(self, scheduler: TokenSchedulerRepository, leader: WorkerMembershipToken) -> None:
        items = token_work_items_table.c
        with scheduler._engine.connect() as conn:
            waiting = conn.execute(
                select(items.node_id)
                .where(items.run_id == leader.run_id, items.status == "ready")
                .order_by(items.ingest_sequence, items.step_index, items.creation_seq)
                .limit(1)
            ).scalar()
            if waiting is None or f"_{self._node}_" not in waiting:
                return
            self.rows_read = conn.execute(
                select(func.count()).select_from(rows_table).where(rows_table.c.run_id == leader.run_id)
            ).scalar_one()
        self._env = _build(self._root, self._shape, docs=_DOCS)
        with allow_count_group_follower() if self._shape.endswith("-while-reading") else nullcontext():
            follower, ctx = join_as_follower(self._env, leader.run_id)
        self._working = True
        try:
            with pytest.raises(FrameworkBugError, match="the joined worker fails"):
                follower.run(ctx)
        finally:
            self._working = False
        self._then()

    def close(self) -> None:
        if self._env is not None:
            self._env["db"].close()


@pytest.fixture
def shapes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each pipeline twice: releasing each row while the source is still read, or all of them at its end."""
    for name, settings in (("coalesce", _COALESCE), ("row-union", _ROW_UNION)):
        monkeypatch.setitem(_SHAPES, f"{name}-at-the-end", (at_source_end(settings), lambda *_: False))
        monkeypatch.setitem(_SHAPES, f"{name}-while-reading", (settings.replace("count: 100", "count: 1"), lambda *_: False))
    yield


def _the_leader_ends(*_args: Any) -> TransformResult:
    raise FrameworkBugError("the leader ends")


def _control(root: Path, shape: str, docs: list[dict[str, Any]] = _DOCS) -> tuple[Any, ...]:
    env = _build(root, shape, docs=docs)
    try:
        _run(env, Event())
        assert _status(env) == "completed"
        return _signature(env, root)
    finally:
        env["db"].close()


@pytest.mark.usefixtures("shapes")
@pytest.mark.parametrize("after_the_work", [False, True], ids=["before-the-work", "after-the-work"])
@pytest.mark.parametrize("moment", ["while-reading", "at-the-end"])
@pytest.mark.parametrize("published", _PUBLISHED)
def test_the_run_ends_as_if_no_worker_had_failed_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: str, moment: str, after_the_work: bool
) -> None:
    settings, node = _PUBLISHED[published]
    shape = f"{'row-union' if settings is _ROW_UNION else 'coalesce'}-{moment}"
    expected = _control(tmp_path / "control", shape)
    root = tmp_path / "joined"
    env = _build(root, shape, docs=_DOCS)
    worker = _FailingWorker(root, monkeypatch, shape, node, after_the_work=after_the_work)
    try:
        _run(env, Event())
        assert worker.token is not None
        assert (worker.rows_read < len(_DOCS)) is (moment == "while-reading")
        assert _events(env, "resume_requeue_failed") == 1
        assert _signature(env, root) == expected
    finally:
        worker.close()
        env["db"].close()


@pytest.mark.usefixtures("shapes")
@pytest.mark.parametrize("moment", ["while-reading", "at-the-end"])
def test_the_leader_goes_on_at_once_and_takes_the_row_back_when_the_worker_has_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """The worker is still a member when the leader finds nothing to claim, and leaves during the leader's third wait."""
    shape = f"coalesce-{moment}"
    expected = _control(tmp_path / "control", shape)
    root = tmp_path / "joined"
    env = _build(root, shape, docs=_DOCS)
    depart = FollowerProcessor._best_effort_depart
    still_here: list[FollowerProcessor] = []
    taken_back_while_it_waited: list[int] = []

    def wait(_seconds: float) -> None:
        with env["db"].connection() as conn:
            statuses = conn.execute(select(run_workers_table.c.status).where(run_workers_table.c.role == "follower")).scalars().all()
        assert statuses == ["active"]
        taken_back_while_it_waited.append(_events(env, "resume_requeue_failed"))
        if len(taken_back_while_it_waited) == 3:
            depart(still_here.pop())

    monkeypatch.setattr(FollowerProcessor, "_best_effort_depart", lambda self: still_here.append(self))
    take_back = LeaderFollowerDrain.take_back_rows_of_departed_workers

    def take_back_with_the_waits_seen(drain: LeaderFollowerDrain) -> bool:
        monkeypatch.setattr(drain, "_sleep", wait)
        return take_back(drain)

    monkeypatch.setattr(LeaderFollowerDrain, "take_back_rows_of_departed_workers", take_back_with_the_waits_seen)
    worker = _FailingWorker(root, monkeypatch, shape, "mark_released", after_the_work=False)
    try:
        _run(env, Event())
        assert taken_back_while_it_waited == [0, 0, 0]
        assert not still_here
        assert _events(env, "resume_requeue_failed") == 1
        assert _signature(env, root) == expected
    finally:
        worker.close()
        env["db"].close()


@pytest.mark.usefixtures("shapes")
@pytest.mark.parametrize("published", ["aggregation-release", "coalesce-release"])
def test_a_stop_while_only_the_failed_row_is_owed_interrupts_the_run_and_a_resume_finishes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: str
) -> None:
    """The stop comes as the worker leaves. The leader has nothing else to do, whether it still holds the row's payload or not."""
    docs, shape = _DOCS[:1], "coalesce-at-the-end"
    expected = _control(tmp_path / "control", shape, docs)
    root, stop = tmp_path / "joined", Event()
    env = _build(root, shape, docs=docs)
    worker = _FailingWorker(root, monkeypatch, shape, _PUBLISHED[published][1], after_the_work=False, then=stop.set)
    try:
        with pytest.raises(GracefulShutdownError):
            _run(env, stop)
        assert _status(env) == "interrupted"
        assert _events(env, "resume_requeue_failed") == 0
    finally:
        worker.close()
        env["db"].close()
    env = _build(root, shape, docs=docs, purpose=SinkEffectExecutionPurpose.RESUME)
    try:
        assert _resume(env) is None
        assert _events(env, "resume_requeue_failed") == 1
        assert _signature(env, root) == expected
    finally:
        env["db"].close()


@pytest.mark.usefixtures("shapes")
def test_a_resume_takes_back_the_row_that_a_joined_worker_fails_in_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = "coalesce-at-the-end"
    expected = _control(tmp_path / "control", shape)
    root = tmp_path / "joined"
    env = _build(root, shape, docs=_DOCS)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(ValueTransform, "process", _the_leader_ends)
            with pytest.raises(FrameworkBugError, match="the leader ends"):
                _run(env, Event())
        assert _status(env) == "failed"
    finally:
        env["db"].close()
    env = _build(root, shape, docs=_DOCS, purpose=SinkEffectExecutionPurpose.RESUME)
    worker = _FailingWorker(root, monkeypatch, shape, "mark_b", after_the_work=False)
    try:
        assert _resume(env) is None
        assert worker.token is not None
        # The leader's own row at the start of the resume, and the worker's at its end.
        assert _events(env, "resume_requeue_failed") == 2
        assert _signature(env, root) == expected
    finally:
        worker.close()
        env["db"].close()
