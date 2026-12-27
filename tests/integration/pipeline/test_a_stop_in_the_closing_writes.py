"""A stop follows the same rules after the last row as before it, until the run has written its end.

Every row is decided then, so nothing is left to stop. The run ends as it would
have without the stop if the lock it waits for is released in time.
"""

from __future__ import annotations

import signal
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import RunStatus
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.landscape import database, held_locks
from elspeth.core.landscape.held_locks import LockWaitStopped
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.engine.orchestrator.run_finalization import RunFinalization
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline import test_run_waits_for_held_locks as waits
from tests.integration.pipeline.test_a_cancelled_run_waits_for_held_locks import (
    _AFTER_THE_STOP,
    SOON,
    CommandThatWaits,
    Holder,
    _left,
    _stop_before_the_second_row,
    two_ctrl_c_end_the_wait,
)
from tests.integration.pipeline.test_barrier_hold_payload import resume_pipeline, run_pipeline
from tests.integration.pipeline.test_run_waits_for_held_locks import _HOLD_SECONDS, _LIFT, _WINDOW, _build_resumable, _Holder


class _Ends(Exception):
    """In place of a process that dies before the run's last write."""


def _all_but_the_end(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    finalize = RunFinalization.finalize

    def ending(finalization: RunFinalization, factory: Any, status: RunStatus, **kwargs: Any) -> None:
        if status is RunStatus.COMPLETED:
            raise _Ends
        finalize(finalization, factory, status, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(_Ends):
        patch.setattr(RunFinalization, "finalize", ending)
        run_pipeline(env)


@pytest.fixture(params=["run", "resume", "resume with every row decided"])
def closing(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Callable[..., Any], dict[str, Any], _Holder]:
    holder = _Holder(tmp_path / "audit.db")
    waits._shorten_requests(monkeypatch, holder)
    env = _build_resumable(tmp_path, monkeypatch, _LIFT)
    if request.param == "run":
        return run_pipeline, env, holder
    if request.param == "resume":
        _stop_before_the_second_row(env, monkeypatch)
    else:
        _all_but_the_end(env, monkeypatch)
    return resume_pipeline, env, holder


def _with_a_stop(
    env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    execute: Callable[..., Any],
    stop: threading.Event,
    cause: StopCause,
    process_stops: threading.Event | None = None,
) -> None:
    orchestrator = env["orchestrator"]
    entry = orchestrator.run if execute is run_pipeline else orchestrator.resume

    def entered(*args: Any, **kwargs: Any) -> Any:
        ends_waits = (process_stops or threading.Event()).is_set if cause is StopCause.USER else None
        return entry(*args, **kwargs, shutdown_event=stop, stop_cause=lambda: cause, stop_ends_waits=ends_waits)

    monkeypatch.setattr(orchestrator, entry.__name__, entered)


#: A stop that comes just before a write finds the run at the same point as one that comes during it.
BEFORE_OR_DURING = pytest.mark.parametrize("after", [0.0, 0.5], ids=["stop before", "stop during"])


def _stop_after(seconds: float, stop: threading.Event) -> None:
    if seconds:
        threading.Timer(seconds, stop.set).start()
    else:
        stop.set()


@BEFORE_OR_DURING
@pytest.mark.parametrize("cause", [StopCause.USER, StopCause.HOST])
def test_a_run_that_waits_for_its_last_write_completes_after_a_stop(
    closing: tuple[Callable[..., Any], dict[str, Any], _Holder], monkeypatch: pytest.MonkeyPatch, cause: StopCause, after: float
) -> None:
    execute, env, holder = closing
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    stop, finalize = threading.Event(), RunFinalization.finalize
    _with_a_stop(env, monkeypatch, execute, stop, cause)

    def finalizing(finalization: RunFinalization, factory: Any, status: RunStatus, **kwargs: Any) -> None:
        holder.take(None)
        _stop_after(after, stop)
        threading.Timer(0.5 + _HOLD_SECONDS, holder.release.set).start()
        finalize(finalization, factory, status, **kwargs)

    monkeypatch.setattr(RunFinalization, "finalize", finalizing)
    try:
        assert execute(env).status is RunStatus.COMPLETED
    finally:
        holder.end()
    assert stop.is_set()
    assert _left(env) == ([RunStatus.COMPLETED.value], (0, 0, 0), [10, 20, 30])


@BEFORE_OR_DURING
@pytest.mark.parametrize(
    "owner, step",
    [(CheckpointManager, CheckpointManager.delete_checkpoints), (RunCoordinationRepository, RunCoordinationRepository.release_seat)],
)
def test_a_stop_in_the_clean_up_of_a_complete_run_leaves_it_complete(
    closing: tuple[Callable[..., Any], dict[str, Any], _Holder],
    monkeypatch: pytest.MonkeyPatch,
    owner: type,
    step: Callable[..., Any],
    after: float,
) -> None:
    """Nobody releases the lock. What is not cleaned up stays, as after a process that died there."""
    execute, env, holder = closing
    stop = threading.Event()
    _with_a_stop(env, monkeypatch, execute, stop, StopCause.HOST)
    monkeypatch.setattr(held_locks, "_AFTER_A_STOP_SECONDS", _AFTER_THE_STOP)
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)

    def held(*args: Any, **kwargs: Any) -> Any:
        holder.take(None)
        _stop_after(after, stop)
        return step(*args, **kwargs)

    monkeypatch.setattr(owner, step.__name__, held)
    try:
        assert execute(env).status is RunStatus.COMPLETED
        assert not holder.release.is_set()
    finally:
        holder.end()
    assert _left(env)[0] == [RunStatus.COMPLETED.value]


def test_a_stop_after_the_end_is_recorded_does_not_report_an_interruption(
    closing: tuple[Callable[..., Any], dict[str, Any], _Holder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run reads its record once more when it has written it, and a server may cut that read off too."""
    execute, env, _holder = closing
    complete, get_run = RunLifecycleRepository._complete_run_in, RunLifecycleRepository.get_run
    cut: list[bool] = []

    def completing(repository: RunLifecycleRepository, *args: Any, **kwargs: Any) -> Any:
        cut.append(False)
        return complete(repository, *args, **kwargs)

    def reading(repository: RunLifecycleRepository, run_id: str) -> Any:
        if cut == [False]:
            cut[0] = True
            raise LockWaitStopped("cut off")
        return get_run(repository, run_id)

    monkeypatch.setattr(RunLifecycleRepository, "_complete_run_in", completing)
    monkeypatch.setattr(RunLifecycleRepository, "get_run", reading)
    assert execute(env).status is RunStatus.COMPLETED
    assert cut == [True]
    assert _left(env) == ([RunStatus.COMPLETED.value], (0, 0, 0), [10, 20, 30])


def _held_while_the_stop_is_recorded(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, holder: Holder, stop: threading.Event, then: Callable[[], None]
) -> list[RunStatus]:
    """Stop the run in the work of a row with the lock free. Take the lock when the run is about to record that it was interrupted."""
    process, finalize = ValueTransform.process, RunFinalization.finalize
    recorded: list[RunStatus] = []

    def stopping(transform: ValueTransform, row: Any, ctx: Any) -> Any:
        stop.set()
        return process(transform, row, ctx)

    def finalizing(finalization: RunFinalization, factory: Any, status: RunStatus, **kwargs: Any) -> None:
        recorded.append(status)
        holder.take(None)
        then()
        finalize(finalization, factory, status, **kwargs)

    monkeypatch.setattr(ValueTransform, "process", stopping)
    monkeypatch.setattr(RunFinalization, "finalize", finalizing)
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    return recorded


@pytest.fixture(params=["run", "resume"])
def stopping(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Callable[..., Any], dict[str, Any], _Holder]:
    holder = _Holder(tmp_path / "audit.db", at_most=60)
    waits._shorten_requests(monkeypatch, holder)
    env = _build_resumable(tmp_path, monkeypatch, _LIFT)
    if request.param == "run":
        return run_pipeline, env, holder
    _stop_before_the_second_row(env, monkeypatch)
    return resume_pipeline, env, holder


@pytest.mark.parametrize("cause", [StopCause.USER, StopCause.HOST])
def test_a_stopped_run_waits_for_the_lock_to_record_its_end(
    stopping: tuple[Callable[..., Any], dict[str, Any], _Holder], monkeypatch: pytest.MonkeyPatch, cause: StopCause
) -> None:
    execute, env, holder = stopping
    stop = threading.Event()
    _with_a_stop(env, monkeypatch, execute, stop, cause)
    recorded = _held_while_the_stop_is_recorded(env, monkeypatch, holder, stop, threading.Timer(_HOLD_SECONDS, holder.release.set).start)
    try:
        with pytest.raises(GracefulShutdownError) as ended:
            execute(env)
    finally:
        holder.end()
    assert recorded == [RunStatus.INTERRUPTED]
    assert _left(env)[0] == [RunStatus.INTERRUPTED.value]
    assert ended.value.__cause__ is None


@pytest.mark.parametrize("cause", [StopCause.USER, StopCause.HOST])
def test_a_run_whose_end_gets_no_lock_says_that_a_stop_ended_its_wait(
    stopping: tuple[Callable[..., Any], dict[str, Any], _Holder], monkeypatch: pytest.MonkeyPatch, cause: StopCause
) -> None:
    """After the user's cancel the run waits until the process stops too. Its record stays open, and the caller learns why."""
    execute, env, holder = stopping
    stop, process_stops = threading.Event(), threading.Event()
    monkeypatch.setattr(held_locks, "_AFTER_A_STOP_SECONDS", _AFTER_THE_STOP)
    _with_a_stop(env, monkeypatch, execute, stop, cause, process_stops)
    stopped_at: list[float] = []

    def stop_the_process() -> None:
        stopped_at.append(time.monotonic())
        process_stops.set()

    recorded = _held_while_the_stop_is_recorded(env, monkeypatch, holder, stop, threading.Timer(_HOLD_SECONDS, stop_the_process).start)
    started = time.monotonic()
    try:
        with pytest.raises(GracefulShutdownError) as ended:
            execute(env)
        took = time.monotonic() - (stopped_at[0] if cause is StopCause.USER else started)
        assert not holder.release.is_set()
    finally:
        holder.end()
    assert _AFTER_THE_STOP <= took < 20
    assert recorded == [RunStatus.INTERRUPTED]
    assert _left(env)[0] == [RunStatus.RUNNING.value]
    assert isinstance(ended.value.__cause__, LockWaitStopped)


_STOPPED_AT_THE_END = """
import os, signal, sys, time
from pathlib import Path

from elspeth.cli import app
from elspeth.contracts import RunStatus
from elspeth.engine.orchestrator.run_finalization import RunFinalization
from elspeth.engine.orchestrator.run_lifecycle import RunLifecycleCoordinator
from elspeth.plugins.transforms.value_transform import ValueTransform

folder, finalize = Path(sys.argv[1]), RunFinalization.finalize


def until_told():
    (folder / "reached").touch()
    while not (folder / "go").exists():
        time.sleep(0.01)


def finalizing(self, factory, status, **kwargs):
    if status is RunStatus.COMPLETED and (folder / "holds").exists() or status is RunStatus.INTERRUPTED:
        until_told()
    return finalize(self, factory, status, **kwargs)


process = ValueTransform.process


def pressed(self, row, ctx):
    if (folder / "ctrl-c").exists():
        (folder / "ctrl-c").unlink()
        os.kill(os.getpid(), signal.SIGINT)
    return process(self, row, ctx)


ValueTransform.process = pressed


export = RunLifecycleCoordinator.execute_export_phase


def exporting(self, *args, **kwargs):
    until_told()
    if (folder / "exports").exists():
        export(self, *args, **kwargs)


RunFinalization.finalize = finalizing
RunLifecycleCoordinator.execute_export_phase = exporting
sys.argv = ["elspeth", "run", "--settings", str(folder / "settings.yaml"), "--execute"]
app()
"""


def closing_command(folder: Path, holder: Holder, *, landscape: dict[str, Any] | None = None) -> CommandThatWaits:
    """A real ``elspeth run`` that waits for its last write."""
    (folder / "holds").touch()
    return CommandThatWaits(folder, holder, landscape=landscape, script=_STOPPED_AT_THE_END)


def interrupted_command(folder: Path, holder: Holder, *, landscape: dict[str, Any] | None = None) -> CommandThatWaits:
    """A real ``elspeth run`` that got a Ctrl-C in a row with the lock free, and waits to record that."""
    (folder / "ctrl-c").touch()
    return CommandThatWaits(folder, holder, landscape=landscape, script=_STOPPED_AT_THE_END)


def a_second_ctrl_c_ends_the_wait_for_the_record(command: CommandThatWaits, holder: Holder, status: Callable[[], list[str]]) -> None:
    command.press(1, apart=0)
    started = time.monotonic()
    assert command.process.wait(60) == 3, command.said
    assert time.monotonic() - started < SOON
    assert not holder.release.is_set()
    holder.end()
    assert status() == [RunStatus.RUNNING.value], command.said


def _says_it_waits(command: CommandThatWaits) -> Callable[[], bool]:
    return lambda: "The run is waiting for the SQLite write lock" in command.said


def test_one_ctrl_c_leaves_a_command_its_last_write(tmp_path: Path) -> None:
    holder = _Holder(tmp_path / "landscape.db", at_most=200)
    with closing_command(tmp_path, holder) as command:
        command.waits(_says_it_waits(command))
        command.press(1, apart=0)
        time.sleep(2)
        assert command.process.poll() is None, command.said
        holder.release.set()
        assert command.process.wait(30) == 0, command.said
        assert waits._status(tmp_path) == [RunStatus.COMPLETED.value]


def test_two_ctrl_c_end_the_wait_of_a_command_for_its_last_write(tmp_path: Path) -> None:
    """Released in that moment, the lock may still be given to the write. The run is then complete."""
    holder = _Holder(tmp_path / "landscape.db", at_most=200)
    with closing_command(tmp_path, holder) as command:
        command.waits(_says_it_waits(command))
        two_ctrl_c_end_the_wait(command, holder, lambda: waits._status(tmp_path), apart=1.0, released=False)


def test_a_second_ctrl_c_ends_the_wait_of_a_command_that_records_the_first(tmp_path: Path) -> None:
    holder = _Holder(tmp_path / "landscape.db", at_most=200)
    with interrupted_command(tmp_path, holder) as command:
        command.until((tmp_path / "reached").exists, 60)
        command.waits(lambda: "waiting for the SQLite write lock" in command.said)
        a_second_ctrl_c_ends_the_wait_for_the_record(command, holder, lambda: waits._status(tmp_path))


_EXPORT = {
    "enabled": True,
    "compartment_id": "closing-writes",
    "sink": "audit",
    "format": "json",
    "signing_mode": "unsigned",
    "signer_key_id": "UNSIGNED",
    "total_record_limit": 10000,
    "total_byte_limit": 10000000,
    "chunk_limit": 100,
    "per_chunk_record_limit": 1000,
    "per_chunk_byte_limit": 1000000,
}


def exporting_command(folder: Path, holder: Holder, *, landscape: dict[str, Any] | None = None) -> CommandThatWaits:
    """A real ``elspeth run`` that exports its audit record when the run is complete."""
    store = {
        "content_store_id": "closing-writes",
        "namespace": "closing-writes",
        "root": ".elspeth/audit-export-content-store/closing-writes",
        "policy_version": "audit-store-policy-v1",
        "retention_days": 1,
        "durability": "fsync",
    }
    export = {**_EXPORT, "spool_root": ".elspeth/audit-export-spool/closing-writes", "content_store": store}
    options = {"path": str(folder / "audit.json"), "schema": {"mode": "observed"}}
    return CommandThatWaits(
        folder,
        holder,
        landscape={**(landscape or {"url": f"sqlite:///{folder / 'landscape.db'}"}), "export": export},
        sinks={"audit": {"plugin": "json", "on_write_failure": "discard", "options": options}},
        script=_STOPPED_AT_THE_END,
    )


def one_ctrl_c_ends_the_wait_of_an_export(command: CommandThatWaits, folder: Path, holder: Holder, waiting: Callable[[], bool]) -> None:
    (folder / "exports").touch()
    command.waits(waiting)
    command.press(1, apart=0)
    started = time.monotonic()
    assert command.process.wait(60) in {130, -signal.SIGINT}, command.said
    assert time.monotonic() - started < SOON
    assert not holder.release.is_set()


def test_one_ctrl_c_ends_the_export_of_a_complete_run(tmp_path: Path) -> None:
    """The run is recorded as complete by then, and an export does not look for a stop."""
    holder = _Holder(tmp_path / "landscape.db")
    with exporting_command(tmp_path, holder) as command:
        command.until((tmp_path / "reached").exists, 60)
        command.press(1, apart=0)
        assert command.process.wait(SOON) in {130, -signal.SIGINT}, command.said
        assert waits._status(tmp_path) == [RunStatus.COMPLETED.value]


def test_one_ctrl_c_ends_the_wait_of_an_export(tmp_path: Path) -> None:
    holder = _Holder(tmp_path / "landscape.db", at_most=200)
    with exporting_command(tmp_path, holder) as command:
        one_ctrl_c_ends_the_wait_of_an_export(command, tmp_path, holder, _says_it_waits(command))
        assert "interrupted" not in command.said
    assert waits._status(tmp_path) == [RunStatus.COMPLETED.value]
