"""A stop that finds a run waiting for a held lock ends it as with the lock free, once the lock is released.

After its user's cancel the run waits for as long as the lock is held. After
any other stop it waits for as long as an ordinary write does.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

import pytest
import structlog.testing
import yaml
from sqlalchemy import func, select

from elspeth.contracts import RunStatus
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.enums import NodeStateStatus
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape import database, held_locks
from elspeth.core.landscape.held_locks import LockWaitStopped
from elspeth.core.landscape.schema import node_states_table, runs_table, token_outcomes_table, tokens_table
from elspeth.core.landscape.schema import token_work_items_table as work_items
from elspeth.core.payload_ledger import runtime
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.orchestrator.run_finalization import RunFinalization
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline import test_run_waits_for_held_locks as waits
from tests.integration.pipeline.test_barrier_hold_payload import resume_pipeline, run_pipeline
from tests.integration.pipeline.test_run_waits_for_held_locks import (
    _HOLD_SECONDS,
    _LIFT,
    _STANDING_MS,
    _WINDOW,
    _build_resumable,
    _Holder,
)

#: In place of the 80 s that a stop leaves a held lock.
_AFTER_THE_STOP = 2.0


class Holder(Protocol):
    release: threading.Event

    def take(self, seconds: float | None) -> None: ...

    def end(self) -> None: ...


def shorten_payload_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """A payload step's own limits are shorter than the hold."""
    shipped = RunPayloadPolicy.for_storage

    def brief(*, shared: bool) -> RunPayloadPolicy:
        policy = shipped(shared=shared)
        return replace(policy, operation_seconds=_WINDOW, limits=replace(policy.limits, lock_timeout_ms=_STANDING_MS))

    monkeypatch.setattr(runtime.RunPayloadPolicy, "for_storage", brief)


class Stopped:
    """What a stop during the wait left: how the run ended, and how long after the stop and with the lock held or not."""

    def __init__(
        self,
        execute: Callable[..., Any],
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        holder: Holder | None,
        cause: StopCause = StopCause.USER,
    ) -> None:
        self._env, self._holder = env, holder
        self.stop, self.process_stops = threading.Event(), threading.Event()
        self.asked = 0
        # A resume begins with the row that was left, a run with the first one.
        self._before = 1 if execute is run_pipeline else 0
        self._armed = False
        orchestrator = env["orchestrator"]
        entry = orchestrator.run if execute is run_pipeline else orchestrator.resume

        def entered(*args: Any, **kwargs: Any) -> Any:
            return entry(
                *args,
                **kwargs,
                shutdown_event=self.stop,
                stop_cause=lambda: cause,
                stop_ends_waits=self._ends_waits if cause is StopCause.USER else None,
            )

        self._execute = execute
        self._patch = monkeypatch
        self._entry = ("run" if execute is run_pipeline else "resume", entered)

    def _ends_waits(self) -> bool:
        # The engine asks only with the stop in hand.
        assert self.stop.is_set()
        self.asked += 1
        return self.process_stops.is_set()

    def _reached(self, then: Callable[[], None]) -> None:
        if self._holder is not None:
            self._holder.take(None)
        then()

    def __call__(self, step: str, then: Callable[[], None]) -> GracefulShutdownError:
        """Take the lock in the second row's work, just before the next payload step or record, and call ``then``."""
        process, acquire = ValueTransform.process, RunPayloadStore.verify

        def second(transform: ValueTransform, row: Any, ctx: Any) -> Any:
            self._before -= 1
            if self._before == -1:
                if step == "record":
                    self._reached(then)
                else:
                    self._armed = True
            return process(transform, row, ctx)

        def acquiring(store: RunPayloadStore, *args: Any, **request: Any) -> Any:
            if self._armed:
                self._armed = False
                self._reached(then)
            return acquire(store, *args, **request)

        with self._patch.context() as patch:
            patch.setattr(ValueTransform, "process", second)
            patch.setattr(RunPayloadStore, "verify", acquiring)
            patch.setattr(self._env["orchestrator"], *self._entry)
            with pytest.raises(GracefulShutdownError) as stopped:
                self._execute(self._env)
        return stopped.value


def undecided(env: dict[str, Any]) -> tuple[int, int, int]:
    """Open attempts, claims without an end, and rows without an outcome."""
    decided = select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)
    with env["db"].connection() as conn:
        return (
            conn.scalar(select(func.count()).select_from(node_states_table).where(node_states_table.c.status == NodeStateStatus.OPEN)),
            conn.scalar(select(func.count()).select_from(work_items).where(work_items.c.lease_owner.is_not(None))),
            conn.scalar(select(func.count()).select_from(tokens_table).where(tokens_table.c.token_id.not_in(decided))),
        )


def delivered(env: dict[str, Any]) -> list[int]:
    path: Path = env["output_path"]
    return sorted(json.loads(line)["n"] for line in path.read_text().splitlines()) if path.exists() else []


def _left(env: dict[str, Any]) -> tuple[list[str], tuple[int, int, int], list[int]]:
    with env["db"].connection() as conn:
        statuses = list(conn.scalars(select(runs_table.c.status)))
    return statuses, undecided(env), delivered(env)


def stop_ends_as_with_the_lock_free(
    held: dict[str, Any],
    free: dict[str, Any],
    holder: Holder,
    monkeypatch: pytest.MonkeyPatch,
    execute: Callable[..., Any],
    step: str,
    cause: StopCause,
) -> None:
    """Stop at the same point of two runs. One of them has to wait for the lock there."""
    control = Stopped(execute, free, monkeypatch, None, cause)
    control(step, control.stop.set)

    run = Stopped(execute, held, monkeypatch, holder, cause)
    released: list[bool] = []

    def stopped_then_released() -> None:
        def release() -> None:
            released.append(True)
            holder.release.set()

        threading.Timer(0.5, run.stop.set).start()
        threading.Timer(0.5 + _HOLD_SECONDS, release).start()

    try:
        ended = run(step, stopped_then_released)
        assert released
        assert not isinstance(ended.__cause__, LockWaitStopped)
    finally:
        holder.end()
    assert (run.asked > 0) == (cause is StopCause.USER)
    left = _left(held)
    assert left == _left(free)
    statuses, (attempts, claims, _never_begun), written = left
    assert (statuses, attempts, claims) == ([RunStatus.INTERRUPTED.value], 0, 0)
    assert written == [10, 20]


@pytest.mark.parametrize("step", ["content", "record"])
@pytest.mark.parametrize("execute", [run_pipeline, resume_pipeline], ids=["run", "resume"])
@pytest.mark.parametrize("cause", [StopCause.USER, StopCause.HOST])
def test_a_stopped_run_waits_for_the_release_and_then_decides_and_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: Callable[..., Any], step: str, cause: StopCause
) -> None:
    (tmp_path / "held").mkdir()
    (tmp_path / "free").mkdir()
    holder = _Holder(tmp_path / "held" / "audit.db")
    shorten_payload_steps(monkeypatch)
    free = _build_resumable(tmp_path / "free", monkeypatch, _LIFT)
    waits._shorten_requests(monkeypatch, holder)
    held = _build_resumable(tmp_path / "held", monkeypatch, _LIFT)
    if execute is resume_pipeline:
        _stop_before_the_second_row(free, monkeypatch)
        _stop_before_the_second_row(held, monkeypatch)
        assert (delivered(held), delivered(free)) == ([10], [10])
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    stop_ends_as_with_the_lock_free(held, free, holder, monkeypatch, execute, step, cause)


def _stop_before_the_second_row(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    stop = threading.Event()
    process, run = ValueTransform.process, env["orchestrator"].run

    def stopping(transform: ValueTransform, row: Any, ctx: Any) -> Any:
        stop.set()
        return process(transform, row, ctx)

    with monkeypatch.context() as patch, pytest.raises(GracefulShutdownError):
        patch.setattr(ValueTransform, "process", stopping)
        patch.setattr(env["orchestrator"], "run", lambda *args, **kwargs: run(*args, **kwargs, shutdown_event=stop))
        run_pipeline(env)


@pytest.mark.parametrize("execute", [run_pipeline, resume_pipeline], ids=["run", "resume"])
def test_a_stop_of_the_process_ends_the_wait_of_a_cancelled_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: Callable[..., Any]
) -> None:
    holder = _Holder(tmp_path / "audit.db")
    waits._shorten_requests(monkeypatch, holder)
    env = _build_resumable(tmp_path, monkeypatch, _LIFT)
    if execute is resume_pipeline:
        _stop_before_the_second_row(env, monkeypatch)
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    monkeypatch.setattr(held_locks, "_AFTER_A_STOP_SECONDS", 1.0)
    run = Stopped(execute, env, monkeypatch, holder)
    stopped_at: list[float] = []

    def cancelled_then_stopped() -> None:
        def stop_the_process() -> None:
            stopped_at.append(time.monotonic())
            run.process_stops.set()

        threading.Timer(0.5, run.stop.set).start()
        threading.Timer(0.5 + _HOLD_SECONDS, stop_the_process).start()

    try:
        ended = run("record", cancelled_then_stopped)
        assert not holder.release.is_set()
        assert isinstance(ended.__cause__, LockWaitStopped)
        assert time.monotonic() - stopped_at[0] < 20
    finally:
        holder.end()


@pytest.mark.parametrize("execute", [run_pipeline, resume_pipeline], ids=["run", "resume"])
def test_a_stop_gives_a_lock_that_nobody_releases_the_time_of_one_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: Callable[..., Any]
) -> None:
    """The writes that end the run ask once each, and do not wait as long again."""
    holder = _Holder(tmp_path / "audit.db", at_most=200)
    waits._shorten_requests(monkeypatch, holder)
    env = _build_resumable(tmp_path, monkeypatch, _LIFT)
    if execute is resume_pipeline:
        _stop_before_the_second_row(env, monkeypatch)
    monkeypatch.setattr(held_locks, "_AFTER_A_STOP_SECONDS", _AFTER_THE_STOP)
    run = Stopped(execute, env, monkeypatch, holder, StopCause.HOST)
    stopped_at: list[float] = []

    def stopped() -> None:
        stopped_at.append(time.monotonic())
        run.stop.set()

    try:
        ended = run("record", threading.Timer(0.5, stopped).start)
        took = time.monotonic() - stopped_at[0]
        assert not holder.release.is_set()
    finally:
        holder.end()
    assert isinstance(ended.__cause__, LockWaitStopped)
    # A write that asks for as long as it may has 80 s.
    assert _AFTER_THE_STOP <= took < 30
    assert undecided(env)[0] == 1


@pytest.mark.parametrize("before", [False, True], ids=["stop during", "stop before"])
@pytest.mark.parametrize("execute", [run_pipeline, resume_pipeline], ids=["run", "resume"])
def test_a_stop_ends_the_wait_of_a_terminal_write_that_gets_no_lock_and_does_not_fail_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: Callable[..., Any], before: bool
) -> None:
    """Every row is decided then, so the row loop does not see this stop. The run's own end records it."""
    holder = _Holder(tmp_path / "audit.db")
    waits._shorten_requests(monkeypatch, holder)
    env = _build_resumable(tmp_path, monkeypatch, _LIFT)
    if execute is resume_pipeline:
        _stop_before_the_second_row(env, monkeypatch)
    stop = threading.Event()
    orchestrator, finalize = env["orchestrator"], RunFinalization.finalize
    entry = orchestrator.run if execute is run_pipeline else orchestrator.resume
    recorded: list[RunStatus] = []
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    monkeypatch.setattr(held_locks, "_AFTER_A_STOP_SECONDS", _AFTER_THE_STOP)

    def finalizing(finalization: RunFinalization, factory: Any, status: RunStatus, **kwargs: Any) -> Any:
        recorded.append(status)
        if len(recorded) == 1:
            holder.take(None)
            if before:
                stop.set()
            else:
                threading.Timer(0.5, stop.set).start()
        else:
            holder.end()
        return finalize(finalization, factory, status, **kwargs)

    monkeypatch.setattr(RunFinalization, "finalize", finalizing)
    monkeypatch.setattr(orchestrator, entry.__name__, lambda *args, **kwargs: entry(*args, **kwargs, shutdown_event=stop))
    try:
        with pytest.raises((GracefulShutdownError, LockWaitStopped)) as ended:
            execute(env)
    finally:
        holder.end()
    assert recorded == [RunStatus.COMPLETED, RunStatus.INTERRUPTED]
    assert _left(env)[0] == [RunStatus.INTERRUPTED.value]
    assert isinstance(ended.value, GracefulShutdownError)


_STOPPED_AT_THE_SECOND_ROW = """
import sys, time
from pathlib import Path

from elspeth.cli import app
from elspeth.plugins.transforms.value_transform import ValueTransform

folder, process, begun = Path(sys.argv[1]), ValueTransform.process, 0


def second(self, row, ctx):
    global begun
    begun += 1
    if begun == 2:
        (folder / "reached").touch()
        while not (folder / "go").exists():
            time.sleep(0.01)
    return process(self, row, ctx)


ValueTransform.process = second
sys.argv = ["elspeth", "run", "--settings", str(folder / "settings.yaml"), "--execute"]
app()
"""


#: The payload of a row is installed then, and the write that registers it waits.
_STOPPED_WITH_A_STAGED_PAYLOAD = """
import sys, time
from pathlib import Path

from elspeth.cli import app
from elspeth.core.payload_ledger import files

folder, stage, begun = Path(sys.argv[1]), files.install, 0


def staged(*args, **kwargs):
    global begun
    result = stage(*args, **kwargs)
    begun += 1
    if begun == 3:
        (folder / "reached").touch()
        while not (folder / "go").exists():
            time.sleep(0.01)
    return result


files.install = staged
sys.argv = ["elspeth", "run", "--settings", str(folder / "settings.yaml"), "--execute"]
app()
"""


#: A test run in the background of a shell ignores SIGINT, and hands that down. A command in a terminal does not.
_AS_IN_A_TERMINAL = "import signal\nsignal.signal(signal.SIGINT, signal.default_int_handler)\n"

#: On SQLite a beat asks for five seconds, every fifteen, and says nothing of it.
SAYS_WHEN_IT_BEATS = """
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread

beat = RunHeartbeatThread._beat_once


def beating(self):
    print("the heartbeat asks", flush=True)
    beat(self)


RunHeartbeatThread._beat_once = beating
"""


def another_beat(said: Callable[[], str]) -> Callable[[], bool]:
    """Whether a beat has begun since the first call."""
    before: list[int] = []

    def begun() -> bool:
        count = said().count("the heartbeat asks")
        before.append(count)
        return count > before[0]

    return begun


class CommandThatWaits:
    """A real ``elspeth run`` with the shipped limits, stopped where ``script`` says, by default in its second row."""

    def __init__(
        self,
        folder: Path,
        holder: Holder,
        *,
        landscape: dict[str, Any] | None = None,
        sinks: dict[str, Any] | None = None,
        script: str = _STOPPED_AT_THE_SECOND_ROW,
    ) -> None:
        self._folder, self._holder, self._said = folder, holder, folder / "said.txt"
        config = yaml.safe_load(waits.write_settings(folder).read_text())
        config["sources"]["rows"]["on_success"] = "buffered"
        config["transforms"] = yaml.safe_load(_LIFT.replace("{{", "{").replace("}}", "}"))["transforms"]
        config["landscape"] = landscape or config["landscape"]
        config["sinks"].update(sinks or {})
        (folder / "settings.yaml").write_text(yaml.dump(config))
        with self._said.open("w") as output:
            self.process = subprocess.Popen(
                [sys.executable, "-c", _AS_IN_A_TERMINAL + script, str(folder)],
                stdout=output,
                stderr=output,
                cwd=folder,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            )

    @property
    def said(self) -> str:
        return self._said.read_text()

    def __enter__(self) -> CommandThatWaits:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(60)
        self._holder.end()

    def until(self, reached: Callable[[], bool], seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not reached():
            assert self.process.poll() is None and time.monotonic() < deadline, self.said
            time.sleep(0.05)

    def until_said(self, words: str, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        # It may end at once after it said them.
        while words not in self.said:
            assert time.monotonic() < deadline, self.said
            time.sleep(0.01)

    def waits(self, seen: Callable[[], bool], *, in_the_step: bool = False) -> None:
        """Take the lock before the second row and let the run come to it, or only its heartbeat."""
        self.until((self._folder / "reached").exists, 60)
        self._holder.take(None)
        if not in_the_step:
            (self._folder / "go").touch()
        self.until(seen, 60)

    def press(self, times: int, *, apart: float) -> None:
        self.process.send_signal(signal.SIGINT)
        for _ in range(times - 1):
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(apart)
                break
            self.process.send_signal(signal.SIGINT)


#: A second Ctrl-C ends the wait within this time. The first one alone leaves the lock 80 s.
SOON = 20.0
#: After a third one each write on the way out asks once for the lock, or not at all.
AT_ONCE = 10.0


def two_ctrl_c_end_the_wait(
    command: CommandThatWaits, holder: Holder, status: Callable[[], list[str]], *, apart: float, released: bool
) -> None:
    """The run is recorded as interrupted if the lock is free by then. Otherwise it stays open for a resume."""
    command.press(2, apart=apart)
    if released:
        holder.release.set()
    started = time.monotonic()
    assert command.process.wait(60) == 3, command.said
    assert time.monotonic() - started < SOON
    assert holder.release.is_set() == released
    holder.end()
    assert status() == [RunStatus.INTERRUPTED.value if released else RunStatus.RUNNING.value], command.said


# Both within one request for the lock, and the second one after the first was noticed.
@pytest.mark.parametrize("apart", [0.2, 6.0])
@pytest.mark.parametrize("released", [False, True], ids=["held", "released"])
def test_a_second_ctrl_c_ends_the_wait_of_a_command(tmp_path: Path, apart: float, released: bool) -> None:
    holder = _Holder(tmp_path / "landscape.db", at_most=200)
    with CommandThatWaits(tmp_path, holder) as command:
        command.waits(lambda: "The run is waiting for the SQLite write lock" in command.said)
        two_ctrl_c_end_the_wait(command, holder, lambda: waits._status(tmp_path), apart=apart, released=released)


def two_ctrl_c_end_the_step(command: CommandThatWaits, holder: Holder, status: Callable[[], list[str]]) -> None:
    """Only the heartbeat waits, so the second Ctrl-C interrupts the step. The writes that end the run ask once for the lock."""
    command.press(2, apart=1.0)
    started = time.monotonic()
    assert command.process.wait(60) == 3, command.said
    assert time.monotonic() - started < SOON
    assert not holder.release.is_set()
    holder.end()
    assert status() == [RunStatus.RUNNING.value], command.said


@pytest.mark.timeout(180)
def test_a_wait_of_the_heartbeat_alone_does_not_take_the_second_ctrl_c(tmp_path: Path) -> None:
    holder = _Holder(tmp_path / "landscape.db", at_most=200)
    with CommandThatWaits(tmp_path, holder, script=SAYS_WHEN_IT_BEATS + _STOPPED_AT_THE_SECOND_ROW) as command:
        command.waits(another_beat(lambda: command.said), in_the_step=True)
        two_ctrl_c_end_the_step(command, holder, lambda: waits._status(tmp_path))


def test_a_second_ctrl_c_in_a_step_says_how_many_rows_the_run_took(tmp_path: Path) -> None:
    """No lock is held. The run is recorded as failed, and its second row was in hand."""
    with CommandThatWaits(tmp_path, _Holder(tmp_path / "landscape.db")) as command:
        command.until((tmp_path / "reached").exists, 60)
        command.press(2, apart=0.5)
        assert command.process.wait(SOON) in {130, -signal.SIGINT}, command.said
        assert "Run FAILED: 2 rows processed | " in command.said
    assert waits._status(tmp_path) == [RunStatus.FAILED.value]


_RESUMED_BEFORE_THE_WRITE = """
import signal, sqlite3, sys, time
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import yaml

from elspeth.cli import app
from elspeth.engine.orchestrator import source_iteration
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.engine.tokens import TokenManager

folder = Path(sys.argv[1])
settings = folder / "settings.yaml"
config = yaml.safe_load(settings.read_text())
config["sources"]["rows"]["options"]["snapshot_for_resume"] = True
if forked:
    branches = ["left", "right"]
    config["gates"] = [{
        "name": "split", "input": "buffered", "condition": "True", "on_error": "discard",
        "routes": {"true": "fork", "false": "fork"}, "fork_to": branches,
    }]
    (lift,) = config["transforms"]
    config["transforms"] = [dict(deepcopy(lift), name="lift_" + branch, input=branch) for branch in branches]
settings.write_text(yaml.dump(config))
options = ["--settings", str(settings), "--execute"]
decode = source_iteration.decode_source_snapshot
fork = TokenManager.fork_token


def stop_before_the_first_row(*args, **kwargs):
    signal.raise_signal(signal.SIGINT)
    return decode(*args, **kwargs)


def stop_after_the_first_fork(*args, **kwargs):
    result = fork(*args, **kwargs)
    signal.raise_signal(signal.SIGINT)
    return result


def before_the_write(*args, **kwargs):
    (folder / "reached").touch()
    while True:
        time.sleep(0.01)


if forked:
    stop = patch.object(TokenManager, "fork_token", stop_after_the_first_fork)
else:
    stop = patch.object(source_iteration, "decode_source_snapshot", stop_before_the_first_row)
with stop:
    assert app(args=["--no-dotenv", "run", *options], standalone_mode=False) == 3
with closing(sqlite3.connect(folder / "landscape.db")) as db:
    (run_id,) = db.execute("SELECT run_id FROM runs").fetchone()
    if forked:
        assert db.execute("SELECT path FROM token_outcomes WHERE completed = 1").fetchall() == [("fork_parent",)]
with patch.object(SinkFlushCoordinator, "flush_and_write_sinks", before_the_write):
    app(args=["--no-dotenv", "resume", run_id, *options])
"""


def test_a_second_ctrl_c_says_how_many_rows_the_resume_took(tmp_path: Path) -> None:
    """Only the resume took rows. None has a sink outcome to count in the audit yet."""
    with CommandThatWaits(tmp_path, _Holder(tmp_path / "landscape.db"), script="forked = False\n" + _RESUMED_BEFORE_THE_WRITE) as command:
        command.until((tmp_path / "reached").exists, 60)
        assert "Run INTERRUPTED: 0 rows processed | " in command.said
        command.press(2, apart=0.5)
        assert command.process.wait(SOON) in {130, -signal.SIGINT}, command.said
        assert "Resume FAILED: 3 rows processed | " in command.said
    assert waits._status(tmp_path) == [RunStatus.FAILED.value]


def test_a_second_ctrl_c_on_resume_counts_a_fork_parent_only_once(tmp_path: Path) -> None:
    """The resume processes the first row's children and two new rows from the snapshot."""
    with CommandThatWaits(tmp_path, _Holder(tmp_path / "landscape.db"), script="forked = True\n" + _RESUMED_BEFORE_THE_WRITE) as command:
        command.until((tmp_path / "reached").exists, 60)
        assert "Run INTERRUPTED: 1 rows processed | " in command.said
        command.press(2, apart=0.5)
        assert command.process.wait(SOON) in {130, -signal.SIGINT}, command.said
        assert "Resume FAILED: 3 rows processed | " in command.said
    assert waits._status(tmp_path) == [RunStatus.FAILED.value]


@pytest.mark.parametrize("execute", [run_pipeline, resume_pipeline], ids=["run", "resume"])
def test_a_failed_cleanup_names_the_interrupt_the_caller_receives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: Callable[..., Any]
) -> None:
    """Passing the wrapper to cleanup would log _RunFailedWithPartialResultError for a KeyboardInterrupt."""
    env = _build_resumable(tmp_path, monkeypatch, _LIFT)
    if execute is resume_pipeline:
        _stop_before_the_second_row(env, monkeypatch)
    interrupt = KeyboardInterrupt()

    def interrupted(transform: ValueTransform, row: Any, ctx: Any) -> None:
        raise interrupt

    def failed_close(transform: ValueTransform) -> None:
        raise RuntimeError("close failed")

    monkeypatch.setattr(ValueTransform, "process", interrupted)
    monkeypatch.setattr(ValueTransform, "close", failed_close)
    with structlog.testing.capture_logs() as logged, pytest.raises(KeyboardInterrupt) as raised:
        execute(env)
    assert raised.value is interrupt
    assert [entry["pending_error_type"] for entry in logged if "pending_error_type" in entry] == ["KeyboardInterrupt"]


#: The system keeps one signal of a kind that a process has not received yet. So the test sends the next one when the last has arrived.
SAYS_WHAT_ARRIVES = """
from elspeth.engine.orchestrator.shutdown import _ReceivedSignals

decides = _ReceivedSignals._interrupts_the_process


def telling(self, signum):
    answer = decides(self, signum)
    print("arrived", self._arrived, flush=True)
    return answer


_ReceivedSignals._interrupts_the_process = telling
"""


def three_ctrl_c_end_the_command(command: CommandThatWaits, holder: Holder, status: Callable[[], list[str]], *, apart: float) -> None:
    for signals in (1, 2, 3):
        command.press(1, apart=0)
        command.until_said(f"arrived {signals}", 10)
        time.sleep(apart if signals < 3 else 0)
    assert command.process.wait(AT_ONCE) in {130, -signal.SIGINT}, command.said
    assert not holder.release.is_set()
    holder.end()
    assert status() == [RunStatus.RUNNING.value], command.said


#: All in one request for the lock, and the last one when the writes on the way out ask for it.
APART = pytest.mark.parametrize("apart", [0.0, 0.05, 0.3, 1.0])
#: Where the lock is taken: in a step of a row, or after the payload of a row was installed.
WHERE = pytest.mark.parametrize("script", [_STOPPED_AT_THE_SECOND_ROW, _STOPPED_WITH_A_STAGED_PAYLOAD], ids=["step", "staged payload"])


@APART
@WHERE
def test_a_third_ctrl_c_ends_the_command(tmp_path: Path, apart: float, script: str) -> None:
    """With a lock that nobody releases. No signal records the run as failed."""
    holder = _Holder(tmp_path / "landscape.db", at_most=200)
    with CommandThatWaits(tmp_path, holder, script=SAYS_WHAT_ARRIVES + script) as command:
        command.waits(lambda: "The run is waiting for the SQLite write lock" in command.said)
        three_ctrl_c_end_the_command(command, holder, lambda: waits._status(tmp_path), apart=apart)
