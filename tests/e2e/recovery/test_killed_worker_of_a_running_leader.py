"""The leader takes a killed worker's row back, however long the run had already lasted.

The web starts a run with a permit, and then the run's repositories are built a second time
before its first row. The leader's heartbeat and its sweep for dead workers must still
share one record of the beats that were answered.
"""

from __future__ import annotations

import multiprocessing
import os
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

import elspeth.contracts.coordination as coordination
from elspeth.cli_payload import payload_policy
from elspeth.contracts import PipelineRow
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.landscape.schema import run_workers_table, runs_table
from elspeth.core.payload_ledger.permit import stage_for_permit
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.follower import FollowerProcessor, build_follower_processor
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.engine.scheduler_drain import SchedulerDrainCoordinator
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.e2e.recovery.test_follower_eof_convergence import join_as_follower
from tests.e2e.recovery.test_peer_wait_progress import _chain, _written
from tests.fixtures.run_payload_admission import WEB_POLICY
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _SHAPES, _build
from tests.integration.pipeline.test_stop_probe_sweep import _run, _status

# In place of the shipped 80 s, for the liveness window and the grace after it, and of a beat every 15 s.
_WINDOW = 3.0
_BEAT = 0.5
# In place of the shipped 300 s: a worker is not evicted while its claim on a row has time left.
_LEASE = 2
# Many times what the leader needs. A run that never takes the row back is stopped then, and fails the test.
_GIVE_UP_SECONDS = 45.0


@contextmanager
def _short_window() -> Iterator[None]:
    beats = RunHeartbeatThread.__init__.__kwdefaults__
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(coordination, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
        patch.setitem(beats, "window_seconds", _WINDOW)
        patch.setitem(beats, "heartbeat_seconds", _BEAT)
        yield


def _pipeline(root: Path, database_url: str, purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH) -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(_SHAPES, "three_rows", (_chain(1), lambda *_: False))
        return _build(
            root, "three_rows", docs=[{"id": number, "value": 1} for number in (1, 2, 3)], purpose=purpose, database_url=database_url
        )


def _start_as_the_web_does(env: dict[str, Any], root: Path, stop: threading.Event) -> None:
    permit = RunStartPermitBinding(uuid4().hex, "first", 1, "f" * 64)
    context = stage_for_permit(env["db"], root=root / "payloads", permit=permit, policy=WEB_POLICY)
    env["orchestrator"].run(
        env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=context.store,
        payload_context=context,
        payload_policy=WEB_POLICY,
        initiated_by_user_id=WEB_POLICY.read_user_id,
        auth_provider_type=WEB_POLICY.read_auth_provider_type,
        run_id=permit.run_id,
        run_start_permit=permit,
        shutdown_event=stop,
        openrouter_catalog_sha256="a" * 64,
        openrouter_catalog_source="bundled",
    )


def _resume(env: dict[str, Any], stop: threading.Event) -> None:
    with env["db"].connection() as conn:
        run_id = conn.scalars(select(runs_table.c.run_id)).one()
    env["orchestrator"].resume(
        resume_point=RecoveryManager(env["db"], env["checkpoints"]).get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        payload_policy=payload_policy(env["settings"].payload_store, continuation=(env["db"], run_id)),
        shutdown_event=stop,
    )


def _stopped_in_its_first_row(run: Callable[[threading.Event], None]) -> None:
    stop = threading.Event()
    process = ValueTransform.process

    def stopping(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        stop.set()
        return process(self, row, ctx)

    with pytest.MonkeyPatch.context() as patch, pytest.raises(GracefulShutdownError):
        patch.setattr(ValueTransform, "process", stopping)
        run(stop)


def _joined_worker(root: Path, database_url: str, pipe: Connection) -> None:
    """Join as ``elspeth join`` does, take a row, beat, and never finish the row."""
    env = _pipeline(root, database_url)
    pipe.send("ready")
    process = ValueTransform.process

    def never_ends(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        pipe.send(row["id"])
        time.sleep(600)
        return process(self, row, ctx)

    beats = FollowerProcessor.__init__.__kwdefaults__
    with _short_window(), pytest.MonkeyPatch.context() as patch:
        patch.setitem(beats, "window_seconds", _WINDOW)
        patch.setitem(beats, "heartbeat_seconds", _BEAT)
        patch.setitem(build_follower_processor.__kwdefaults__, "scheduler_lease_seconds", _LEASE)
        patch.setattr(ValueTransform, "process", never_ends)
        processor, ctx = join_as_follower(env, pipe.recv(), item_heartbeat_seconds=1)
        processor.run(ctx)


@contextmanager
def _beside_a_worker_that_is_killed(root: Path, database_url: str) -> Iterator[list[int]]:
    """While the leader has its first row, a joined worker takes another one and is killed.

    Yield the row that the worker had.
    """
    spawn = multiprocessing.get_context("spawn")
    here, there = spawn.Pipe()
    child = spawn.Process(target=_joined_worker, args=(root, database_url, there))
    child.start()
    there.close()
    process = ValueTransform.process
    taken: list[int] = []

    def let_the_worker_take_another(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if not taken:
            here.send(ctx.run_id)
            assert here.poll(60)
            taken.append(here.recv())
            # Two beats, so that its deadline is a short one.
            time.sleep(2.5 * _BEAT)
            assert child.pid is not None
            os.kill(child.pid, signal.SIGKILL)
            child.join(30)
            assert child.exitcode == -signal.SIGKILL
        return process(self, row, ctx)

    try:
        assert here.poll(120) and here.recv() == "ready"
        with _short_window(), pytest.MonkeyPatch.context() as patch:
            patch.setattr(ValueTransform, "process", let_the_worker_take_another)
            yield taken
    finally:
        here.close()
        child.kill()
        child.join(30)


def _worker_states(env: dict[str, Any]) -> list[str]:
    with env["db"].connection() as conn:
        return list(conn.scalars(select(run_workers_table.c.status).where(run_workers_table.c.role == "follower")))


def _execute(env: dict[str, Any], root: Path, start: str, stop: threading.Event) -> None:
    if start == "web":
        _start_as_the_web_does(env, root, stop)
    else:
        _run(env, stop)


def _interrupted(env: dict[str, Any], root: Path, database_url: str, start: str) -> dict[str, Any]:
    """Stop the run in its first row, and return what a resume needs."""
    _stopped_in_its_first_row(lambda stop: _execute(env, root, start, stop))
    assert _status(env) == "interrupted"
    env["db"].close()
    return _pipeline(root, database_url, SinkEffectExecutionPurpose.RESUME)


def _run_until_done(run: Callable[[threading.Event], None]) -> None:
    stop = threading.Event()
    give_up = threading.Timer(_GIVE_UP_SECONDS, stop.set)
    give_up.start()
    try:
        run(stop)
    except GracefulShutdownError:
        pytest.fail(f"the killed worker's row had not come back after {_GIVE_UP_SECONDS} s")
    finally:
        give_up.cancel()


@pytest.mark.parametrize("start", ["web", "command-line"])
@pytest.mark.parametrize("resumed", [False, True], ids=["first-leader", "resumed"])
def test_every_heartbeat_and_the_sweep_of_one_leader_share_one_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str, resumed: bool
) -> None:
    database_url = f"sqlite:///{tmp_path / 'audit.db'}"
    env = _pipeline(tmp_path, database_url)
    if resumed:
        env = _interrupted(env, tmp_path, database_url, start)
    writers: list[AnsweredBeats] = []
    readers: list[AnsweredBeats | None] = []
    begin, build = RunHeartbeatThread.start, SchedulerDrainCoordinator.__init__

    def beginning(self: RunHeartbeatThread) -> None:
        writers.append(self._answered_beats)
        begin(self)

    def building(self: SchedulerDrainCoordinator, **wiring: Any) -> None:
        build(self, **wiring)
        readers.append(self._answered_beats)

    monkeypatch.setattr(RunHeartbeatThread, "start", beginning)
    monkeypatch.setattr(SchedulerDrainCoordinator, "__init__", building)
    if resumed:
        _resume(env, threading.Event())
    else:
        _execute(env, tmp_path, start, threading.Event())
    assert _status(env) == "completed"
    env["db"].close()
    # A first leader also beats while it takes over the payloads of the start.
    assert len(writers) == (1 if resumed else 2)
    assert len(readers) == 1
    assert all(record is writers[0] for record in [*writers, *readers])


class KilledWorkerCases:
    @pytest.mark.parametrize(
        ("start", "resumed"),
        [("web", False), ("command-line", False), ("web", True)],
        ids=["web", "command-line", "resumed"],
    )
    def test_its_row_comes_back_and_the_run_completes(self, tmp_path: Path, database_url: str, start: str, resumed: bool) -> None:
        env = _pipeline(tmp_path, database_url)
        if resumed:
            env = _interrupted(env, tmp_path, database_url, start)
        with _beside_a_worker_that_is_killed(tmp_path, database_url) as taken:
            _run_until_done(lambda stop: _resume(env, stop) if resumed else _execute(env, tmp_path, start, stop))
        assert _worker_states(env) == ["evicted"]
        assert _status(env) == "completed"
        env["db"].close()
        assert len(taken) == 1
        assert _written(tmp_path) == [1, 2, 3]


@pytest.mark.timing_sensitive
@pytest.mark.timeout(240)
class TestSQLiteKilledWorker(KilledWorkerCases):
    """The worker and the leader are two processes on one database file."""

    @pytest.fixture
    def database_url(self, tmp_path: Path) -> str:
        return f"sqlite:///{tmp_path / 'audit.db'}"
