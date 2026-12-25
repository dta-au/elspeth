"""A caller can say that its user's cancel does not end the wait for a held lock: the run then ends as with the lock free."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

import pytest
from sqlalchemy import func, select

from elspeth.contracts import RunStatus
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.enums import NodeStateStatus
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape import database
from elspeth.core.landscape.held_locks import LockWaitStopped
from elspeth.core.landscape.schema import node_states_table, runs_table, token_outcomes_table, tokens_table
from elspeth.core.landscape.schema import token_work_items_table as work_items
from elspeth.core.payload_ledger import runtime
from elspeth.core.payload_ledger.store import LedgerStore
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

    def __init__(self, execute: Callable[..., Any], env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, holder: Holder | None) -> None:
        self._env, self._holder = env, holder
        self.stop, self.process_stops = threading.Event(), threading.Event()
        self.asked = 0
        # A resume begins with the row that was left, a run with the first one.
        self._before = 1 if execute is run_pipeline else 0
        self._armed = False
        orchestrator = env["orchestrator"]
        entry = orchestrator.run if execute is run_pipeline else orchestrator.resume

        def entered(*args: Any, **kwargs: Any) -> Any:
            return entry(*args, **kwargs, shutdown_event=self.stop, stop_cause=lambda: StopCause.USER, stop_ends_waits=self._ends_waits)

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
        process, acquire = ValueTransform.process, LedgerStore.acquire_many

        def second(transform: ValueTransform, row: Any, ctx: Any) -> Any:
            self._before -= 1
            if self._before == -1:
                if step == "record":
                    self._reached(then)
                else:
                    self._armed = True
            return process(transform, row, ctx)

        def acquiring(store: LedgerStore, **request: Any) -> Any:
            if self._armed:
                self._armed = False
                self._reached(then)
            return acquire(store, **request)

        with self._patch.context() as patch:
            patch.setattr(ValueTransform, "process", second)
            patch.setattr(LedgerStore, "acquire_many", acquiring)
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


def cancel_ends_as_with_the_lock_free(
    held: dict[str, Any],
    free: dict[str, Any],
    holder: Holder,
    monkeypatch: pytest.MonkeyPatch,
    execute: Callable[..., Any],
    step: str,
) -> None:
    """Cancel at the same point of two runs. One of them has to wait for the lock there."""
    control = Stopped(execute, free, monkeypatch, None)
    control(step, control.stop.set)

    run = Stopped(execute, held, monkeypatch, holder)
    released: list[bool] = []

    def cancelled_then_released() -> None:
        def release() -> None:
            released.append(True)
            holder.release.set()

        threading.Timer(0.5, run.stop.set).start()
        threading.Timer(0.5 + _HOLD_SECONDS, release).start()

    try:
        ended = run(step, cancelled_then_released)
        assert released
        assert not isinstance(ended.__cause__, LockWaitStopped)
    finally:
        holder.end()
    assert run.asked > 0
    left = _left(held)
    assert left == _left(free)
    statuses, (attempts, claims, _never_begun), written = left
    assert (statuses, attempts, claims) == ([RunStatus.INTERRUPTED.value], 0, 0)
    assert written == [10, 20]


@pytest.mark.parametrize("step", ["content", "record"])
@pytest.mark.parametrize("execute", [run_pipeline, resume_pipeline], ids=["run", "resume"])
def test_a_cancel_waits_for_the_release_and_then_decides_and_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: Callable[..., Any], step: str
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
    cancel_ends_as_with_the_lock_free(held, free, holder, monkeypatch, execute, step)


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
