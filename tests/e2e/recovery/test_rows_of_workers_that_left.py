"""A worker that leaves with a row unfinished does not make a healthy run end in an error.

The worker failed the row without an outcome and left the run. At the end of its
input the leader takes the row back and processes it, in a run and in a resume.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from sqlalchemy import func, select

from elspeth.contracts import PipelineRow
from elspeth.contracts.payload_identity import RunTakenOverError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.tier_registry import FrameworkBugError
from elspeth.core.landscape.schema import run_workers_table, scheduler_events_table
from elspeth.engine.orchestrator.follower import FollowerProcessor
from elspeth.engine.orchestrator.leader_follower_drain import LeaderFollowerDrain
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sinks import _local_file_effects
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.e2e.recovery.test_follower_eof_convergence import join_as_follower
from tests.e2e.recovery.test_resume_right_after_an_end import (
    _DOCS,
    _finish,
    _paused_leader,
    _pipeline,
    _run_id,
    _shorten_the_waits,
    _written,
)
from tests.fixtures.landscape import expire_leader_seat
from tests.integration.pipeline.test_stop_probe_sweep import _run, _status


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    _shorten_the_waits(monkeypatch)


def _rows_taken_back(env: dict[str, Any]) -> int:
    events = scheduler_events_table.c
    with env["db"].connection() as conn:
        return int(conn.execute(select(func.count()).where(events.event_type == "resume_requeue_failed")).scalar_one())


def _ended_leases_of_joined_workers(env: dict[str, Any]) -> int:
    events, workers = scheduler_events_table.c, run_workers_table.c
    query = select(func.count()).join_from(scheduler_events_table, run_workers_table, workers.worker_id == events.from_lease_owner)
    with env["db"].connection() as conn:
        return int(conn.execute(query.where(events.event_type == "recover_expired_lease", workers.role == "follower")).scalar_one())


def _joined_workers(env: dict[str, Any]) -> list[str]:
    with env["db"].connection() as conn:
        return list(conn.execute(select(run_workers_table.c.status).where(run_workers_table.c.role == "follower")).scalars())


class _Followers:
    """Followers that join in the leader's own thread, fail the first row they take, and leave.

    The first one comes while the leader processes its first row.
    """

    def __init__(self, root: Path, patch: pytest.MonkeyPatch, *, the_row_always_fails: bool = False) -> None:
        self._root = root
        self._envs: list[dict[str, Any]] = []
        self._working = False
        self.failed: list[int] = []
        original = ValueTransform.process

        def process(transform: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
            if self._working:
                self.failed.append(row["id"])
                raise FrameworkBugError("the follower fails")
            if not self._envs:
                assert ctx.run_id is not None
                self.one_comes_and_leaves(ctx.run_id)
            if the_row_always_fails and row["id"] in self.failed:
                raise FrameworkBugError("the row always fails")
            return original(transform, row, ctx)

        patch.setattr(ValueTransform, "process", process)

    @property
    def count(self) -> int:
        return len(self._envs)

    def one_comes_and_leaves(self, run_id: str) -> None:
        env = _pipeline(self._root)
        self._envs.append(env)
        follower, ctx = join_as_follower(env, run_id)
        self._working = True
        try:
            with pytest.raises(FrameworkBugError, match="the follower fails"):
                follower.run(ctx)
        finally:
            self._working = False

    def close(self) -> None:
        for env in self._envs:
            env["db"].close()


@contextmanager
def _led(root: Path, patch: pytest.MonkeyPatch, *, the_row_always_fails: bool = False) -> Iterator[tuple[dict[str, Any], _Followers]]:
    followers, env = _Followers(root, patch, the_row_always_fails=the_row_always_fails), _pipeline(root)
    try:
        yield env, followers
    finally:
        followers.close()
        env["db"].close()


def test_followers_that_leave_one_after_another_do_not_end_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each time the leader has taken the row back, the next follower takes it, fails it and leaves."""
    requeue = RowProcessor.requeue_rows_of_departed_workers
    with _led(tmp_path, monkeypatch) as (env, followers):

        def then_the_next_one(self: RowProcessor) -> int:
            taken_back = requeue(self)
            if followers.count < 3:
                followers.one_comes_and_leaves(self.run_id)
            return taken_back

        monkeypatch.setattr(RowProcessor, "requeue_rows_of_departed_workers", then_the_next_one)
        _run(env, Event())
        assert _status(env) == "completed"
        assert len(followers.failed) == 3 and len(set(followers.failed)) == 1
        assert _joined_workers(env) == ["departed"] * 3
        assert _rows_taken_back(env) == 3
    assert _written(tmp_path) == [doc["id"] for doc in _DOCS]


def test_a_row_that_fails_in_every_worker_ends_the_run_with_its_own_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _led(tmp_path, monkeypatch, the_row_always_fails=True) as (env, followers):
        with pytest.raises(FrameworkBugError, match="the row always fails"):
            _run(env, Event())
        assert _status(env) == "failed"
        assert followers.count == 1
        assert _rows_taken_back(env) == 1


def test_a_cut_after_the_output_was_written_writes_no_row_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The write contains the row that was taken back, and the run ends before the write is recorded as finished."""

    def cut(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("cut")

    with _led(tmp_path, monkeypatch) as (env, _):
        with monkeypatch.context() as patch:
            patch.setattr(_local_file_effects, "_after_replace", cut)
            with pytest.raises(OSError, match="cut"):
                _run(env, Event())
        assert _status(env) == "failed"
        assert _rows_taken_back(env) == 1
        assert _written(tmp_path) == [doc["id"] for doc in _DOCS]
    _finish(tmp_path)


@pytest.mark.timing_sensitive
def test_a_resume_finishes_the_row_that_a_living_follower_gives_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The leader dies, a resume takes the run over, and the follower's next write is refused while the resume waits for it.

    The takeover also refuses the write that would mark the row failed. So the row stays leased, and the lease ends when
    the follower has left the run, after it has closed for longer than any wait of the leader for its peers.
    """
    claimed, resume_waits = Event(), Event()
    original, wait = ValueTransform.process, LeaderFollowerDrain.wait_for_peer_leases
    depart = FollowerProcessor._best_effort_depart
    ended_with: list[BaseException] = []

    def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if threading.current_thread().name == "follower" and not claimed.is_set():
            claimed.set()
            assert resume_waits.wait(60)
        return original(self, row, ctx)

    def waits(self: LeaderFollowerDrain) -> None:
        resume_waits.set()
        wait(self)

    def depart_late(self: FollowerProcessor) -> None:
        time.sleep(2.0)
        depart(self)

    monkeypatch.setattr(FollowerProcessor, "_best_effort_depart", depart_late)
    monkeypatch.setattr(ValueTransform, "process", process)
    monkeypatch.setattr(LeaderFollowerDrain, "wait_for_peer_leases", waits)
    with _paused_leader(tmp_path, "in a transform") as (env, child, _):
        follower, ctx = join_as_follower(env, _run_id(env))

        def follow() -> None:
            try:
                follower.run(ctx)
            except BaseException as exc:
                ended_with.append(exc)

        thread = threading.Thread(target=follow, name="follower")
        thread.start()
        assert claimed.wait(60)
        child.kill()
        child.join(30)
        expire_leader_seat(env["db"], _run_id(env))
        _finish(tmp_path)
        thread.join(60)
        assert not thread.is_alive()
        assert [type(exc) for exc in ended_with] == [RunTakenOverError]
        assert str(ended_with[0]) == (
            "Another process has taken over this run. This worker stopped; its open rows are processed by the other one. Nothing is lost."
        )
        assert _joined_workers(env) == ["departed"]
        assert _rows_taken_back(env) == 0
        assert _ended_leases_of_joined_workers(env) == 1
