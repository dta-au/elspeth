"""The start and the takeover of a run wait for a lock that somebody else holds, and a stop ends that wait."""

from __future__ import annotations

import _thread
import json
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.coordination import StopCause
from elspeth.core.landscape import database
from elspeth.core.landscape.held_locks import LockWaitStopped
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.engine.orchestrator import run_lifecycle
from elspeth.engine.orchestrator.core import Orchestrator
from elspeth.engine.orchestrator.run_lifecycle import RunLifecycleCoordinator
from tests.integration.pipeline.test_run_waits_for_held_locks import (
    _HOLD_SECONDS,
    _WINDOW,
    _before_the_first,
    _Holder,
    _shorten_requests,
    write_settings,
)

# What the command calls first of each step.
_STEPS: dict[str, tuple[object, str]] = {
    "stage": (RunLifecycleCoordinator, "_payload_context"),
    "pin": (run_lifecycle, "prepare_source_pin"),
    "check": (run_lifecycle, "check_admission"),
    "header": (RunLifecycleRepository, "begin_run"),
    "activation": (RunPayloadContext, "activate"),
    "release": (run_lifecycle, "release_source_pin"),
}
# An exit that waits for nothing. The lock stays held until the command has ended.
_AT_ONCE = 5.0


@pytest.fixture(autouse=True)
def _ctrl_c_as_in_a_terminal() -> Iterator[None]:
    """A test run in the background of a shell ignores SIGINT, and hands that down. A command in a terminal does not."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    return write_settings(tmp_path)


def _invoke(command: str, *arguments: str, settings: Path, output: str = "json") -> Any:
    return CliRunner().invoke(app, [command, *arguments, "--settings", str(settings), "--execute", "--format", output])


def _runs(tmp_path: Path) -> dict[str, str]:
    conn = sqlite3.connect(tmp_path / "landscape.db")
    try:
        return dict(conn.execute("SELECT run_id, status FROM runs").fetchall())
    finally:
        conn.close()


def _replay_settings(settings: Path, source: str) -> Path:
    config = yaml.safe_load(settings.read_text())
    config.update(run_mode="replay", replay_from=source, concurrency={"max_workers": 1})
    path = settings.with_name("replay.yaml")
    path.write_text(yaml.dump(config))
    return path


@contextmanager
def _at(monkeypatch: pytest.MonkeyPatch, owner: object, name: str, act: Callable[[], None]) -> Iterator[None]:
    """Call ``act`` just before the first call of this step."""
    original, reached = vars(owner)[name], threading.Event()

    def step(*args: Any, **kwargs: Any) -> Any:
        if not reached.is_set():
            reached.set()
            act()
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, step)
        yield
    assert reached.is_set()


def _stop_by(way: str, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    if way == "ctrl-c":
        return _thread.interrupt_main
    stop, run, resume = threading.Event(), Orchestrator.run, Orchestrator.resume
    monkeypatch.setattr(Orchestrator, "run", lambda self, *args, **kwargs: run(self, *args, **{**kwargs, "shutdown_event": stop}))
    monkeypatch.setattr(Orchestrator, "resume", lambda self, *args, **kwargs: resume(self, *args, **{**kwargs, "shutdown_event": stop}))
    return stop.set


def _interrupted(settings: Path, recorded: Callable[[], dict[str, str]], monkeypatch: pytest.MonkeyPatch) -> str:
    """A run whose wait for a lock was stopped after its last row was read, so that it can be resumed."""
    stop = threading.Event()

    def stopped() -> None:
        stop.set()
        raise LockWaitStopped("a stop ended the wait")

    @contextmanager
    def stoppable(*_callers: None, ends_waits: Callable[[], bool]) -> Iterator[tuple[threading.Event, Callable[[], StopCause]]]:
        # As a signal to the process does it.
        yield stop, lambda: StopCause.HOST

    with monkeypatch.context() as patch:
        patch.setattr(run_lifecycle, "stop_signal_context", stoppable)
        _before_the_first(patch, "record", stopped)
        result = _invoke("run", settings=settings)
    assert result.exit_code == 3, result.output
    ((run_id, status),) = recorded().items()
    assert status == "interrupted"
    return run_id


@pytest.mark.parametrize("step", _STEPS)
def test_a_replay_starts_after_a_lock_that_is_held_longer_than_its_budgets(
    settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, caplog: pytest.LogCaptureFixture
) -> None:
    first = _invoke("run", settings=settings)
    assert first.exit_code == 0, first.output
    (source,) = _runs(tmp_path)
    replay = _replay_settings(settings, source)
    holder = _Holder(tmp_path / "landscape.db")
    _shorten_requests(monkeypatch, holder)
    try:
        with _at(monkeypatch, *_STEPS[step], lambda: holder.take(_HOLD_SECONDS)):
            result = _invoke("run", settings=replay)
    finally:
        holder.end()
    assert result.exit_code == 0, result.output
    assert sorted(_runs(tmp_path).values()) == ["completed", "completed"]
    # Each lock that is waited for is named once, however often it was asked for.
    assert 1 <= sum("The run is waiting for" in record.getMessage() for record in caplog.records) <= 2


@pytest.mark.parametrize("way", ["event", "ctrl-c"])
@pytest.mark.parametrize("step", ["stage", "pin", "check", "header"])
def test_a_stop_ends_the_wait_of_a_start_while_the_lock_is_still_held(
    settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, way: str
) -> None:
    first = _invoke("run", settings=settings)
    assert first.exit_code == 0, first.output
    (source,) = _runs(tmp_path)
    replay = _replay_settings(settings, source)
    holder = _Holder(tmp_path / "landscape.db")
    _shorten_requests(monkeypatch, holder)
    stop: list[Callable[[], None]] = []
    stopped: list[float] = []
    # Each of these would wait for the same lock again, with a limit of its own.
    cleared: list[str] = []

    def ask() -> None:
        stopped.append(time.monotonic())
        stop[0]()

    def take() -> None:
        holder.take(None)
        threading.Timer(_HOLD_SECONDS, ask).start()

    try:
        with monkeypatch.context() as patch, _at(monkeypatch, *_STEPS[step], take):
            patch.setattr(RunLifecycleCoordinator, "_retire_failed_staging", lambda *_: cleared.append("reservation"))
            patch.setattr(run_lifecycle, "release_source_pin", lambda *_, **__: cleared.append("pin"))
            stop.append(_stop_by(way, patch))
            result = _invoke("run", settings=replay)
        ended = time.monotonic()
        assert not holder.release.is_set()
    finally:
        holder.end()
    assert result.exit_code == 3, (result.output, result.exception)
    assert ended - stopped[0] < _AT_ONCE
    assert cleared == []
    event = json.loads(result.stdout.splitlines()[-1])
    assert event["event"] == "interrupted"
    assert event["message"].startswith("Stopped before the run started; nothing was written")
    assert _runs(tmp_path) == {source: "completed"}
    # What the stopped start had reserved is in nobody's way.
    again = _invoke("run", settings=replay)
    assert again.exit_code == 0, again.output


@pytest.mark.parametrize("way", ["event", "ctrl-c"])
def test_a_stop_during_the_takeover_of_the_payloads_leaves_an_interrupted_run(
    settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    first = _invoke("run", settings=settings)
    assert first.exit_code == 0, first.output
    (source,) = _runs(tmp_path)
    replay = _replay_settings(settings, source)
    holder = _Holder(tmp_path / "landscape.db")
    _shorten_requests(monkeypatch, holder)
    stop = _stop_by(way, monkeypatch)
    # Long enough that the record of the stop still meets the released lock.
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 5.0)

    def ask() -> None:
        stop()
        threading.Timer(1.0, holder.release.set).start()

    def take() -> None:
        holder.take(None)
        threading.Timer(_HOLD_SECONDS, ask).start()

    try:
        with _at(monkeypatch, *_STEPS["activation"], take):
            result = _invoke("run", settings=replay)
    finally:
        holder.end()
    assert result.exit_code == 3, (result.output, result.exception)
    assert "Stopped while the run was starting, before its first row" in result.stdout
    runs = _runs(tmp_path)
    assert runs.pop(source) == "completed"
    assert list(runs.values()) == ["interrupted"]


def test_a_resume_takes_a_run_over_after_a_lock_that_is_held_longer_than_its_budgets(
    settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _interrupted(settings, lambda: _runs(tmp_path), monkeypatch)
    holder = _Holder(tmp_path / "landscape.db")
    _shorten_requests(monkeypatch, holder)
    try:
        with _at(monkeypatch, RunCoordinationRepository, "acquire_run_leadership", lambda: holder.take(_HOLD_SECONDS)):
            result = _invoke("resume", run_id, settings=settings)
    finally:
        holder.end()
    assert result.exit_code == 0, result.output
    assert _runs(tmp_path) == {run_id: "completed"}
    assert (tmp_path / "out.csv").read_text().splitlines() == ["id", "0", "1", "2"]


@pytest.mark.parametrize("output", ["json", "console"])
@pytest.mark.parametrize("way", ["event", "ctrl-c"])
def test_a_stop_ends_the_wait_of_a_resume_and_changes_nothing(
    settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str, output: str
) -> None:
    run_id = _interrupted(settings, lambda: _runs(tmp_path), monkeypatch)
    holder = _Holder(tmp_path / "landscape.db")
    _shorten_requests(monkeypatch, holder)
    stop = _stop_by(way, monkeypatch)

    def take() -> None:
        holder.take(None)
        threading.Timer(_HOLD_SECONDS, stop).start()

    try:
        with _at(monkeypatch, RunCoordinationRepository, "acquire_run_leadership", take):
            result = _invoke("resume", run_id, settings=settings, output=output)
        assert not holder.release.is_set()
    finally:
        holder.end()
    assert result.exit_code == 3, (result.output, result.exception)
    assert "Stopped before the run was taken over; nothing was changed" in result.stdout
    # What could be done with this run before the command still holds, so no advice follows.
    assert "Resume with" not in result.stdout
    assert _runs(tmp_path) == {run_id: "interrupted"}
    monkeypatch.undo()
    assert _invoke("resume", run_id, settings=settings).exit_code == 0


def test_a_start_waits_for_a_lock_that_is_held_longer_than_the_shipped_limits(tmp_path: Path, settings: Path) -> None:
    """The one hold in real time: no limit is shortened, and it is longer than the longest of them."""
    first = _invoke("run", settings=settings)
    assert first.exit_code == 0, first.output
    holder = _Holder(tmp_path / "landscape.db", at_most=200)
    shipped = pytest.MonkeyPatch()
    # The settings fixture shortens the window for the other tests.
    shipped.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 80.0)
    try:
        with _at(shipped, *_STEPS["header"], lambda: holder.take(95)):
            result = _invoke("run", settings=settings)
    finally:
        holder.end()
        shipped.undo()
    assert result.exit_code == 0, result.output
    assert list(_runs(tmp_path).values()) == ["completed", "completed"]


def test_a_stop_is_seen_by_a_step_that_began_after_it(settings: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Such a step waits only as long as its own limit, and the start then ends as stopped and not as failed."""
    holder = _Holder(tmp_path / "landscape.db")
    first = _invoke("run", settings=settings)
    assert first.exit_code == 0, first.output
    before = _runs(tmp_path)
    _shorten_requests(monkeypatch, holder)
    stop = _stop_by("event", monkeypatch)

    def take() -> None:
        holder.take(None)
        stop()

    try:
        with _at(monkeypatch, *_STEPS["header"], take):
            result = _invoke("run", settings=settings)
    finally:
        holder.end()
    assert result.exit_code == 3, (result.output, result.exception)
    assert "Stopped before the run started" in result.stdout
    assert _runs(tmp_path) == before
